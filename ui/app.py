"""Review web app: review queue, player pages, game pages (batch and live) and a live watch screen.

Reads MongoDB (review_* from J7, live_games from the streaming job, player_profiles) and tails
Kafka for instant board updates. Writes reviewer decisions (`reviews`), follow requests, on-demand
investigations (ui/investigate.py) and engine best moves for batch games (puzzles, engine overlay).

    uvicorn ui.app:app --host 0.0.0.0 --port 8088
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import chess
import pandas as pd
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from common import chessmath as cm
from common import config, engine, storage
from common import graph as GR
from common import review as R
from common import sessions as S
from ui.investigate import Investigator
from ui.live_tail import LiveTail

log = logging.getLogger("ui")
STATIC = Path(__file__).parent / "static"
LIVE_WINDOW_S = 3 * 3600
STALE_S = 600          # no new move for 10 minutes: the feed moved on (TV switched, restart), treat as over
DECISIONS = {"cheating", "clean", "unsure"}
TAIL = LiveTail()
# engine work for requests runs on 2 fixed threads (one Stockfish each), not on the web server's pool
ENGINE_POOL = ThreadPoolExecutor(2, thread_name_prefix="ui-sf")
PUZZLE_NODES = 150_000
EVAL_NODES = 200_000   # prediction / analysis boards: about 0.2 s a position


@asynccontextmanager
async def lifespan(_app):
    TAIL.start()
    INV.recover()
    yield
    TAIL.stop()


class RevalidatedStatic(StaticFiles):
    """The page's code and styles are checked again on every load (a 304 when unchanged), so a new
    app.js is used at once rather than after the browser's own guess at how long to cache it."""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if path.endswith((".js", ".css", ".html")):
            resp.headers["Cache-Control"] = "no-cache"
        return resp


app = FastAPI(title="Chess Cheater Watchdog review", lifespan=lifespan)
app.mount("/static", RevalidatedStatic(directory=STATIC), name="static")

_db = None
_db_lock = threading.Lock()
_baselines: tuple[float, pd.DataFrame | None] = (0.0, None)
_curves: tuple[float, pd.DataFrame | None] = (0.0, None)


def db():
    global _db
    with _db_lock:
        if _db is None:
            try:
                _db = storage.mongo_db()
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(503, f"MongoDB not reachable: {str(exc)[:100]}") from exc
        return _db


def baselines() -> pd.DataFrame | None:
    """Game-level peer baselines written by J7, cached for 10 minutes."""
    global _baselines
    ts, df = _baselines
    if df is None or time.time() - ts > 600:
        rows = list(db().review_baselines.find({}, {"_id": 0}))
        df = pd.DataFrame(rows) if rows else None
        _baselines = (time.time(), df)
    return df


def think_curves() -> pd.DataFrame | None:
    """Similar players' think time per difficulty bucket, written by J7, cached for 10 minutes."""
    global _curves
    ts, df = _curves
    if df is None or time.time() - ts > 600:
        rows = list(db().review_think_curves.find({}, {"_id": 0}))
        df = pd.DataFrame(rows) if rows else None
        _curves = (time.time(), df)
    return df


def think_points(d, games: list[dict]) -> list[dict]:
    """A player's moves in the listed games (one side each) as points for the think time chart."""
    side = {g["game_id"]: g["side"] for g in games}
    docs = d.review_games.find({"_id": {"$in": list(side)}},
                               {"moves.ply": 1, "moves.side": 1, "moves.san": 1, "moves.swing": 1,
                                "moves.think_s": 1, "meta.utc_ts": 1})
    out = []
    for doc in docs:
        for m in doc.get("moves", []):
            if m.get("side") == side[doc["_id"]] and m.get("swing") is not None and m.get("think_s") is not None:
                out.append({"game_id": doc["_id"], "ply": m["ply"], "san": m.get("san"), "swing": m["swing"],
                            "think_s": m["think_s"], "utc_ts": (doc.get("meta") or {}).get("utc_ts")})
    return out


INV = Investigator(lambda: db(), lambda: baselines())


def _iso(x):
    return x.isoformat() if isinstance(x, datetime) else x


def decisions_for(players: list[str]) -> dict[str, dict]:
    if not players:
        return {}
    return {d["player"]: d for d in db().reviews.find({"player": {"$in": players}}, {"history": 0})}


# ---------------------------------------------------------------- pages

@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


# ---------------------------------------------------------------- overview and queue

