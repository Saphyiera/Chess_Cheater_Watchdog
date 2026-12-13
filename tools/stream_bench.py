"""Stream benchmark: replays June games from the lake through the speed layer and measures it.

A second copy of the streaming job (streaming/s1_live_scoring.py) runs in a namespace of its own
(STREAM_NS=replay: its own Kafka topics, checkpoints, archive, MongoDB live collections and
Elasticsearch live indices), fed by this tool instead of the live producers and Stockfish workers.
The lake already holds every move's evaluation, so the replay sends moves.evaluated events
directly: what is measured is the streaming job alone, from Kafka to MongoDB and Elasticsearch.

  load      N games at once at real speed: each move is sent when it was played (rebuilt from the
            players' think times) and a finished game is replaced by the next one. N goes up in
            steps; per step: events per second, micro-batch time and its stages, and the latency
            from sending a move to its game's new score being in MongoDB and Elasticsearch.
  faithful  every game that started in the first --minutes of June 1, in event-time order with the
            original timestamps, --speed times faster than real time. Then the stream is checked
            against the batch layer: each game's features against J3's, and each player session
            against the same games put through the batch code (features, z-scores, model).

Each run appends one line to bench/stream_results.jsonl; `report` rewrites docs/stream_benchmark.md.
Stop the live streaming job, producers and eval workers first (the replay wants the memory and CPU;
the live job would not see the replay anyway). Kafka, MongoDB and Elasticsearch stay up.

    docker compose stop streaming producers eval-workers
    docker compose run --rm jobs python -m tools.stream_bench load --label baseline
    docker compose run --rm jobs python -m tools.stream_bench faithful --minutes 30 --speed 20
    docker compose run --rm --no-deps jobs python -m tools.stream_bench report
    docker compose start streaming producers eval-workers
"""
from __future__ import annotations

import argparse
import hashlib
import heapq
import json
import math
import os
import random
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from common import config, kafka_util, storage
from common import features as F
from common import sessions as S

NAMESPACE = "replay"
MONTH = "2026-06"
RESULTS = config.REPO_ROOT / "bench" / "stream_results.jsonl"
RUNS_DIR = config.DATA_DIR / "bench" / "stream"
S1_SCRIPT = config.REPO_ROOT / "streaming" / "s1_live_scoring.py"
FIRST_MOVE_S = 2.0     # time of a move without a think time (each side's first move)
END_AFTER_S = 1.0      # a game's end event follows its last move by this
NEXT_GAME_S = 2.0      # load mode: a slot starts its next game this long after the last one ended
STAGGER_S = 10.0       # load mode: the games a step adds start over this many seconds
FLUSH_PLAYER = "~flush"   # the event that moves the watermark past every session at the end of a replay
GAME_TRIGGER_S, SESSION_TRIGGER_S = 5.0, 10.0
GAME_COLS = ["game_id", "utc_ts", "speed", "base_s", "inc_s", "white", "black", "white_elo", "black_elo", "result"]
MOVE_COLS = ["game_id", "ply", "side", "eval_cp", "mate", "clock_s", "think_s", "win_pct", "win_drop", "accuracy",
             "cp_loss", "phase"]
META_COLS = ["game_id", "speed", "base_s", "inc_s", "white", "black", "white_elo", "black_elo"]
INT_FIELDS = {"ply", "mate", "base_s", "inc_s", "white_elo", "black_elo"}   # integers in the event schema


# ---------------------------------------------------------------- the games to replay

def _dataset(table: str):
    import pyarrow.dataset as ds

    return ds.dataset(str(config.LAKE_DIR / table), format="parquet", partitioning="hive")


def _month_filter(ids=None):
    import pyarrow.dataset as ds

    f = ds.field("month") == MONTH
    return f & ds.field("game_id").isin(list(ids)) if ids is not None else f


def read_games() -> pd.DataFrame:
    return _dataset("games").to_table(filter=_month_filter(), columns=GAME_COLS).to_pandas()


def read_moves(ids) -> pd.DataFrame:
    """The games' moves as J3 reads them: Lichess's evaluations, or ours (J2) for a game we evaluated."""
    lichess = _dataset("moves").to_table(filter=_month_filter(ids), columns=MOVE_COLS).to_pandas()
    if (config.LAKE_DIR / "moves_ours").exists():
        ours = _dataset("moves_ours").to_table(filter=_month_filter(ids), columns=MOVE_COLS).to_pandas()
        lichess = pd.concat([lichess[~lichess["game_id"].isin(set(ours["game_id"]))], ours], ignore_index=True)
    return lichess


def _json_value(v, whole: bool = False):
    """NaN and missing values become null, numpy scalars plain numbers; `whole` for an integer field (a
    nullable integer column comes out of Parquet as floats, and Spark's JSON reader wants 3, not 3.0)."""
    if v is None or v is pd.NA:
        return None
    if isinstance(v, (float, np.floating)):
        return None if math.isnan(v) else (int(v) if whole else float(v))
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, np.bool_):
        return bool(v)
    return v


