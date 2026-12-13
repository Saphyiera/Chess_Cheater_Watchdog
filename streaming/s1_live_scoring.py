"""S1 live scoring: Spark Structured Streaming over moves.evaluated. Two queries share the source.

Games (5-second micro-batches). For every game touched in a micro-batch:
  1. append its new moves to MongoDB `live_games` (the per-game state, kept 6 h)
  2. compute live game features for each side with common.features.game_features_frame (one call for
     the whole micro-batch, as J3 does for a month: score_frame)
  3. blend them with the player's history from `player_profiles` (live_player_vector)
  4. add z-scores against the model's baselines and score with the current batch model
  5. write game-scores-live; above the model's alert threshold (and after enough moves) write an alert
     to Elasticsearch and to the Kafka `alerts` topic
Raw events are archived to lake/archive/stream/date=YYYY-MM-DD as Parquet (one file per micro-batch).

Player sessions (10-second micro-batches, common.sessions). Spark keeps one state per player and time
control (applyInPandasWithState with an event-time timeout): the moves of every live game we watched
them play, until they have been idle for 30 minutes of event time. The state step only folds the new
events in; the driver then computes the features of every session the micro-batch changed in one pass
(sessions_features), scores each like a batch player and writes MongoDB `live_players` and
Elasticsearch player-sessions-live; a session above the threshold over two or more games raises a
player alert (kind "player").

Elasticsearch is written from foreachBatch with one bulk request from the driver (the Python client),
not with es-hadoop: its streaming sink is broken on Spark 3.5.1+, and its batch write is a Spark job that
waits for a task slot behind the session query (docs/stream_benchmark.md).

Features are computed as of event time (the account age too), so a replay of past games
(tools/stream_bench.py, with STREAM_NS set: topics, collections and indices of its own) scores
them as the live job would have. With STREAM_METRICS set, each micro-batch appends its stage
timings and latency to a JSON-lines file there, next to Spark's progress reports.

    spark-submit streaming/s1_live_scoring.py
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from common import config, kafka_util, storage
from common import features as F
from common import models as M
from common import sessions as S
from common.schemas import move_event_schema
from common.spark import get_spark

log = logging.getLogger("s1_live_scoring")
MIN_MOVES_FOR_ALERT = 12   # per side, after book moves: early scores are too noisy to alert on
SESSION_PARTITIONS = "4"   # state partitions of the session query (fixed by its checkpoint once started)


class LiveModel:
    """The current batch model; reloaded when J5 publishes a new version."""

    def __init__(self):
        self.version = None
        self.model = None
        self.baselines = None
        self.threshold = config.DEFAULT_ALERT_THRESHOLD
        self.lock = threading.Lock()   # both queries' batches run on their own driver threads

    def refresh(self):
        cur_path = config.MODELS_DIR / "current.json"
        if not cur_path.exists():
            return False
        cur = json.loads(cur_path.read_text())
        tag = f"{cur['version']}/{cur['model']}"
        with self.lock:
            if tag != self.version:
                vdir = config.MODELS_DIR / cur["version"]
                self.model = joblib.load(vdir / f"{cur['model']}.joblib")
                self.baselines = pd.read_parquet(vdir / "baselines.parquet")
                self.version = tag
                self.threshold = config.alert_threshold()
                log.warning("loaded model %s, alert threshold %.3f", tag, self.threshold)
        return True


class Metrics:
    """JSON lines for the stream benchmark (STREAM_METRICS): one per micro-batch and Spark progress report."""

    LAT_BIN_S = 0.25   # latency histogram bin

    def __init__(self, folder: str):
        self.file = Path(folder) / "s1.jsonl" if folder else None
        self.lock = threading.Lock()
        if self.file:
            self.file.parent.mkdir(parents=True, exist_ok=True)

    def write(self, kind: str, **rec) -> None:
        if self.file is None:
            return
        line = json.dumps({"kind": kind, "at": time.time(), **rec}, default=str)
        with self.lock, open(self.file, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    @classmethod
    def histogram(cls, lat: np.ndarray) -> dict[str, int]:
        bins, counts = np.unique(np.floor(np.clip(lat, 0, None) / cls.LAT_BIN_S).astype(int), return_counts=True)
        return {str(b): int(c) for b, c in zip(bins, counts, strict=True)}


class Stages:
    """Wall time of each stage of a micro-batch: lap(name) charges the time since the last lap to name."""

    def __init__(self):
        self.t: dict[str, float] = {}
        self.last = time.perf_counter()

    def lap(self, name: str) -> None:
        now = time.perf_counter()
        self.t[name] = self.t.get(name, 0.0) + now - self.last
        self.last = now

    def rounded(self) -> dict[str, float]:
        return {k: round(v, 4) for k, v in self.t.items()}


LIVE = LiveModel()
METRICS = Metrics(config.STREAM_METRICS)
_db = None
_prod = None
_init = threading.Lock()


def db():
    global _db
    with _init:
        if _db is None:
            _db = storage.mongo_db()
            storage.ensure_mongo_indexes(_db)
    return _db


def prod():
    global _prod
    with _init:
        if _prod is None:
            _prod = kafka_util.producer()
    return _prod


def _num(x):
    if x is None:
        return None
    if isinstance(x, (float, np.floating)):
        return None if math.isnan(x) else float(x)
    if isinstance(x, np.bool_):
        return bool(x)
    if isinstance(x, (np.integer,)):
        return int(x)
    return x


def _event_time(ts) -> datetime:
    """An event timestamp (epoch s) as a UTC datetime; now when it is missing."""
    ts = _num(ts)
    return datetime.fromtimestamp(ts, tz=timezone.utc) if ts is not None else datetime.now(timezone.utc)


def _age_days(created, at: datetime) -> float:
    """Account age in days at event time `at` (NaN when the creation date is unknown)."""
    if not created:
        return np.nan
    c = pd.Timestamp(created)
    return float((at - (c.tz_localize("UTC") if c.tzinfo is None else c)).days)


def update_state(events: pd.DataFrame) -> list[str]:
    """Push new moves into live_games; return the game ids touched."""
    from pymongo import UpdateOne

    ops = []
    now = datetime.now(timezone.utc)
    move_cols = ["ply", "side", "uci", "fen", "eval_cp", "mate", "accuracy", "cp_loss", "win_pct", "win_drop",
                 "think_s", "clock_s", "phase", "engine_best", "engine_best_san", "engine_match", "best_after", "ts"]
    meta_cols = ["source", "speed", "base_s", "inc_s", "white", "black", "white_elo", "black_elo"]
    for gid, g in events.groupby("game_id"):
        first = g.iloc[0]
        meta = {c: _num(first[c]) for c in meta_cols}
        moves = [{c: _num(r[c]) for c in move_cols} for r in g[g["type"] == "move"].to_dict("records")]
        update = {"$set": {**meta, "updated_at": now}}
        if moves:
            update["$push"] = {"moves": {"$each": moves}}
        ends = g[g["type"] == "end"]
        if len(ends):
            update["$set"]["ended"] = True
            update["$set"]["result"] = ends.iloc[-1]["result"]
        ops.append(UpdateOne({"_id": gid}, update, upsert=True))
    if ops:
        db()[config.C_LIVE_GAMES].bulk_write(ops, ordered=False)
    return list(events["game_id"].unique())


MOVE_FIELDS = ["ply", "side", "accuracy", "cp_loss", "win_pct", "win_drop", "think_s", "clock_s", "phase", "ts"]
GAME_PROJECTION = {"risk_hist": 0, "scores": 0}   # scoring needs the moves and the game, not the score history


def score_frame(docs: list[dict], profiles: dict, created: dict, baselines: pd.DataFrame, model) -> pd.DataFrame:
    """Score each side of these live games, all in one go: its game features from the moves so far,
    blended with the player's history (live_player_vector), z-scores against peers, account age at the
    game's latest move, then the model. One row per side that has moves and a player: game_id, side,
    player, speed, ply, the game features, risk and reasons.

    The same steps as one game at a time (tests/test_live_scoring.py checks the two agree), but one
    feature pass, one z-score join and one model call per micro-batch instead of per side.
    """
    rows, sides = [], []
    for d in docs:
        if not d.get("moves"):
            continue
        rows += [(d["_id"], *(m.get(k) for k in MOVE_FIELDS)) for m in d["moves"]]
        for side, me, opp in (("w", "white", "black"), ("b", "black", "white")):
            if d.get(me):
                sides.append({"game_id": d["_id"], "side": side, "player": d[me], "speed": d.get("speed"),
                              "elo": d.get(f"{me}_elo"), "opp_elo": d.get(f"{opp}_elo"),
                              "result": d.get("result"), "base_s": d.get("base_s")})
    if not rows or not sides:
        return pd.DataFrame()
    # a replayed move keeps its last version, as the per-game state does
    moves = pd.DataFrame(rows, columns=["game_id", *MOVE_FIELDS]).drop_duplicates(["game_id", "ply"], keep="last")
    latest = moves.groupby("game_id")["ts"].max()
    moves = moves.merge(pd.DataFrame(sides), on=["game_id", "side"]).assign(utc_ts=None, month=None)
    if moves.empty:
        return pd.DataFrame()
    gf = F.game_features_frame(moves)
    plies = moves.groupby(["game_id", "side"])["ply"].max()
    gf["ply"] = [int(plies[(g, s)]) for g, s in zip(gf["game_id"], gf["side"], strict=True)]
    recs = gf.to_dict("records")
    when = [_event_time(latest.get(r["game_id"])) for r in recs]
    vecs = pd.DataFrame([{**F.live_player_vector(profiles.get((r["player"], r["speed"])), r),
                          "player": r["player"], "speed": r["speed"], "month": at.strftime("%Y-%m")}
                         for r, at in zip(recs, when, strict=True)])
    X = F.add_z_scores(vecs, baselines)
    X["account_age_days"] = [_age_days(created.get(r["player"]), at) for r, at in zip(recs, when, strict=True)]
    gf["risk"] = model.predict(X)
    gf["reasons"] = [M.top_reasons(z) for z in X[[f"z_{k}" for k in F.SUSPICION_DIRECTION]].to_dict("records")]
    return gf


def score_games(game_ids: list[str], batch_ts: dict[str, float] | None = None,
                st: Stages | None = None) -> tuple[list[dict], list[dict]]:
    """batch_ts: oldest event per game in this micro-batch, by send time (for move->score latency)."""
    from pymongo import UpdateOne

    batch_ts = batch_ts or {}
    st = st or Stages()
    live = db()[config.C_LIVE_GAMES]
    docs = list(live.find({"_id": {"$in": game_ids}}, GAME_PROJECTION))
    players = {(d.get(side), d.get("speed")) for d in docs for side in ("white", "black") if d.get(side)}
    profiles = {(p["player"], p["speed"]): p for p in db().player_profiles.find(
        {"$or": [{"player": pl, "speed": sp} for pl, sp in players]})} if players else {}
    created = {d["_id"]: d.get("created_at") for d in db().labels.find(
        {"_id": {"$in": [p for p, _ in players]}}, {"created_at": 1})} if players else {}
    st.lap("score_read")
    scored = score_frame(docs, profiles, created, LIVE.baselines, LIVE.model)
    st.lap("score_compute")

    now = datetime.now(timezone.utc).isoformat()
    meta = {d["_id"]: d for d in docs}
    scores, alerts, ops, watch = [], [], [], []
    for r in scored.to_dict("records"):
        d, side, name, risk, ply = meta[r["game_id"]], r["side"], r["player"], float(r["risk"]), int(r["ply"])
        reasons = r["reasons"]
        bts = batch_ts.get(d["_id"])
        doc = {"doc_id": f"{d['_id']}_{side}", "game_id": d["_id"], "side": side,
               "player_hash": storage.player_hash(name), "speed": d.get("speed"), "ply": ply,
               "risk_score": risk, "acc_mean": _num(r.get("acc_mean")), "reasons": reasons,
               "model_version": LIVE.version, "ts": now, "latency_s": time.time() - bts if bts else None,
               "source": d.get("source"), "url": f"https://lichess.org/{d['_id']}",
               "ended": bool(d.get("ended", False))}
        scores.append(doc)
        # the review app reads the latest score, the game features and the risk history from here
        keep = {k: _num(r.get(k)) for k in F.GAME_FEATURE_COLS if k not in ("elo", "opp_elo")}
        update = {"$set": {f"scores.{side}": {"risk": risk, "reasons": reasons, "ply": ply, "ts": now,
                                              "features": keep, "model_version": LIVE.version}},
                  "$push": {f"risk_hist.{side}": {"ply": ply, "risk": risk}}}
        if (risk >= LIVE.threshold and (r.get("n_eval_moves") or 0) >= MIN_MOVES_FOR_ALERT
                and side not in set(d.get("alerted", []))):
            alerts.append({k: doc[k] for k in ("game_id", "player_hash", "speed", "risk_score", "reasons", "ts", "url")}
                          | {"doc_id": doc["doc_id"], "side": side, "kind": "game"})
            update["$addToSet"] = {"alerted": side}
            # the watchlist is how live producers know whom to follow next time
            watch.append(UpdateOne({"_id": name}, {"$max": {"score": risk}, "$set": {
                "speed": d.get("speed"), "reasons": reasons, "updated_at": now}}, upsert=True))
        ops.append(UpdateOne({"_id": d["_id"]}, update))
    if ops:
        live.bulk_write(ops, ordered=False)
    if watch:
        db()[config.C_WATCHLIST].bulk_write(watch, ordered=False)
    st.lap("score_write")
    return scores, alerts


_es = None


def write_es(docs: list[dict], index: str) -> None:
    """One bulk request from the driver. The scores are computed here already, and a Spark write
    (es-hadoop) is a small job that has to wait for a free task slot: behind the session query's state
    step it waited up to a minute (docs/stream_benchmark.md)."""
    global _es
    if not docs:
        return
    if _es is None:
        _es = storage.es_client()
    storage.es_bulk(index, [{k: v for k, v in d.items() if k not in ("doc_id", "reasons")}
                            | {"_id": d["doc_id"], "reasons": ", ".join(d.get("reasons") or [])} for d in docs],
                    id_field="_id", es=_es)


def sent_times(events: pd.DataFrame) -> pd.Series:
    """When each event entered the pipeline: the replay's send time, else the producer's timestamp."""
    ts = events["ts"].astype(float)
    return events["sent_ts"].astype(float).fillna(ts) if "sent_ts" in events else ts


def process(batch_df, batch_id: int) -> None:
    spark = batch_df.sparkSession
    spark.sparkContext.setLocalProperty("spark.scheduler.pool", "games")   # FAIR: beside the session query
    batch_df.persist()   # Kafka is read once: the events and the archive both come from this copy
    try:
        process_games(batch_df, batch_id)
    finally:
        batch_df.unpersist()


def process_games(batch_df, batch_id: int) -> None:
    t0 = time.time()
    st = Stages()
    events = batch_df.toPandas()
    st.lap("collect")
    if events.empty:
        return
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # one file per micro-batch: each file costs several round trips on a mounted folder
    batch_df.coalesce(1).write.mode("append").parquet(str(config.STREAM_ARCHIVE_DIR / f"date={day}"))
    st.lap("archive")
    if not LIVE.refresh():
        log.warning("no trained model yet (models/current.json); events archived, not scored")
        return
    st.lap("model")
    touched = update_state(events)
    st.lap("state")
    sent = sent_times(events)
    batch_ts = sent.groupby(events["game_id"]).min().dropna().to_dict()  # oldest event: worst case
    scores, alerts = score_games(touched, batch_ts, st)
    write_es(scores, config.IX_GAME_SCORES_LIVE)
    write_es(alerts, config.IX_ALERTS)
    st.lap("es")
    for a in alerts:
        kafka_util.send(prod(), config.T_ALERTS, a["game_id"], a)
    if alerts:
        prod().flush(5)
    st.lap("kafka")
    done = time.time()
    lat = done - sent.dropna().to_numpy()
    METRICS.write("games", batch=batch_id, start=t0, done=done, events=len(events),
                  moves=int((events["type"] == "move").sum()), games=len(touched), scores=len(scores),
                  alerts=len(alerts), stages=st.rounded(), lat=Metrics.histogram(lat))
    log.warning("batch %d: %d events, %d games, %d scores, %d alerts, max move->score latency %.1f s, %.1f s",
                batch_id, len(events), len(touched), len(scores), len(alerts), lat.max() if lat.size else -1,
                done - t0)


# ---------------------------------------------------------------- player sessions

def session_step(key, pdfs, state):
    """applyInPandasWithState: fold a player's new events into their session, kept as Spark state."""
    player, speed = key
    if state.hasTimedOut:   # the watermark passed their last move + SESSION_GAP_S: emit it closed, drop it
        session = json.loads(state.get[0])
        state.remove()
        yield pd.DataFrame([S.summary_row(session, closed=True)])
        return
    session = json.loads(state.get[0]) if state.exists else S.new_session(player, speed)
    frames = [pdf for pdf in pdfs if len(pdf)]
    ended, session = S.fold(session, pd.concat(frames, ignore_index=True)) if frames else ([], session)
    for old in ended:   # idle for longer than SESSION_GAP_S within this batch's events
        yield pd.DataFrame([S.summary_row(old, closed=True)])
    if not session["games"]:
        if state.exists:
            state.remove()
        return
    state.update((json.dumps(session),))
    state.setTimeoutTimestamp(max(int((session["last_ts"] + S.SESSION_GAP_S) * 1000),
                                  state.getCurrentWatermarkMs() + 1))
    yield pd.DataFrame([S.summary_row(session, closed=False)])