@app.get("/api/summary")
def summary():
    d = db()
    months = sorted(d.review_queue.distinct("month"), reverse=True)
    since = datetime.now(timezone.utc) - timedelta(seconds=LIVE_WINDOW_S)
    live = d[config.C_LIVE_GAMES].count_documents({"updated_at": {"$gte": since}, "ended": {"$ne": True}})
    alerts = d[config.C_LIVE_GAMES].count_documents({"updated_at": {"$gte": since}, "alerted.0": {"$exists": True}})
    counts = {r["_id"]: r["n"] for r in d.reviews.aggregate([{"$group": {"_id": "$decision", "n": {"$sum": 1}}}])}
    return {"months": months, "queue": d.review_queue.count_documents({"month": months[0]}) if months else 0,
            "decisions": counts, "live_games": live, "live_alerts": alerts, "kafka": TAIL.ok,
            "alert_threshold": config.alert_threshold()}


@app.get("/api/queue")
def queue(month: str | None = None, speed: str | None = None, status: str = "all", q: str | None = None):
    d = db()
    if not month:
        months = sorted(d.review_queue.distinct("month"), reverse=True)
        month = months[0] if months else None
    filt = {"month": month}
    if speed:
        filt["speed"] = speed
    if q:
        filt["player"] = {"$regex": re.escape(q.lower())}
    rows = list(d.review_queue.find(filt, {"z": 0, "explain": 0}).sort("rank", 1))
    dec = decisions_for(list({r["player"] for r in rows}))
    out = []
    for r in rows:
        r["decision"] = (dec.get(r["player"]) or {}).get("decision")
        r["n_listed_games"] = len(r.pop("games", []))
        if status == "open" and r["decision"]:
            continue
        if status in DECISIONS and r["decision"] != status:
            continue
        out.append(r)
    return {"month": month, "rows": out}


@app.get("/api/player/{name}")
def player(name: str):
    d = db()
    name = name.lower()
    entries = list(d.review_queue.find({"player": name}).sort([("month", -1), ("rank", 1)]))
    profiles = list(d.player_profiles.find({"player": name}, {"_id": 0}))
    label = d.labels.find_one({"_id": name}) or {}
    since = datetime.now(timezone.utc) - timedelta(seconds=LIVE_WINDOW_S)
    live = list(d[config.C_LIVE_GAMES].find({"$or": [{"white": name}, {"black": name}], "updated_at": {"$gte": since}},
                                            {"moves": 0, "risk_hist": 0}).sort("updated_at", -1))
    sessions = [_session_row(s) for s in
                d[config.C_LIVE_PLAYERS].find({"player": name}, SESSION_PROJ).sort("last_ts", -1)]
    opponents = player_opponents(d, name)
    if not entries and not profiles and not live and not sessions and not opponents:
        raise HTTPException(404, "player not in the review data")
    review = d.reviews.find_one({"player": name}) or {}
    curves = think_curves()
    for e in entries:
        e["think_curve"] = R.think_curve_for(curves, e.get("speed"), e.get("band"))
        e["think_points"] = think_points(d, e.get("games", []))
    return {"player": name, "entries": entries, "profiles": profiles, "difficulty_edges": R.DIFFICULTY_EDGES,
            "alert_threshold": config.alert_threshold(),
            "label": {k: _iso(label.get(k)) for k in ("tos_violation", "disabled", "created_at", "checked_at")},
            "review": {k: _iso(review.get(k)) for k in ("decision", "note", "decided_at", "history")},
            "live": [_live_row(g) for g in live], "sessions": sessions, "session_rules": SESSION_RULES,
            "opponents": opponents}


def _status(label: dict | None) -> str:
    if not label:
        return "unknown"
    return "flagged" if label.get("tos_violation") else "closed" if label.get("disabled") else "open"


def player_opponents(d, name: str) -> dict | None:
    """The player's opponents in the lake's games (J8), with each opponent's Lichess status now."""
    pairs = list(d.opponent_pairs.find({"$or": [{"a": name}, {"b": name}]}, {"_id": 0}))
    if not pairs:
        return None
    opps = [p["b"] if p["a"] == name else p["a"] for p in pairs]
    status_of = {lab["_id"]: _status(lab) for lab in d.labels.find({"_id": {"$in": opps}},
                                                                    {"tos_violation": 1, "disabled": 1})}
    out = GR.opponents(name, pairs, status_of)
    out["cluster"] = d.graph_clusters.find_one({"members.player": name},
                                               {"size": 1, "banned": 1, "leads": 1, "games": 1})
    out["farming"] = list(d.graph_farming.find({"$or": [{"winner": name}, {"loser": name}]}))
    summary = d.graph_summary.find_one({"_id": "latest"}, {"months": 1, "windows": 1, "built_at": 1}) or {}
    for k in ("months", "windows", "built_at"):
        out[k] = summary.get(k)
    return out