def move_offsets(think_s) -> np.ndarray:
    """Seconds from a game's start to each of its moves (in ply order): a move is played when its
    mover's think time has passed since the previous move; the first move of each side has none."""
    think = np.asarray(think_s, dtype=float)
    return np.cumsum(np.where(np.isnan(think), FIRST_MOVE_S, np.clip(think, 0.0, None)))


def build_games(games: pd.DataFrame, moves: pd.DataFrame) -> list[dict]:
    """Per game: its start (epoch s), its moves with their event times (`moves`, for the checks) and its
    moves.evaluated events as (offset_s, JSON without ts) in send order; the end event comes last."""
    out = []
    groups = dict(tuple(moves.sort_values(["game_id", "ply"], kind="stable").groupby("game_id", sort=False)))
    for g in games.to_dict("records"):
        mv = groups.get(g["game_id"])
        if mv is None or mv.empty:
            continue
        start = float(pd.Timestamp(g["utc_ts"]).timestamp())
        off = move_offsets(mv["think_s"])
        meta = {k: _json_value(g[k], k in INT_FIELDS) for k in META_COLS} | {"source": "replay"}
        evs = [(float(o), json.dumps({"type": "move", **meta, **{k: _json_value(v, k in INT_FIELDS)
                                                                 for k, v in m.items() if k != "game_id"}}))
               for o, m in zip(off, mv[MOVE_COLS].to_dict("records"), strict=True)]
        end = float(off[-1]) + END_AFTER_S
        evs.append((end, json.dumps({"type": "end", **meta, "ply": int(mv["ply"].max()),
                                     "result": _json_value(g["result"])})))
        out.append({"game_id": g["game_id"], "start": start, "end": start + end, "speed": g["speed"],
                    "white": g["white"], "black": g["black"], "white_elo": g["white_elo"],
                    "black_elo": g["black_elo"], "base_s": g["base_s"], "result": g["result"],
                    "moves": mv.assign(ts=np.round(start + off, 3)), "events": evs})
    return out


# ---------------------------------------------------------------- sending

class Sender:
    """Sends prepared events to the namespace's moves.evaluated topic, stamping ts and sent_ts."""

    def __init__(self):
        self.prod = kafka_util.producer()
        self.topic = config.T_MOVES_EVALUATED
        self.times: list[float] = []

    def send(self, key: str, body: str, ts: float | None = None) -> None:
        now = time.time()
        value = f'{body[:-1]},"ts":{now if ts is None else ts:.3f},"sent_ts":{now:.3f}}}'.encode()
        while True:
            try:
                self.prod.produce(self.topic, key=key.encode(), value=value)
                break
            except BufferError:   # the local queue is full: let it drain
                self.prod.poll(0.05)
        self.prod.poll(0)
        self.times.append(now)

    def flush(self) -> None:
        self.prod.flush(30)


def run_load(games: list[dict], steps: list[int], step_s: float, sender: Sender, watch, max_lat: float,
             seed: int = 7) -> list[dict]:
    """N games at once at real speed, N stepping up. Each slot plays a game move by move (its events at
    their offsets from the slot's start, timestamped when sent) and starts the next one when it ends."""
    rng = random.Random(seed)
    pool = iter(games)
    heap: list[tuple[float, int, int]] = []
    slots: list[list] = []   # per slot: [game, next event index, start time]

    def start_game(slot: int, at: float) -> None:
        g = next(pool, None)
        if g is None:
            raise RuntimeError("out of games: raise --pool")
        if slot < len(slots):
            slots[slot] = [g, 0, at]
        else:
            slots.append([g, 0, at])
        heapq.heappush(heap, (at + g["events"][0][0], slot, 0))

    marks = []
    for n in steps:
        t0 = time.time()
        for slot in range(len(slots), n):
            start_game(slot, t0 + rng.uniform(0, STAGGER_S))
        marks.append({"n": n, "start": t0})
        end = t0 + step_s
        while (now := time.time()) < end:
            if not heap or heap[0][0] > now:
                time.sleep(min(0.02, heap[0][0] - now) if heap else 0.02)
                continue
            _, slot, _ = heapq.heappop(heap)
            g, i, at = slots[slot]
            sender.send(g["game_id"], g["events"][i][1])
            if i + 1 < len(g["events"]):
                slots[slot][1] = i + 1
                heapq.heappush(heap, (at + g["events"][i + 1][0], slot, i + 1))
            else:
                start_game(slot, now + NEXT_GAME_S)
        marks[-1]["end"] = time.time()
        lat = watch.latency(marks[-1]["start"] + step_s / 2, marks[-1]["end"])
        print(f"  {n} games at once: {len(sender.times):,} events sent so far, latency p50 "
              f"{lat.get('p50', float('nan')):.1f} s, p95 {lat.get('p95', float('nan')):.1f} s", flush=True)
        if lat.get("p50", 0) > max_lat:
            print(f"  latency above {max_lat:.0f} s: stopping the ramp", flush=True)
            break
    return marks