def score_sessions(rows: pd.DataFrame, st: Stages | None = None) -> tuple[list[dict], list[dict], int]:
    """Score each updated session like a batch player; update `live_players`; return ES docs, alerts and
    how many sessions hold two or more games."""
    from pymongo import UpdateOne

    st = st or Stages()
    now = datetime.now(timezone.utc)
    players = db()[config.C_LIVE_PLAYERS]
    created = {d["_id"]: d.get("created_at") for d in db().labels.find(
        {"_id": {"$in": list(rows["player"].unique())}}, {"created_at": 1})}
    seen = {d["_id"]: d for d in players.find({"_id": {"$in": list(rows["session_id"])}}, {"alerted": 1})}
    st.lap("score_read")
    recs = rows.to_dict("records")
    feats_games = S.sessions_features([json.loads(r["session"]) for r in recs])   # every session in one pass
    ages = [_age_days(created.get(r["player"]), _event_time(r["last_ts"])) for r in recs]
    risks = session_scores([f for f, _ in feats_games], ages, LIVE.baselines, LIVE.model)
    docs, alerts, ops, watch, multi = [], [], [], [], 0
    for r, (feats, games), (risk, reasons) in zip(recs, feats_games, risks, strict=True):
        r["n_games"], r["n_eval_moves"] = len(games), sum(g["n_eval_moves"] for g in games)
        multi += r["n_games"] >= 2
        was = bool((seen.get(r["session_id"]) or {}).get("alerted"))
        alert = S.should_alert(risk, LIVE.threshold, int(r["n_games"]), int(r["n_eval_moves"]), was)
        upd = {"$set": {"player": r["player"], "speed": r["speed"], "n_games": int(r["n_games"]),
                        "n_eval_moves": int(r["n_eval_moves"]), "games": games, "risk": risk, "reasons": reasons,
                        "features": {k: (feats or {}).get(k) for k in S.SHOWN}, "first_ts": r["first_ts"],
                        "last_ts": r["last_ts"], "closed": bool(r["closed"]), "model_version": LIVE.version,
                        "updated_at": now}}
        if risk is not None:
            upd["$push"] = {"risk_hist": {"$each": [{"ts": r["last_ts"], "n_games": int(r["n_games"]),
                                                     "n_eval_moves": int(r["n_eval_moves"]), "risk": risk}],
                                          "$slice": -200}}
        if alert:
            upd["$set"].update({"alerted": True, "alerted_at": now})
        ops.append(UpdateOne({"_id": r["session_id"]}, upd, upsert=True))
        if risk is None:
            continue
        ph = storage.player_hash(r["player"])
        # the session id's start, not first_ts: first_ts moves on once a long session drops its oldest games
        sid = f"{ph}|{r['speed']}|{r['session_id'].rsplit('|', 1)[1]}"
        docs.append({"doc_id": sid, "player_hash": ph, "speed": r["speed"], "n_games": int(r["n_games"]),
                     "n_eval_moves": int(r["n_eval_moves"]), "risk_score": risk, "reasons": reasons,
                     "ts": now.isoformat(), "closed": bool(r["closed"]), "alerted": was or alert,
                     "model_version": LIVE.version})
        if alert:
            last = games[-1]["game_id"] if games else None
            alerts.append({"doc_id": f"{sid}|player", "kind": "player", "game_id": last, "player_hash": ph,
                           "speed": r["speed"], "risk_score": risk, "reasons": reasons, "n_games": int(r["n_games"]),
                           "n_eval_moves": int(r["n_eval_moves"]), "ts": now.isoformat(),
                           "url": f"https://lichess.org/{last}" if last else None})
            watch.append(UpdateOne({"_id": r["player"]}, {"$max": {"score": risk}, "$set": {
                "speed": r["speed"], "reasons": reasons, "updated_at": now.isoformat()}}, upsert=True))
    st.lap("score_compute")
    if ops:
        players.bulk_write(ops, ordered=False)
    if watch:
        db()[config.C_WATCHLIST].bulk_write(watch, ordered=False)
    st.lap("score_write")
    return docs, alerts, multi