class Decision(BaseModel):
    player: str
    decision: str | None = None   # cheating | clean | unsure | None to clear
    note: str = ""
    game_id: str | None = None


@app.post("/api/review")
def review(dec: Decision):
    if dec.decision is not None and dec.decision not in DECISIONS:
        raise HTTPException(400, f"decision must be one of {sorted(DECISIONS)} or null")
    now = datetime.now(timezone.utc)
    player = dec.player.lower()
    entry = {"decision": dec.decision, "note": dec.note[:2000], "game_id": dec.game_id, "at": now}
    db().reviews.update_one({"_id": f"player:{player}"},
                            {"$set": {"player": player, "decision": dec.decision, "note": dec.note[:2000],
                                      "decided_at": now},
                             "$push": {"history": {"$each": [entry], "$slice": -50}}}, upsert=True)
    return {"ok": True, "player": player, "decision": dec.decision}


# ---------------------------------------------------------------- games

@app.get("/api/game/{game_id}")
def game(game_id: str):
    view = live_view(game_id) or db().review_games.find_one({"_id": game_id})
    if view is None:
        raise HTTPException(404, "game not found in the review export or the live store")
    view.setdefault("source", "batch")
    players = [p for p in (view["sides"]["w"].get("player"), view["sides"]["b"].get("player")) if p]
    speed = view["meta"].get("speed")
    view["queue"] = {}
    for e in db().review_queue.find({"player": {"$in": players}, "speed": speed},
                                    {"games": 0, "explain": 0}).sort("month", -1):
        view["queue"].setdefault(e["player"], e)
    for p in players:
        if p in view["queue"]:
            continue
        inv = db().investigations.find_one({"_id": p, "status": "done"}, {"speeds": 1, "profile": 1})
        sp = next((s for s in (inv or {}).get("speeds", []) if s["speed"] == speed), None)
        if sp:
            prof = inv.get("profile") or {}
            view["queue"][p] = {**sp, "player": p, "month": "investigation", "rank": None,
                                "label": 1 if prof.get("tos_violation") else (None if prof.get("disabled") else 0),
                                "disabled": prof.get("disabled"), "source": "investigation"}
    view["decisions"] = {p: {k: _iso(v) for k, v in d.items() if k != "history"}
                         for p, d in decisions_for(players).items()}
    curves = think_curves()
    view["think_curves"] = {s: R.think_curve_for(curves, speed, view["sides"][s].get("elo")) for s in ("w", "b")}
    view["difficulty_edges"] = R.DIFFICULTY_EDGES
    return view


def live_view(game_id: str) -> dict | None:
    doc = db()[config.C_LIVE_GAMES].find_one({"_id": game_id})
    tail = TAIL.snapshot(game_id)
    if doc is None and tail is None:
        return None
    doc = doc or {}
    tmeta = (tail or {}).get("meta", {})
    meta = {k: doc.get(k, tmeta.get(k)) for k in ("white", "black", "white_elo", "black_elo", "speed", "base_s",
                                                    "inc_s", "source")}
    meta.update({"result": doc.get("result"), "ended": bool(doc.get("ended") or (tail or {}).get("finished")),
                 "url": f"https://lichess.org/{game_id}"})
    evaluated = {}
    for m in doc.get("moves", []):
        evaluated[m["ply"]] = m
    raw = {int(k): v for k, v in (tail or {}).get("moves", {}).items()}
    moves = []
    for p in sorted(set(evaluated) | set(raw)):
        m = dict(raw.get(p, {}))
        m.update({k: v for k, v in evaluated.get(p, {}).items() if v is not None})
        moves.append(m)
    seen = _last_seen(doc, {"last_ts": (tail or {}).get("last_ts")})
    clock = live_clock(moves, meta.get("base_s"), meta["ended"] or time.time() - seen > STALE_S)
    scores = doc.get("scores", {})
    features = {s: (scores.get(s) or {}).get("features") or {} for s in ("w", "b")}
    peers = {s: R.peers_for(baselines(), meta.get("speed"), meta.get("white_elo" if s == "w" else "black_elo"))
             for s in ("w", "b")}
    view = R.game_view(meta, moves, features, peers, (tail or {}).get("start_fen"))
    for m in view["moves"]:
        m["pending"] = m["ply"] not in evaluated
    view["_id"] = game_id
    view["source"] = "live"
    view["flagged_sides"] = sorted(doc.get("alerted", []))
    view["live"] = {"scores": {s: {k: v for k, v in (scores.get(s) or {}).items() if k != "features"}
                               for s in ("w", "b")},
                    "risk_hist": doc.get("risk_hist", {}), "updated_at": _iso(doc.get("updated_at")),
                    "alert_threshold": config.alert_threshold(), "clock": clock}
    # each player's live session that includes this game (the streaming job's per-player state)
    view["sessions"] = {}
    for s, who in (("w", meta.get("white")), ("b", meta.get("black"))):
        ses = db()[config.C_LIVE_PLAYERS].find_one({"player": who, "games.game_id": game_id}, SESSION_PROJ,
                                         sort=[("last_ts", -1)]) if who else None
        view["sessions"][s] = _session_row(ses) if ses else None
    view["session_rules"] = SESSION_RULES
    view["now"] = time.time()
    return view