def run_faithful(games: list[dict], speed: float, sender: Sender) -> dict:
    """Every event at its original time, `speed` times faster; then one event far in the future so the
    watermark passes every session and the streaming job closes them."""
    events = sorted(((g["start"] + off, g["game_id"], body) for g in games for off, body in g["events"]),
                    key=lambda e: e[0])
    t_first, t0 = events[0][0], time.time() + 1.0
    i = 0
    while i < len(events):
        now = time.time()
        due = t0 + (events[i][0] - t_first) / speed
        if due > now:
            time.sleep(min(due - now, 0.05))
            continue
        while i < len(events) and t0 + (events[i][0] - t_first) / speed <= now:
            ts, gid, body = events[i]
            sender.send(gid, body, ts)
            i += 1
    flush_ts = events[-1][0] + S.SESSION_GAP_S + 300
    sender.send("~flush", json.dumps({"type": "end", "game_id": "~flush", "source": "replay", "speed": "blitz",
                                      "white": FLUSH_PLAYER, "black": FLUSH_PLAYER + "2", "ply": 0,
                                      "result": "1/2-1/2"}), flush_ts)
    sender.flush()
    return {"events": len(events), "first_ts": t_first, "last_ts": events[-1][0], "flush_ts": flush_ts,
            "send_s": time.time() - t0}


# ---------------------------------------------------------------- the streaming job under test

class Watch:
    """Reads the replay streaming job's metrics file (STREAM_METRICS/s1.jsonl) as it grows."""

    def __init__(self, path: Path):
        self.path, self.pos, self.recs = path, 0, []

    def poll(self) -> None:
        if not self.path.exists():
            return
        with open(self.path, "rb") as fh:
            fh.seek(self.pos)
            data = fh.read()
        cut = data.rfind(b"\n") + 1
        self.pos += cut
        self.recs += [json.loads(line) for line in data[:cut].decode().splitlines() if line.strip()]

    def of(self, kind: str, name: str | None = None) -> list[dict]:
        self.poll()
        if kind == "progress":
            return [r["progress"] for r in self.recs if r["kind"] == "progress"
                    and (name is None or r["progress"].get("name") == name)]
        return [r for r in self.recs if r["kind"] == kind]

    def latency(self, t_from: float, t_to: float) -> dict:
        return latency_stats([b for b in self.of("games") if t_from <= b["done"] <= t_to])


def latency_stats(batches: list[dict]) -> dict:
    """Percentiles of the send -> scored latency over every event of these micro-batches."""
    hist: dict[int, int] = {}
    for b in batches:
        for k, c in b["lat"].items():
            hist[int(k)] = hist.get(int(k), 0) + c
    n = sum(hist.values())
    if not n:
        return {}
    keys = sorted(hist)
    cum = np.cumsum([hist[k] for k in keys])
    width = 0.25

    def q(p: float) -> float:
        return (keys[int(np.searchsorted(cum, p * n))] + 1) * width   # upper edge of the bin

    return {"n": n, "p50": q(0.5), "p95": q(0.95), "p99": q(0.99), "max": (keys[-1] + 1) * width}


def start_s1(run_dir: Path, cores: int, memory: str) -> subprocess.Popen:
    env = {**os.environ, "STREAM_NS": config.STREAM_NS, "STREAM_METRICS": str(run_dir),
           "STREAM_STARTING_OFFSETS": "earliest", "PYTHONUNBUFFERED": "1"}
    log = open(run_dir / "s1.log", "w")   # noqa: SIM115 - the child writes to it until it is stopped
    return subprocess.Popen(["spark-submit", "--master", f"local[{cores}]", "--driver-memory", memory,
                             str(S1_SCRIPT)], cwd=config.REPO_ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=True)


def stop_s1(proc: subprocess.Popen) -> None:
    for sig, wait in ((signal.SIGTERM, 60), (signal.SIGKILL, 30)):
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, sig)
            proc.wait(wait)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass


def wait_for(what: str, cond, proc: subprocess.Popen, run_dir: Path, timeout: float) -> None:
    t0 = time.time()
    while not cond():
        if proc.poll() is not None:
            tail = (run_dir / "s1.log").read_text(errors="replace").splitlines()[-30:]
            raise RuntimeError("the streaming job stopped:\n" + "\n".join(tail))
        if time.time() - t0 > timeout:
            raise TimeoutError(f"no {what} after {timeout:.0f} s")
        time.sleep(1.0)