def session_scores(feats: list[dict | None], ages: list[float], baselines: pd.DataFrame,
                   model) -> list[tuple[float | None, list[str]]]:
    """(risk, reasons) of each session from its player features (None: not scored), like a batch player:
    z-scores against peers, account age, the model; all sessions of a micro-batch in one call."""
    out: list[tuple[float | None, list[str]]] = [(None, []) for _ in feats]
    have = [i for i, f in enumerate(feats) if f]
    if not have:
        return out
    X = F.add_z_scores(pd.DataFrame([feats[i] for i in have]), baselines)
    X["account_age_days"] = [ages[i] for i in have]
    z = X[[f"z_{k}" for k in F.SUSPICION_DIRECTION]].to_dict("records")
    for i, risk, zr in zip(have, model.predict(X), z, strict=True):
        out[i] = (float(risk), M.top_reasons(zr))
    return out


def process_sessions(batch_df, batch_id: int) -> None:
    t0 = time.time()
    st = Stages()
    batch_df.sparkSession.sparkContext.setLocalProperty("spark.scheduler.pool", "sessions")
    rows = batch_df.toPandas()   # the only action: the state update runs once per micro-batch
    st.lap("collect")
    if rows.empty or not LIVE.refresh():
        return
    docs, alerts, multi = score_sessions(rows, st)
    write_es(docs, config.IX_PLAYER_SESSIONS_LIVE)
    write_es(alerts, config.IX_ALERTS)
    st.lap("es")
    for a in alerts:
        kafka_util.send(prod(), config.T_ALERTS, a["doc_id"], a)
    if alerts:
        prod().flush(5)
    st.lap("kafka")
    done = time.time()
    METRICS.write("sessions", batch=batch_id, start=t0, done=done, rows=len(rows), multi=multi,
                  closed=int(rows["closed"].sum()), alerts=len(alerts), stages=st.rounded())
    log.warning("sessions batch %d: %d updated (%d over 2+ games, %d closed), %d player alerts, %.1f s",
                batch_id, len(rows), multi, int(rows["closed"].sum()), len(alerts), done - t0)