# ---------------------------------------------------------------- live screen

def _last_seen(g: dict, t: dict) -> float:
    upd = g.get("updated_at")
    if upd is not None and upd.tzinfo is None:
        upd = upd.replace(tzinfo=timezone.utc)
    return max(t.get("last_ts") or 0.0, upd.timestamp() if upd is not None else 0.0)


def _live_row(g: dict, t: dict | None = None) -> dict:
    t = t or {}
    sc = g.get("scores", {})
    last = (g.get("moves") or [None])[-1] if g.get("moves") else None
    seen = _last_seen(g, t)
    stale = time.time() - seen > STALE_S
    return {"game_id": g.get("_id") or t.get("game_id"),
            **{k: g.get(k, t.get(k)) for k in ("white", "black", "white_elo", "black_elo", "speed", "source")},
            "ply": max(t.get("ply") or 0, (last or {}).get("ply") or 0, max((sc.get(s) or {}).get("ply") or 0
                                                                          for s in ("w", "b"))),
            "fen": t.get("fen") or (last or {}).get("fen"), "last_uci": t.get("last_uci") or (last or {}).get("uci"),
            "ended": bool(g.get("ended") or t.get("finished") or stale), "stale": stale and not g.get("ended"),
            "result": g.get("result"), "idle_s": round(time.time() - seen) if seen else None,
            "risk_w": (sc.get("w") or {}).get("risk"), "risk_b": (sc.get("b") or {}).get("risk"),
            "alerted": g.get("alerted", []), "updated_at": _iso(g.get("updated_at"))}


@app.get("/api/live/games")
def live_games(hours: float = 3.0):
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    docs = {g["_id"]: g for g in db()[config.C_LIVE_GAMES].find({"updated_at": {"$gte": since}},
                                                       {"moves": {"$slice": -1}, "risk_hist": 0})}
    tails = {t["game_id"]: t for t in TAIL.summaries() if t["last_ts"] >= time.time() - hours * 3600}
    rows = [_live_row(docs.get(gid, {"_id": gid}), tails.get(gid)) for gid in set(docs) | set(tails)]
    rows.sort(key=lambda r: (r["ended"], -max(r["risk_w"] or 0, r["risk_b"] or 0)))
    return {"rows": rows, "kafka": TAIL.ok}


SESSION_PROJ = {"risk_hist": 0, "features": 0}
SESSION_RULES = {"min_games": S.MIN_GAMES_FOR_ALERT, "min_moves": S.MIN_MOVES_FOR_ALERT, "gap_s": S.SESSION_GAP_S,
                 "max_games": S.MAX_GAMES}