def drained(watch: Watch, sent: int) -> bool:
    """Both queries have read every event sent (and finished the batch that read the last one)."""
    games = sum(b["events"] for b in watch.of("games"))
    sessions = sum(p["numInputRows"] for p in watch.of("progress", "sessions"))
    return games >= sent and sessions >= sent


def reset_namespace(recreate: bool = True) -> None:
    """Empty the replay's topics, collections, indices, checkpoints and archive (never the live ones);
    recreate=False leaves them deleted (the clean command)."""
    from confluent_kafka.admin import AdminClient

    names = (config.T_MOVES_EVALUATED, config.C_LIVE_GAMES, config.IX_GAME_SCORES_LIVE)
    if not config.STREAM_NS or names == ("moves.evaluated", "live_games", "game-scores-live"):
        raise SystemExit("refusing to reset without a stream namespace")
    admin = AdminClient({"bootstrap.servers": config.KAFKA_BOOTSTRAP})
    mine = [t for t in admin.list_topics(timeout=10).topics if t.startswith(config.STREAM_NS + ".")]
    for fut in (admin.delete_topics(mine, operation_timeout=30).values() if mine else []):
        fut.result()
    for attempt in range(60):
        try:
            if not set(mine) & set(admin.list_topics(timeout=10).topics):
                if recreate:
                    kafka_util.ensure_topics()
                break
        except Exception:  # noqa: BLE001 - a topic still being deleted: try again
            if attempt == 59:
                raise
        time.sleep(1.0)
    else:
        raise RuntimeError(f"the old topics of {config.STREAM_NS!r} are still there after 60 s")
    db = storage.mongo_db()
    for c in (config.C_LIVE_GAMES, config.C_LIVE_PLAYERS, config.C_WATCHLIST):
        db.drop_collection(c)
    es = storage.es_client()
    for ix in (config.IX_GAME_SCORES_LIVE, config.IX_PLAYER_SESSIONS_LIVE, config.IX_ALERTS):
        es.indices.delete(index=ix, ignore_unavailable=True)
    shutil.rmtree(config.CHECKPOINT_DIR, ignore_errors=True)
    shutil.rmtree(config.STREAM_ARCHIVE_DIR, ignore_errors=True)


# ---------------------------------------------------------------- measuring

def _mean(xs) -> float | None:
    xs = [x for x in xs if x is not None]
    return round(float(np.mean(xs)), 4) if xs else None


def _pct(xs, p) -> float | None:
    xs = [x for x in xs if x is not None]
    return round(float(np.percentile(xs, p)), 4) if xs else None


def _ms_to_s(progress: dict, key: str) -> float | None:
    v = (progress.get("durationMs") or {}).get(key)
    return v / 1000 if v is not None else None


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def window(watch: Watch, t_from: float, t_to: float, sent_times: np.ndarray) -> dict:
    """What the streaming job did in [t_from, t_to]: batches that finished in the window."""
    gb = [b for b in watch.of("games") if t_from <= b["done"] <= t_to]
    sb = [b for b in watch.of("sessions") if t_from <= b["done"] <= t_to]
    gp = [p for p in watch.of("progress", "games") if t_from <= _ts(p["timestamp"]) <= t_to]
    sp = [p for p in watch.of("progress", "sessions") if t_from <= _ts(p["timestamp"]) <= t_to]
    stages = sorted({k for b in gb for k in b["stages"]})
    sstages = sorted({k for b in sb for k in b["stages"]})
    behind = [(p.get("sources") or [{}])[0].get("metrics", {}).get("maxOffsetsBehindLatest") for p in gp]
    state = [(p.get("stateOperators") or [{}])[0] for p in sp]
    sent = int(((sent_times >= t_from) & (sent_times <= t_to)).sum())
    return {
        "seconds": round(t_to - t_from, 1), "sent": sent, "events_per_s": round(sent / max(t_to - t_from, 1e-9), 1),
        "games": {"batches": len(gb), "batch_s": _mean(b["done"] - b["start"] for b in gb),
                  "batch_s_p95": _pct([b["done"] - b["start"] for b in gb], 95),
                  "trigger_s": _mean(_ms_to_s(p, "triggerExecution") for p in gp if p["numInputRows"]),
                  "events": _mean(b["events"] for b in gb), "games": _mean(b["games"] for b in gb),
                  "stages": {k: _mean(b["stages"].get(k, 0.0) for b in gb) for k in stages},
                  "behind_max": max((x for x in behind if x is not None), default=None),
                  "latency": latency_stats(gb), "es_overlap": es_overlap(watch, t_from, t_to)},
        "sessions": {"batches": len(sb), "batch_s": _mean(b["done"] - b["start"] for b in sb),
                     "batch_s_p95": _pct([b["done"] - b["start"] for b in sb], 95),
                     "trigger_s": _mean(_ms_to_s(p, "triggerExecution") for p in sp if p["numInputRows"]),
                     "rows": _mean(b["rows"] for b in sb),
                     "stages": {k: _mean(b["stages"].get(k, 0.0) for b in sb) for k in sstages},
                     "open": state[-1].get("numRowsTotal") if state else None,
                     "dropped_late": sum(s.get("numRowsDroppedByWatermark") or 0 for s in state)},
    }


