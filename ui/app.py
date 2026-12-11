"""Review web app: review queue, player pages, game pages (batch and live) and a live watch screen.

Reads MongoDB (review_* from J7, live_games from the streaming job, player_profiles) and tails
Kafka for instant board updates. Writes only reviewer decisions (`reviews`) and follow requests.

    uvicorn ui.app:app --host 0.0.0.0 --port 8088
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from common import config, storage
from common import review as R
from ui.live_tail import LiveTail

log = logging.getLogger("ui")
STATIC = Path(__file__).parent / "static"
LIVE_WINDOW_S = 3 * 3600
STALE_S = 600          # no new move for 10 minutes: the feed moved on (TV switched, restart), treat as over
DECISIONS = {"cheating", "clean", "unsure"}
TAIL = LiveTail()


@asynccontextmanager
async def lifespan(_app):
    TAIL.start()
    yield
    TAIL.stop()


app = FastAPI(title="Chess Cheater Watchdog review", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")

_db = None
_db_lock = threading.Lock()
_baselines: tuple[float, pd.DataFrame | None] = (0.0, None)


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
    live = d.live_games.count_documents({"updated_at": {"$gte": since}, "ended": {"$ne": True}})
    alerts = d.live_games.count_documents({"updated_at": {"$gte": since}, "alerted.0": {"$exists": True}})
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
    rows = list(d.review_queue.find(filt, {"z": 0}).sort("rank", 1))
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
    live = list(d.live_games.find({"$or": [{"white": name}, {"black": name}], "updated_at": {"$gte": since}},
                                  {"moves": 0, "risk_hist": 0}))
    if not entries and not profiles and not live:
        raise HTTPException(404, "player not in the review data")
    review = d.reviews.find_one({"player": name}) or {}
    return {"player": name, "entries": entries, "profiles": profiles,
            "label": {k: _iso(label.get(k)) for k in ("tos_violation", "disabled", "created_at", "checked_at")},
            "review": {k: _iso(review.get(k)) for k in ("decision", "note", "decided_at", "history")},
            "live": [_live_row(g) for g in live]}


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
    for e in db().review_queue.find({"player": {"$in": players}, "speed": speed}, {"games": 0}).sort("month", -1):
        view["queue"].setdefault(e["player"], e)
    view["decisions"] = {p: {k: _iso(v) for k, v in d.items() if k != "history"}
                         for p, d in decisions_for(players).items()}
    return view


def live_view(game_id: str) -> dict | None:
    doc = db().live_games.find_one({"_id": game_id})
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
                    "alert_threshold": config.alert_threshold()}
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
    docs = {g["_id"]: g for g in db().live_games.find({"updated_at": {"$gte": since}},
                                                       {"moves": {"$slice": -1}, "risk_hist": 0})}
    tails = {t["game_id"]: t for t in TAIL.summaries() if t["last_ts"] >= time.time() - hours * 3600}
    rows = [_live_row(docs.get(gid, {"_id": gid}), tails.get(gid)) for gid in set(docs) | set(tails)]
    rows.sort(key=lambda r: (r["ended"], -max(r["risk_w"] or 0, r["risk_b"] or 0)))
    return {"rows": rows, "kafka": TAIL.ok}


def _clocks(tail: dict | None, doc: dict) -> dict:
    out = {"w": None, "b": None}
    moves = list((tail or {}).get("moves", {}).values()) or doc.get("moves", [])
    for m in sorted(moves, key=lambda m: m["ply"]):
        if m.get("clock_s") is not None:
            out[m["side"]] = m["clock_s"]
    return out


def board_state(ids: list[str]) -> dict[str, dict]:
    docs = {g["_id"]: g for g in db().live_games.find({"_id": {"$in": ids}},
                                                       {"moves": {"$slice": -1}, "risk_hist": 0})}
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
        row.update({"eval_cp": last_eval.get("eval_cp"), "mate": last_eval.get("mate"),
                    "eval_ply": last_eval.get("ply"), "clocks": _clocks(tail, doc),
                    "reasons_w": (doc.get("scores", {}).get("w") or {}).get("reasons", []),
                    "reasons_b": (doc.get("scores", {}).get("b") or {}).get("reasons", [])})
        out[gid] = row
    return out


@app.get("/api/live/stream")
def live_stream(ids: str = Query(..., description="comma-separated game ids"), max_s: int = 3600):
    """Server-sent events: the state of each selected game whenever it changes (checked every second)."""
    wanted = [i for i in ids.split(",") if re.fullmatch(r"[A-Za-z0-9]{8}", i)][:12]

    def events():
        sent: dict[str, str] = {}
        t_end = time.time() + max_s
        yield "retry: 3000\n\n"
        while time.time() < t_end:
            try:
                for gid, st in board_state(wanted).items():
                    body = json.dumps(st, default=str)
                    if sent.get(gid) != body:
                        sent[gid] = body
                        yield f"data: {body}\n\n"
            except Exception as exc:  # noqa: BLE001 - report and keep the stream open
                yield f"event: problem\ndata: {json.dumps(str(exc)[:200])}\n\n"
            yield ": keep-alive\n\n"
            time.sleep(1.0)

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