def _session_row(s: dict) -> dict:
    """A live player session as the screens show it (see common.sessions)."""
    n_games, n_moves = int(s.get("n_games") or 0), int(s.get("n_eval_moves") or 0)
    return {"session_id": s["_id"], "player": s.get("player"), "speed": s.get("speed"), "n_games": n_games,
            "n_eval_moves": n_moves, "risk": s.get("risk"), "reasons": s.get("reasons", []),
            "games": s.get("games", []), "first_ts": s.get("first_ts"), "last_ts": s.get("last_ts"),
            "idle_s": round(time.time() - s["last_ts"]) if s.get("last_ts") else None,
            "closed": bool(s.get("closed")), "alerted": bool(s.get("alerted")),
            "enough": n_games >= S.MIN_GAMES_FOR_ALERT and n_moves >= S.MIN_MOVES_FOR_ALERT,
            "model_version": s.get("model_version"), "updated_at": _iso(s.get("updated_at"))}


@app.get("/api/live/players")
def live_players(hours: float = 3.0, limit: int = 100):
    """Live player sessions: each player's live games scored together by the streaming job.
    Alerted first, then sessions with enough games and moves to judge, then by risk. A session counts
    when its last move is recent: closing an old session (as after a restart of the stream) updates it
    without bringing it back."""
    since = datetime.now(timezone.utc).timestamp() - hours * 3600
    rows = [_session_row(s) for s in db()[config.C_LIVE_PLAYERS].find({"last_ts": {"$gte": since}}, SESSION_PROJ)]
    rows.sort(key=lambda r: (not r["alerted"], not r["enough"], r["n_games"] < 2, r["closed"], -(r["risk"] or 0)))
    return {"rows": rows[:limit], "n": len(rows), "multi": sum(r["n_games"] >= 2 for r in rows),
            "rules": SESSION_RULES}


# ---------------------------------------------------------------- opponent graph (J8)

CLUSTER_PREVIEW = 14     # members listed per cluster on the overview (leads first)


@app.get("/api/graph")
def graph_overview():
    """J8's summary, its clusters (the first members of each, leads first) and the farming series."""
    d = db()
    summary = d.graph_summary.find_one({"_id": "latest"})
    if not summary:
        raise HTTPException(404, "no opponent graph yet: run J8 (make graph)")
    clusters = list(d.graph_clusters.find({}, {"edges": 0, "members": {"$slice": CLUSTER_PREVIEW}})
                    .sort([("size", -1), ("games", -1)]))
    farming = sorted(d.graph_farming.find(), key=lambda f: (-len(f["evidence"]), -f["games"], f["_id"]))
    return {"summary": summary, "clusters": clusters, "farming": farming}


@app.get("/api/graph/cluster/{cluster_id}")
def graph_cluster(cluster_id: str):
    doc = db().graph_clusters.find_one({"_id": cluster_id})
    if not doc:
        raise HTTPException(404, "no such cluster: a rerun of J8 renumbers them")
    return doc


def live_clock(moves: list[dict], base_s, ended: bool) -> dict:
    """Both clocks as of the last move and when it arrived (`since`, epoch seconds).

    The side to move's clock runs from `since`: the browser counts it down. Lichess starts the clocks
    only after each side's first move, so nothing runs before ply 2, nor after the game ended.
    """
    clk = {"w": base_s, "b": base_s}
    moves = sorted(moves, key=lambda m: m.get("ply") or 0)
    for m in moves:
        for s in ("w", "b"):
            if m.get(f"clock_{s}") is not None:
                clk[s] = m[f"clock_{s}"]
        if m.get("clock_s") is not None and m.get("side") in clk:
            clk[m["side"]] = m["clock_s"]
    last = moves[-1] if moves else None
    turn = ("b" if last.get("side") == "w" else "w") if last else "w"
    since = last.get("ts") if last else None
    running = bool(last and since and not ended and (last.get("ply") or 0) >= 2)
    return {"w": clk["w"], "b": clk["b"], "turn": turn, "since": since, "running": running}


def engine_stats(moves: list[dict]) -> dict[str, dict]:
    """Per side, after the opening: moves with a known engine choice, how many matched it,
    the current run of matches and the longest run."""
    out = {}
    for s in ("w", "b"):
        own = sorted((m for m in moves if m.get("side") == s and (m.get("ply") or 0) > cm.BOOK_PLIES
                      and m.get("engine_match") is not None), key=lambda m: m["ply"])
        cur = longest = 0
        for m in own:
            cur = cur + 1 if m["engine_match"] else 0
            longest = max(longest, cur)
        out[s] = {"known": len(own), "match": sum(1 for m in own if m["engine_match"]), "streak": cur,
                  "longest": longest}
    return out