def es_overlap(watch: Watch, t_from: float = -math.inf, t_to: float = math.inf) -> dict:
    """The game query's Elasticsearch write is a small Spark job: it needs one of the job's task slots. Over
    the game micro-batches that ended in [t_from, t_to]: its time when it ran alone, and when the session
    query's state step was running (its `collect`, and in the baseline also its `empty`, which ran the
    state step a first time); and the share of the window the state step was running."""
    steps = []
    for b in watch.of("sessions"):
        t = b["start"]
        for k, d in b["stages"].items():
            if k in ("empty", "collect"):
                steps.append((t, t + d))
            t += d
    alone, during = [], []
    for b in watch.of("games"):
        if not t_from <= b["done"] <= t_to:
            continue
        t = b["start"]
        for k, d in b["stages"].items():   # the stages in the order they ran
            if k == "es":
                ov = sum(max(0.0, min(t + d, e) - max(t, s)) for s, e in steps)
                if ov == 0:
                    alone.append(d)
                elif ov >= 0.5 * d:
                    during.append(d)
                break
            t += d
    out = {name: {"batches": len(xs), "p50": _pct(xs, 50), "p95": _pct(xs, 95), "max": max(xs) if xs else None}
           for name, xs in (("alone", alone), ("during_state_step", during))}
    if math.isfinite(t_from) and math.isfinite(t_to) and t_to > t_from:
        busy = sum(max(0.0, min(e, t_to) - max(s, t_from)) for s, e in steps)
        out["state_step_share"] = round(busy / (t_to - t_from), 3)
    return out


def series(watch: Watch, t0: float) -> list[list[float]]:
    """Per games micro-batch: [end, events, games, batch seconds, latency p50, latency max] (t from t0)."""
    out = []
    for b in watch.of("games"):
        lat = latency_stats([b])
        out.append([round(b["done"] - t0, 1), b["events"], b["games"], round(b["done"] - b["start"], 2),
                    lat.get("p50"), lat.get("max")])
    return out


def code_version() -> str:
    """A short hash of the code under test (the streaming job and what it imports for scoring)."""
    h = hashlib.sha1()
    for p in ("streaming/s1_live_scoring.py", "common/features.py", "common/sessions.py", "common/models.py"):
        h.update((config.REPO_ROOT / p).read_bytes())
    return h.hexdigest()[:10]


def cpu_seconds() -> float | None:
    from tools.benchmark import cpu_seconds as cg

    return cg()


# ---------------------------------------------------------------- checking against the batch layer

def player_events(games: list[dict]) -> pd.DataFrame:
    """The replay as the session query sees it: each player's own moves, and the end of each of their games."""
    keys = ["game_id", "speed", "white", "black", "white_elo", "black_elo", "base_s", "result", "end"]
    meta = pd.DataFrame([{k: g[k] for k in keys} for g in games])
    m = pd.concat([g["moves"] for g in games], ignore_index=True).merge(meta, on="game_id")
    w = (m["side"] == "w").to_numpy()
    frames = [pd.DataFrame({"type": "move", "game_id": m["game_id"], "pside": m["side"],
                            "player": np.where(w, m["white"], m["black"]), "speed": m["speed"],
                            "elo": np.where(w, m["white_elo"], m["black_elo"]),
                            "opp_elo": np.where(w, m["black_elo"], m["white_elo"]), "base_s": m["base_s"],
                            "result": None, "ply": m["ply"], "ts": m["ts"], **{k: m[k] for k in S.MOVE_KEYS}})]
    for side, me, opp in (("w", "white", "black"), ("b", "black", "white")):
        frames.append(pd.DataFrame({"type": "end", "game_id": meta["game_id"], "pside": side, "player": meta[me],
                                    "speed": meta["speed"], "elo": meta[f"{me}_elo"], "opp_elo": meta[f"{opp}_elo"],
                                    "base_s": meta["base_s"], "result": meta["result"], "ply": None,
                                    "ts": meta["end"].round(3)}))
    ev = pd.concat(frames, ignore_index=True)
    return ev[ev["player"].notna()]


def offline_sessions(events: pd.DataFrame) -> dict[str, dict]:
    """The sessions the same rule gives over all the events at once (in one batch, as it were)."""
    out = {}
    for (player, speed), ev in events.groupby(["player", "speed"], sort=False):
        ended, last = S.fold(S.new_session(player, speed), ev)
        for s in [*ended, last]:
            if s["games"]:
                out[s["id"]] = s
    return out