def session_rows(events):
    """moves.evaluated -> one row per player event: a move goes to the player who made it, the end of a
    game to both players (it carries the result)."""
    from pyspark.sql import functions as fn

    def side(colour: str, me: str, opp: str):
        return fn.struct(fn.lit(colour).alias("pside"), fn.col(me).alias("player"),
                         fn.col(f"{me}_elo").alias("elo"), fn.col(f"{opp}_elo").alias("opp_elo"))

    return (events.where(fn.col("type").isin("move", "end"))
            .withColumn("p", fn.explode(fn.array(side("w", "white", "black"), side("b", "black", "white"))))
            .select("type", "game_id", "speed", "base_s", "ply", "side", "result", "ts", *S.MOVE_KEYS, "p.*")
            .where(fn.col("player").isNotNull() & fn.col("speed").isNotNull() & fn.col("ts").isNotNull()
                   & ((fn.col("type") == "end") | (fn.col("side") == fn.col("pside"))))
            .withColumn("event_time", fn.col("ts").cast("timestamp")))


def progress_listener():
    """Spark's own report of every trigger (rows, durations, watermark, state size, offsets behind)."""
    from pyspark.sql.streaming import StreamingQueryListener

    class ProgressLog(StreamingQueryListener):
        def onQueryStarted(self, event):
            METRICS.write("started", name=event.name, id=str(event.id))

        def onQueryProgress(self, event):
            METRICS.write("progress", progress=json.loads(event.progress.json))

        def onQueryIdle(self, event):
            pass

        def onQueryTerminated(self, event):
            METRICS.write("terminated", id=str(event.id), exception=event.exception)

    return ProgressLog()