BOARD_FIELDS = ["white", "black", "white_elo", "black_elo", "speed", "source", "base_s", "ended", "result",
                "alerted", "updated_at", "scores"] + [f"moves.{k}" for k in ("ply", "side", "uci", "fen", "eval_cp",
                                                                             "mate", "clock_s", "engine_match",
                                                                             "best_after", "ts")]


def board_state(ids: list[str]) -> dict[str, dict]:
    docs = {g["_id"]: g for g in db()[config.C_LIVE_GAMES].find({"_id": {"$in": ids}}, dict.fromkeys(BOARD_FIELDS, 1))}
    for d in docs.values():
        d["moves"] = sorted(d.get("moves", []), key=lambda m: m.get("ply") or 0)
    out = {}
    for gid in ids:
        tail = TAIL.snapshot(gid)
        doc = docs.get(gid, {"_id": gid})
        tsum = None
        if tail:
            last = tail["moves"][max(tail["moves"])] if tail["moves"] else None
            tsum = {"game_id": gid, **tail["meta"], "ply": last["ply"] if last else 0,
                    "fen": last["fen"] if last else tail.get("start_fen"),
                    "last_uci": last.get("uci") if last else None, "finished": tail.get("finished", False),
                    "last_ts": tail["last_ts"]}
        if not tail and gid not in docs:
            out[gid] = {"game_id": gid, "missing": True}
            continue
        row = _live_row(doc, tsum)
        row.pop("idle_s", None)   # changes every second: would resend every board each tick
        last_eval = (doc.get("moves") or [{}])[-1] if doc.get("moves") else {}
        clock_moves = list((tail or {}).get("moves", {}).values()) or doc.get("moves", [])
        base_s = doc.get("base_s") or ((tail or {}).get("meta") or {}).get("base_s")
        row.update({"eval_cp": last_eval.get("eval_cp"), "mate": last_eval.get("mate"),
                    "eval_ply": last_eval.get("ply"), "clock": live_clock(clock_moves, base_s, row["ended"]),
                    "engine": engine_stats(doc.get("moves", [])),
                    # the engine's suggestion is shown only while the board shows the evaluated position
                    "best_after": last_eval.get("best_after") if last_eval.get("ply") == row["ply"] else None,
                    "last_match": last_eval.get("engine_match"),
                    "reasons_w": (doc.get("scores", {}).get("w") or {}).get("reasons", []),
                    "reasons_b": (doc.get("scores", {}).get("b") or {}).get("reasons", [])})
        out[gid] = row
    return out


@app.get("/api/live/stream")
def live_stream(ids: str = Query(..., description="comma-separated game ids"), max_s: int = 3600):
    """Server-sent events: the state of each selected game whenever it changes.

    Wakes up as soon as the Kafka tail sees a move in one of these games, and at least every second for
    evals and risk scores (MongoDB). Each event carries the server time (`now`) for the running clocks.
    """
    wanted = [i for i in ids.split(",") if re.fullmatch(r"[A-Za-z0-9]{8}", i)][:12]

    def events():
        sent: dict[str, str] = {}
        t_end = time.time() + max_s
        seen = None
        yield "retry: 3000\n\n"
        while time.time() < t_end:
            t0 = time.time()
            try:
                for gid, st in board_state(wanted).items():
                    body = json.dumps(st, default=str)
                    if sent.get(gid) != body:
                        sent[gid] = body
                        yield f"data: {json.dumps({**st, 'now': round(time.time(), 3)}, default=str)}\n\n"
            except Exception as exc:  # noqa: BLE001 - report and keep the stream open
                yield f"event: problem\ndata: {json.dumps(str(exc)[:200])}\n\n"
            yield ": keep-alive\n\n"
            seen = TAIL.wait_change(wanted, seen, timeout=1.0)
            time.sleep(max(0.0, 0.1 - (time.time() - t0)))   # at most 10 updates a second

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


class Follow(BaseModel):
    game: str


GAME_ID = re.compile(r"(?:lichess\.org/)?([A-Za-z0-9]{8})(?:[A-Za-z0-9]{4})?(?:/(?:white|black))?/?(?:#\d+)?$")


def parse_game_id(text: str) -> str | None:
    m = GAME_ID.search(text.strip())
    return m.group(1) if m else None


@app.post("/api/live/follow")
def follow(req: Follow):
    gid = parse_game_id(req.game)
    if not gid:
        raise HTTPException(400, "give a Lichess game id or game URL, e.g. https://lichess.org/abcdEFGH")
    db().follow_requests.update_one({"_id": gid}, {"$set": {"status": "pending", "requested_at": time.time()}},
                                    upsert=True)
    return {"game_id": gid, "status": "pending"}