def _equal(a: pd.Series, b: pd.Series, tol: float = 1e-9) -> pd.Series:
    a, b = pd.to_numeric(a, errors="coerce").astype(float), pd.to_numeric(b, errors="coerce").astype(float)
    return (a.isna() & b.isna()) | ((a - b).abs() <= tol * np.maximum(1.0, b.abs()))


def _compare(left: pd.DataFrame, right: pd.DataFrame, cols: list[str]) -> dict:
    """left and right aligned row by row: per column, how many values differ and by how much at most."""
    out = {"rows": len(left), "rows_equal": 0, "differ": {}, "max_abs_diff": {}}
    ok = pd.Series(True, index=left.index)
    for c in cols:
        eq = _equal(left[c], right[c].set_axis(left.index))
        ok &= eq
        if (~eq).any():
            d = (pd.to_numeric(left[c], errors="coerce") - pd.to_numeric(right[c], errors="coerce").set_axis(
                left.index)).abs()
            out["differ"][c] = int((~eq).sum())
            out["max_abs_diff"][c] = float(d.max()) if d.notna().any() else None
    out["rows_equal"] = int(ok.sum())
    return out


def check_games(db, games: list[dict]) -> tuple[dict, pd.DataFrame]:
    """Each side's game features in the stream's live_games against J3's game_features."""
    ids = [g["game_id"] for g in games]
    rows = []
    for d in db[config.C_LIVE_GAMES].find({"_id": {"$in": ids}}, {"scores.w.features": 1, "scores.b.features": 1}):
        for side in ("w", "b"):
            f = ((d.get("scores") or {}).get(side) or {}).get("features")
            if f:
                rows.append({"game_id": d["_id"], "side": side, **f})
    stream = pd.DataFrame(rows)
    batch = _dataset("game_features").to_table(filter=_month_filter(ids)).to_pandas()
    m = stream.merge(batch, on=["game_id", "side"], how="outer", suffixes=("_s", ""), indicator=True)
    both = m[m["_merge"] == "both"]
    cols = [c for c in F.GAME_FEATURE_COLS if c not in ("elo", "opp_elo")]
    res = _compare(both[[f"{c}_s" for c in cols]].set_axis(cols, axis=1), both[cols], cols)
    res |= {"stream_only": int((m["_merge"] == "left_only").sum()),
            "batch_only": int((m["_merge"] == "right_only").sum())}
    return res, batch


def check_sessions(db, games: list[dict], batch_gf: pd.DataFrame) -> dict:
    """The stream's player sessions against (1) the same rule applied offline to the same events and
    (2) the batch code applied to the same games: J3's game features -> player features -> z-scores ->
    account age at the session's last event -> the model."""
    import joblib

    expected = offline_sessions(player_events(games))
    proj = {"player": 1, "speed": 1, "games.game_id": 1, "games.side": 1, "n_games": 1, "risk": 1,
            "features": 1, "first_ts": 1, "last_ts": 1, "closed": 1}
    got = {d["_id"]: d for d in db[config.C_LIVE_PLAYERS].find({"player": {"$nin": [FLUSH_PLAYER,
                                                                                   FLUSH_PLAYER + "2"]}}, proj)}

    def played(s: dict) -> set[str]:   # games with at least one of the player's own moves
        return {gid for gid, g in s["games"].items() if g["moves"]}

    same_ids = set(got) & set(expected)
    same_games = [sid for sid in same_ids if {g["game_id"] for g in got[sid].get("games") or []}
                  == played(expected[sid])]
    res = {"stream": len(got), "offline": len(expected), "same_id": len(same_ids), "same_games": len(same_games),
           "stream_only": sorted(set(got) - set(expected))[:5], "offline_only": sorted(set(expected) - set(got))[:5],
           "open": sum(not d.get("closed") for d in got.values()),
           "multi_game": sum((got[sid].get("n_games") or 0) >= 2 for sid in same_games)}

    # the batch path over each session's games
    cur = json.loads((config.MODELS_DIR / "current.json").read_text())
    model = joblib.load(config.MODELS_DIR / cur["version"] / f"{cur['model']}.joblib")
    baselines = pd.read_parquet(config.MODELS_DIR / cur["version"] / "baselines.parquet")
    gf = batch_gf.set_index(["game_id", "side"])
    have = set(gf.index)
    scored = [sid for sid in same_games if got[sid].get("risk") is not None]
    res["no_batch_row"] = sum(any((g["game_id"], g["side"]) not in have for g in got[sid]["games"]) for sid in scored)
    scored = [sid for sid in scored if all((g["game_id"], g["side"]) in have for g in got[sid]["games"])]
    parts = []
    for sid in scored:
        keys = [(g["game_id"], g["side"]) for g in got[sid]["games"]]
        part = gf.loc[keys].reset_index()
        month = datetime.fromtimestamp(got[sid]["last_ts"], tz=timezone.utc).strftime("%Y-%m")
        parts.append(part.assign(player=sid, month=month, speed=got[sid]["speed"]))
    if not parts:
        return res
    pf = F.player_features_frame(pd.concat(parts, ignore_index=True))   # one row per session (player = id)
    pf = pf.set_index("player").loc[scored].reset_index().rename(columns={"player": "sid"})
    pf["player"] = [got[sid]["player"] for sid in scored]
    pf = F.add_z_scores(pf, baselines)
    created = {d["_id"]: d.get("created_at") for d in db.labels.find(
        {"_id": {"$in": list(pf["player"].unique())}}, {"created_at": 1})}
    pf["account_age_days"] = [age_days(created.get(p), got[sid]["last_ts"]) for p, sid in zip(
        pf["player"], scored, strict=True)]
    pf["risk"] = model.predict(pf)
    stream = pd.DataFrame([{"risk": got[sid]["risk"], **(got[sid].get("features") or {})} for sid in scored])
    res["scored"] = len(scored)
    res["risk"] = _compare(stream, pf, ["risk"])
    res["features"] = _compare(stream, pf, [c for c in S.SHOWN if c in stream])
    june = _dataset("game_features").to_table(filter=_month_filter(),
                                              columns=["game_id", "side", "player", "speed"]).to_pandas()
    june = june[june["player"].isin(set(pf["player"]))]
    whole = {key: set(zip(g["game_id"], g["side"], strict=True)) for key, g in june.groupby(["player", "speed"])}
    res["whole_month"] = sum(
        {(g["game_id"], g["side"]) for g in got[sid]["games"]} == whole.get((got[sid]["player"], got[sid]["speed"]))
        for sid in scored)
    return res