def main():
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    # the two queries share the job's cores: with FAIR pools the game query's small jobs get the next
    # free task slot instead of queueing behind a whole session micro-batch
    spark = get_spark("s1_live_scoring", {"spark.scheduler.mode": "FAIR"})
    from pyspark.sql import functions as fn
    from pyspark.sql.streaming.state import GroupStateTimeout

    if config.STREAM_METRICS:
        spark.streams.addListener(progress_listener())
    for attempt in range(1, 37):   # Docker can start this job before Elasticsearch accepts connections
        try:
            storage.ensure_es_indices()
            break
        except Exception as exc:  # noqa: BLE001 - connection refused while it boots: wait, up to 3 minutes
            if attempt == 36:
                raise
            log.warning("Elasticsearch not ready (%s); trying again in 5 s", str(exc)[:120])
            time.sleep(5)
    raw = (spark.readStream.format("kafka")
           .option("kafka.bootstrap.servers", config.KAFKA_BOOTSTRAP)
           .option("subscribe", config.T_MOVES_EVALUATED)
           .option("startingOffsets", config.STREAM_STARTING_OFFSETS)
           .option("failOnDataLoss", "false")
           .load())
    events = raw.select(fn.from_json(fn.col("value").cast("string"), move_event_schema()).alias("e")).select("e.*")
    (events.writeStream.queryName("games").foreachBatch(process)
     .trigger(processingTime="5 seconds")
     .option("checkpointLocation", str(config.CHECKPOINT_DIR / "s1"))
     .start())

    # player sessions: Spark state per player x time control; late events up to 2 minutes are still
    # folded in, and a player idle for SESSION_GAP_S of event time is closed by the timeout
    spark.conf.set("spark.sql.shuffle.partitions", SESSION_PARTITIONS)
    sessions = (session_rows(events).withWatermark("event_time", "2 minutes")
                .groupBy("player", "speed")
                .applyInPandasWithState(session_step, S.OUTPUT_DDL, S.STATE_DDL, "update",
                                        GroupStateTimeout.EventTimeTimeout))
    (sessions.writeStream.queryName("sessions").foreachBatch(process_sessions)
     .outputMode("update")   # a session's row again each time it changes
     .trigger(processingTime="10 seconds")
     .option("checkpointLocation", str(config.CHECKPOINT_DIR / "s1_sessions"))
     .start())
    spark.streams.awaitAnyTermination()


if __name__ == "__main__":
    main()