@app.get("/api/live/follow/{game_id}")
def follow_status(game_id: str):
    r = db().follow_requests.find_one({"_id": game_id})
    if not r:
        raise HTTPException(404, "no such request")
    return {"game_id": game_id, "status": r.get("status")}


# ---------------------------------------------------------------- investigate any player

class InvestigateReq(BaseModel):
    player: str
    games: int = 20


USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,29}$")


@app.post("/api/investigate")
def investigate(req: InvestigateReq):
    name = re.sub(r"^.*lichess\.org/@/", "", req.player.strip()).strip("/ ").lower()
    if not USER_RE.fullmatch(name):
        raise HTTPException(400, "give a Lichess username, e.g. DrNykterstein")
    cur = db().investigations.find_one({"_id": name}, {"status": 1})
    if cur and cur.get("status") in ("queued", "running"):
        return {"player": name, "status": cur["status"]}
    return INV.submit(name, max(5, min(60, req.games)))


def _inv_doc(d: dict) -> dict:
    return {k: _iso(v) for k, v in d.items()}


@app.get("/api/investigate/{name}")
def investigation(name: str):
    d = db().investigations.find_one({"_id": name.lower()})
    if not d:
        raise HTTPException(404, "no investigation for this player")
    return _inv_doc(d)


@app.get("/api/investigations")
def investigations(limit: int = 20):
    rows = db().investigations.find({}, {"games": 0}).sort("requested_at", -1).limit(limit)
    return {"rows": [_inv_doc(r) for r in rows], "threshold": config.alert_threshold()}


# ---------------------------------------------------------------- engine best moves and puzzles

@app.post("/api/game/{game_id}/engine")
def game_engine(game_id: str):
    """Add the engine's best move before each move (and whether the player chose it) to a stored game."""
    doc = db().review_games.find_one({"_id": game_id})
    if doc is None:
        raise HTTPException(404, "only stored games (batch or investigated) need this; live games have it already")
    moves = doc.get("moves", [])
    if moves and all(m.get("engine_best") is not None or m.get("ply", 0) == 0 for m in moves[1:]):
        return {"ok": True, "added": 0}
    done = ENGINE_POOL.submit(R.engine_pass, moves, doc.get("start_fen")).result(timeout=120)
    for m in done:
        tags = [t for t in m.get("tags", []) if t != "engine"]
        if m.get("engine_match") and m["ply"] > cm.BOOK_PLIES:
            tags.append("engine")
        m["tags"] = tags
    sides = doc["sides"]
    for s in ("w", "b"):
        sides[s]["summary"] = R.summary(done, s)
    db().review_games.update_one({"_id": game_id}, {"$set": {"moves": done, "sides": sides}})
    return {"ok": True, "added": len(done)}


def _fen_before(view: dict, ply: int) -> str:
    prev = [m for m in view["moves"] if m["ply"] < ply]
    return prev[-1]["fen"] if prev else (view.get("start_fen") or chess.STARTING_FEN)


@app.get("/api/game/{game_id}/puzzles")
def puzzles(game_id: str, side: str = "w", n: int = 5):
    """Positions where this side found a strong move in a hard spot: "find the move they played"."""
    view = game(game_id)
    own = [m for m in view["moves"] if m["side"] == side and m["ply"] > cm.BOOK_PLIES and m.get("uci")]
    picks = [m for m in own if m.get("suspicious")]
    picks.sort(key=lambda m: (-(m.get("swing") or 0)))
    if len(picks) < n:   # top up with other best moves in the sharpest positions
        rest = [m for m in own if "best" in (m.get("tags") or []) and m not in picks]
        rest.sort(key=lambda m: -(m.get("swing") or 0))
        picks += rest[: n - len(picks)]
    picks = sorted(picks[:n], key=lambda m: m["ply"])
    out = []
    for m in picks:
        fen = _fen_before(view, m["ply"])
        board = chess.Board(fen)
        out.append({"ply": m["ply"], "fen": fen, "to_move": "w" if board.turn == chess.WHITE else "b",
                    "legal": [mv.uci() for mv in board.legal_moves]})
    return {"game_id": game_id, "side": side, "player": view["sides"][side]["player"], "puzzles": out}


class Grade(BaseModel):
    fen: str
    uci: str
    played: str