def age_days(created, at_ts: float) -> float:
    if not created:
        return np.nan
    c = pd.Timestamp(created)
    c = c.tz_localize("UTC") if c.tzinfo is None else c
    return float((pd.Timestamp(at_ts, unit="s", tz="UTC") - c).days)


# ---------------------------------------------------------------- runs

def prepare(args) -> tuple[Path, subprocess.Popen, Watch, Sender]:
    run_id = f"{args.mode}-{args.label}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
    run_dir = RUNS_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    print(f"run {run_id}: resetting namespace {config.STREAM_NS!r}", flush=True)
    reset_namespace()
    proc = start_s1(run_dir, args.cores, args.driver_memory)
    watch = Watch(run_dir / "s1.jsonl")
    wait_for("streaming queries", lambda: len(watch.of("started")) >= 2, proc, run_dir, 300)
    print("streaming job up", flush=True)
    return run_dir, proc, watch, Sender()


def record(args, run_dir: Path, extra: dict) -> dict:
    from tools.benchmark import host_info

    rec = {"run": run_dir.name, "mode": args.mode, "label": args.label, "code": code_version(),
           "date": datetime.now(timezone.utc).isoformat(timespec="seconds"), "host": host_info(),
           "spark": {"master": f"local[{args.cores}]", "driver_memory": args.driver_memory}, **extra}
    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    with open(RESULTS, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    return rec


def load_run(args) -> None:
    rng = random.Random(args.seed)
    games = read_games()
    ids = rng.sample(sorted(games["game_id"]), min(args.pool, len(games)))
    pool = games.set_index("game_id").loc[ids].reset_index()
    print(f"pool: {len(pool):,} random June games; reading their moves", flush=True)
    built = build_games(pool, read_moves(ids))
    rng.shuffle(built)
    run_dir, proc, watch, sender = prepare(args)
    try:
        cpu0, t_run = cpu_seconds(), time.time()
        marks = run_load(built, args.steps, args.step_s, sender, watch, args.max_lat, args.seed)
        sender.flush()
        print(f"sent {len(sender.times):,} events; waiting for the streaming job to catch up", flush=True)
        wait_for("catch-up", lambda: drained(watch, len(sender.times)), proc, run_dir, args.drain_s)
        cpu1, t_end = cpu_seconds(), time.time()
    finally:
        stop_s1(proc)
    times = np.asarray(sender.times)
    steps = []
    for m in marks:
        w = window(watch, m["start"] + args.warmup_s, m["end"], times)
        steps.append({"n": m["n"], **w})
        g = w["games"]
        print(f"N={m['n']}: {w['events_per_s']} events/s, {g['games']} games and {g['events']} events per batch, "
              f"batch {g['batch_s']} s, latency {g['latency']}", flush=True)
    rec = record(args, run_dir, {"steps": steps, "step_s": args.step_s, "warmup_s": args.warmup_s,
                                 "pool": len(pool), "seed": args.seed, "max_lat": args.max_lat,
                                 "sent": len(times), "seconds": round(t_end - t_run, 1),
                                 "cores_busy": round((cpu1 - cpu0) / (t_end - t_run), 2) if cpu0 and cpu1 else None,
                                 "series": series(watch, t_run), "es_overlap": es_overlap(watch),
                                 "marks": [{"n": m["n"], "start": round(m["start"] - t_run, 1),
                                            "end": round(m["end"] - t_run, 1)} for m in marks]})
    print(f"recorded {rec['run']} in {RESULTS}", flush=True)


def faithful_run(args) -> None:
    games = read_games()
    t0 = pd.Timestamp(f"{MONTH}-01", tz="UTC") if games["utc_ts"].dt.tz else pd.Timestamp(f"{MONTH}-01")
    chosen = games[(games["utc_ts"] >= t0) & (games["utc_ts"] < t0 + pd.Timedelta(minutes=args.minutes))]
    print(f"{len(chosen):,} games started in the first {args.minutes} minutes of {MONTH}-01; reading moves",
          flush=True)
    built = build_games(chosen, read_moves(chosen["game_id"]))
    run_dir, proc, watch, sender = prepare(args)
    try:
        cpu0, t_run = cpu_seconds(), time.time()
        sent = run_faithful(built, args.speed, sender)
        print(f"sent {sent['events']:,} events in {sent['send_s']:.0f} s; waiting for the streaming job", flush=True)
        wait_for("catch-up", lambda: drained(watch, len(sender.times)), proc, run_dir, args.drain_s)
        # the batch after the flush moves the watermark; the next one (no data) times the sessions out
        mark = sent["flush_ts"] - 120

        def closed_all() -> bool:
            wm = [p for p in watch.of("progress", "sessions") if (p.get("eventTime") or {}).get("watermark")]
            return any(_ts(p["eventTime"]["watermark"]) >= mark for p in wm)
        wait_for("session timeouts", closed_all, proc, run_dir, 300)
        time.sleep(SESSION_TRIGGER_S)
        cpu1, t_end = cpu_seconds(), time.time()
    finally:
        stop_s1(proc)
    w = window(watch, t_run, t_end, np.asarray(sender.times))
    print("checking the stream against the batch layer", flush=True)
    db = storage.mongo_db()
    games_res, batch_gf = check_games(db, built)
    sess_res = check_sessions(db, built, batch_gf)
    rec = record(args, run_dir, {
        "minutes": args.minutes, "speed": args.speed, "games": len(built),
        "players": int(pd.concat([chosen["white"], chosen["black"]]).nunique()), **sent,
        "seconds": round(t_end - t_run, 1),
        "cores_busy": round((cpu1 - cpu0) / (t_end - t_run), 2) if cpu0 and cpu1 else None,
        "window": w, "series": series(watch, t_run), "check": {"games": games_res, "sessions": sess_res}})
    print(json.dumps(rec["check"], indent=1), flush=True)
    print(f"recorded {rec['run']} in {RESULTS}", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="mode", required=True)
    for name in ("load", "faithful"):
        p = sub.add_parser(name)
        p.add_argument("--label", default="run", help="a name for the code under test, e.g. baseline")
        p.add_argument("--cores", type=int, default=2, help="local[N] for the streaming job (live: 2)")
        p.add_argument("--driver-memory", default="1200m", help="as the live streaming service")
        p.add_argument("--drain-s", type=float, default=900, help="longest wait for the job to catch up")
        p.add_argument("--seed", type=int, default=7)
    lp = sub.choices["load"]
    lp.add_argument("--steps", type=int, nargs="+", default=[10, 25, 50, 100, 200, 400, 800, 1600])
    lp.add_argument("--step-s", type=float, default=180, help="seconds per step")
    lp.add_argument("--warmup-s", type=float, default=60, help="seconds of each step left out of its numbers")
    lp.add_argument("--max-lat", type=float, default=60, help="stop the ramp once median latency is above this")
    lp.add_argument("--pool", type=int, default=8000, help="June games to draw from")
    fp = sub.choices["faithful"]
    fp.add_argument("--minutes", type=float, default=30, help="replay the games that started in these minutes")
    fp.add_argument("--speed", type=float, default=20, help="times faster than real time")
    sub.add_parser("report")
    sub.add_parser("clean", help="delete the replay's topics, collections, indices, checkpoints and archive")
    args = ap.parse_args()
    if args.mode == "report":
        from tools import stream_report

        stream_report.write([json.loads(x) for x in RESULTS.read_text(encoding="utf-8").splitlines() if x.strip()])
        return
    if not config.STREAM_NS:   # run again with the namespace set before common.config is read
        env = {**os.environ, "STREAM_NS": NAMESPACE}
        os.execvpe(sys.executable, [sys.executable, "-m", "tools.stream_bench", *sys.argv[1:]], env)
    if args.mode == "clean":
        reset_namespace(recreate=False)
        print(f"deleted the data of the {config.STREAM_NS!r} namespace", flush=True)
        return
    (load_run if args.mode == "load" else faithful_run)(args)


if __name__ == "__main__":
    main()