def _pov(cp, mate, white_to_move: bool) -> float:
    v = cm.eval_to_cp(cp, mate)
    return (v if white_to_move else -v) if v is not None else 0.0


def _eval_text(cp, mate, white_to_move: bool) -> str:
    if mate is not None:
        m = mate if white_to_move else -mate
        return f"#{m}" if m > 0 else f"#-{abs(m)}"
    v = (cp or 0.0) * (1 if white_to_move else -1)
    return f"{v / 100:+.1f}"


def _grade(fen: str, uci: str, played: str) -> dict:
    board = chess.Board(fen)
    wtm = board.turn == chess.WHITE
    legal = {mv.uci() for mv in board.legal_moves}
    if uci not in legal:
        return {"legal": False}
    top = engine.analyse(board, nodes=PUZZLE_NODES, multipv=3)

    def after(move: str) -> dict:
        for ln in top["lines"]:
            if ln["uci"] == move:
                return ln
        b = board.copy()
        b.push_uci(move)
        r = engine.analyse(b, nodes=PUZZLE_NODES)
        return {"uci": move, "cp": r["cp"], "mate": r["mate"]}

    def describe(ln: dict) -> dict:
        return {"uci": ln["uci"], "san": board.san(chess.Move.from_uci(ln["uci"])),
                "pov": _pov(ln["cp"], ln["mate"], wtm), "text": _eval_text(ln["cp"], ln["mate"], wtm)}

    best = [describe(ln) for ln in top["lines"] if ln["uci"]]
    mine, theirs = describe(after(uci)), describe(after(played))
    only = len(best) >= 2 and best[0]["pov"] - best[1]["pov"] >= 150
    return {"legal": True, "found": uci == played, "user": mine, "played": theirs, "best": best,
            "only_move": only, "user_loss": max(0.0, best[0]["pov"] - mine["pov"]) if best else None,
            "played_is_best": bool(best) and best[0]["uci"] == played, "legal_count": len(legal)}


@app.post("/api/puzzle/grade")
def grade(req: Grade):
    try:
        return ENGINE_POOL.submit(_grade, req.fen, req.uci, req.played).result(timeout=60)
    except ValueError as exc:
        raise HTTPException(400, f"bad position or move: {exc}") from exc


# ---------------------------------------------------------------- boards you can play on

@lru_cache(maxsize=4096)
def position_info(fen: str) -> dict:
    """Legal moves of a position with their SAN and resulting FEN, so the browser can move pieces
    without a chess library: prediction and analysis lines, puzzles."""
    board = chess.Board(fen)
    if not board.is_valid():
        raise ValueError(f"not a legal position ({board.status()!r})")
    moves = []
    for mv in board.legal_moves:
        san = board.san(mv)
        board.push(mv)
        moves.append({"uci": mv.uci(), "san": san, "fen": board.fen()})
        board.pop()
    outcome = board.outcome()
    king = board.king(board.turn)
    return {"fen": board.fen(), "turn": "w" if board.turn == chess.WHITE else "b",
            "check": chess.square_name(king) if board.is_check() and king is not None else None,
            "over": outcome.termination.name.lower() if outcome else None, "moves": moves}


@app.get("/api/position")
def position(fen: str = Query(..., max_length=120)):
    try:
        return position_info(fen.strip())
    except ValueError as exc:
        raise HTTPException(400, f"bad position: {exc}") from exc


@lru_cache(maxsize=2048)
def _eval_fen(fen: str) -> dict:
    board = chess.Board(fen)
    r = engine.analyse(board, nodes=EVAL_NODES)
    pv_san, b = [], board.copy()
    for u in (r["lines"][0].get("pv") if r["lines"] else None) or []:
        mv = chess.Move.from_uci(u)
        if mv not in b.legal_moves:
            break
        pv_san.append(b.san(mv))
        b.push(mv)
        if len(pv_san) == 6:
            break
    return {"fen": fen, "eval_cp": r["cp"], "mate": r["mate"], "best": r["best"], "pv_san": pv_san}


@app.get("/api/eval")
def eval_position(fen: str = Query(..., max_length=120)):
    """Stockfish on one position (White's point of view), for the prediction and analysis boards."""
    try:
        position_info(fen.strip())   # validates
        return ENGINE_POOL.submit(_eval_fen, fen.strip()).result(timeout=30)
    except ValueError as exc:
        raise HTTPException(400, f"bad position: {exc}") from exc
