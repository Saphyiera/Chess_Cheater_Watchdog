"""S1 live scoring: Spark Structured Streaming over moves.evaluated. Two queries share the source.

Games (5-second micro-batches). For every game touched in a micro-batch:
  1. append its new moves to MongoDB `live_games` (the per-game state, kept 6 h)
  2. compute live game features for each side with common.features.game_features
  3. blend them with the player's history from `player_profiles` (live_player_vector)
  4. add z-scores against the model's baselines and score with the current batch model
  5. write game-scores-live; above the model's alert threshold (and after enough moves) write an alert
     to Elasticsearch and to the Kafka `alerts` topic
Raw events are archived to lake/archive/stream/date=YYYY-MM-DD as Parquet.

Player sessions (10-second micro-batches, common.sessions). Spark keeps one state per player and time
control (applyInPandasWithState with an event-time timeout): the moves of every live game we watched
them play, until they have been idle for 30 minutes. Each update scores the whole session like a
batch player and writes MongoDB `live_players` and Elasticsearch player-sessions-live; a session above
the threshold over two or more games raises a player alert (kind "player").

Elasticsearch writes use foreachBatch + a normal batch write, because the es-hadoop streaming
sink is broken on Spark 3.5.1+.

    spark-submit streaming/s1_live_scoring.py
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from datetime import datetime, timezone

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


LIVE = LiveModel()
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
        db().live_games.bulk_write(ops, ordered=False)
    return list(events["game_id"].unique())


def score_games(game_ids: list[str], batch_ts: dict[str, float] | None = None) -> tuple[list[dict], list[dict]]:
    """batch_ts: oldest producer timestamp per game in this micro-batch (for move->score latency)."""
    batch_ts = batch_ts or {}
    scores, alerts = [], []
    docs = list(db().live_games.find({"_id": {"$in": game_ids}}))
    players = {(d.get(side), d.get("speed")) for d in docs for side in ("white", "black") if d.get(side)}
    profiles = {(p["player"], p["speed"]): p for p in db().player_profiles.find(
        {"$or": [{"player": pl, "speed": sp} for pl, sp in players]})} if players else {}
    created = {d["_id"]: d.get("created_at") for d in db().labels.find(
        {"_id": {"$in": [p for p, _ in players]}}, {"created_at": 1})} if players else {}
    now = datetime.now(timezone.utc)

    for d in docs:
        moves = pd.DataFrame(d.get("moves", []))
        if moves.empty:
            continue
        moves = moves.drop_duplicates("ply", keep="last")
        for side, name, elo, opp in (("w", d.get("white"), d.get("white_elo"), d.get("black_elo")),
                                     ("b", d.get("black"), d.get("black_elo"), d.get("white_elo"))):
            sm = moves[moves["side"] == side]
            if sm.empty or not name:
                continue
            game = {"game_id": d["_id"], "side": side, "player": name, "speed": d.get("speed"),
                    "elo": elo, "opp_elo": opp, "result": d.get("result"), "base_s": d.get("base_s")}
            gf = F.game_features(sm, game)
            vec = F.live_player_vector(profiles.get((name, d.get("speed"))), gf)
            row = pd.DataFrame([{**vec, "player": name, "speed": d.get("speed"), "month": now.strftime("%Y-%m")}])
            row = F.add_z_scores(row, LIVE.baselines)
            c = created.get(name)
            row["account_age_days"] = (now - pd.Timestamp(c)).days if c else np.nan
            risk = float(LIVE.model.predict(row)[0])
            reasons = M.top_reasons(row.iloc[0])
            bts = batch_ts.get(d["_id"])
            latency = time.time() - bts if bts else None
            doc = {"doc_id": f"{d['_id']}_{side}", "game_id": d["_id"], "side": side,
                   "player_hash": storage.player_hash(name), "speed": d.get("speed"),
                   "ply": int(sm["ply"].max()), "risk_score": risk, "acc_mean": _num(gf.get("acc_mean")),
                   "reasons": reasons, "model_version": LIVE.version, "ts": now.isoformat(),
                   "latency_s": latency, "source": d.get("source"), "url": f"https://lichess.org/{d['_id']}",
                   "ended": bool(d.get("ended", False))}
            scores.append(doc)
            # the review app reads the latest score, the game features and the risk history from here
            keep = {k: _num(gf.get(k)) for k in F.GAME_FEATURE_COLS if k not in ("elo", "opp_elo")}
            db().live_games.update_one({"_id": d["_id"]}, {
                "$set": {f"scores.{side}": {"risk": risk, "reasons": reasons, "ply": doc["ply"], "ts": doc["ts"],
                                            "features": keep, "model_version": LIVE.version}},
                "$push": {f"risk_hist.{side}": {"ply": doc["ply"], "risk": risk}}})
            alerted = set(d.get("alerted", []))
            if (risk >= LIVE.threshold and gf.get("n_eval_moves", 0) >= MIN_MOVES_FOR_ALERT
                    and side not in alerted):
                alerts.append({k: doc[k] for k in ("game_id", "player_hash", "speed", "risk_score", "reasons",
                                                   "ts", "url")}
                              | {"doc_id": doc["doc_id"], "side": side, "kind": "game"})
                db().live_games.update_one({"_id": d["_id"]}, {"$addToSet": {"alerted": side}})
                # the watchlist is how live producers know whom to follow next time
                db().watchlist.update_one({"_id": name}, {"$max": {"score": risk},
                                                          "$set": {"speed": d.get("speed"), "reasons": reasons,
                                                                   "updated_at": now.isoformat()}}, upsert=True)
    return scores, alerts


def write_es(spark, docs: list[dict], index: str) -> None:
    if not docs:
        return
    try:
        df = spark.createDataFrame(pd.DataFrame(docs).drop(columns=["reasons"]).assign(
            reasons=[", ".join(d["reasons"]) for d in docs]))
        (df.write.format("org.elasticsearch.spark.sql")
           .option("es.nodes", config.ES_URL).option("es.nodes.wan.only", "true")
           .option("es.resource", index).option("es.mapping.id", "doc_id")
           .option("es.mapping.exclude", "doc_id").mode("append").save())
    except Exception as exc:  # noqa: BLE001 - connector jar missing: fall back to the Python client
        log.warning("es-hadoop write failed (%s); using the Python client", str(exc)[:200])
        storage.es_bulk(index, [{k: v for k, v in d.items() if k != "doc_id"} | {"_id": d["doc_id"]}
                                for d in docs], id_field="_id")


def process(batch_df, batch_id: int) -> None:
    t0 = time.time()
    spark = batch_df.sparkSession
    if batch_df.isEmpty():
        return
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    batch_df.write.mode("append").parquet(str(config.LAKE_DIR / "archive" / "stream" / f"date={day}"))
    if not LIVE.refresh():
        log.warning("no trained model yet (models/current.json); events archived, not scored")
        return
    events = batch_df.toPandas()
    touched = update_state(events)
    batch_ts = events.groupby("game_id")["ts"].min().dropna().to_dict()  # oldest event: worst case
    scores, alerts = score_games(touched, batch_ts)
    write_es(spark, scores, config.IX_GAME_SCORES_LIVE)
    write_es(spark, alerts, config.IX_ALERTS)
    for a in alerts:
        kafka_util.send(prod(), config.T_ALERTS, a["game_id"], a)
    if alerts:
        prod().flush(5)
    lat = [s["latency_s"] for s in scores if s.get("latency_s") is not None]
    log.warning("batch %d: %d events, %d games, %d scores, %d alerts, max move->score latency %.1f s, %.1f s",
                batch_id, len(events), len(touched), len(scores), len(alerts), max(lat) if lat else -1,
                time.time() - t0)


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
    for pdf in pdfs:
        S.add_events(session, pdf)
    if not session["games"]:
        return
    state.update((json.dumps(session),))
    state.setTimeoutTimestamp(max(int((session["last_ts"] + S.SESSION_GAP_S) * 1000),
                                  state.getCurrentWatermarkMs() + 1))
    yield pd.DataFrame([S.summary_row(session, closed=False)])


def _age_days(created, now: datetime) -> float:
    if not created:
        return np.nan
    c = pd.Timestamp(created)
    return float((now - (c.tz_localize("UTC") if c.tzinfo is None else c)).days)


def score_sessions(rows: pd.DataFrame) -> tuple[list[dict], list[dict]]:
    """Score each updated session like a batch player; update `live_players`; return ES docs and alerts."""
    from pymongo import UpdateOne

    now = datetime.now(timezone.utc)
    created = {d["_id"]: d.get("created_at") for d in db().labels.find(
        {"_id": {"$in": list(rows["player"].unique())}}, {"created_at": 1})}
    seen = {d["_id"]: d for d in db().live_players.find({"_id": {"$in": list(rows["session_id"])}}, {"alerted": 1})}
    docs, alerts, ops = [], [], []
    for r in rows.to_dict("records"):
        feats = json.loads(r["features"]) if r.get("features") else None
        games = json.loads(r["games"]) if r.get("games") else []
        risk, reasons = None, []
        if feats:
            vec = F.add_z_scores(pd.DataFrame([feats]), LIVE.baselines)
            vec["account_age_days"] = _age_days(created.get(r["player"]), now)
            risk = float(LIVE.model.predict(vec)[0])
            reasons = M.top_reasons(vec.iloc[0])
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
        sid = f"{ph}|{r['speed']}|{int(r['first_ts'])}"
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
            db().watchlist.update_one({"_id": r["player"]}, {"$max": {"score": risk},
                                                             "$set": {"speed": r["speed"], "reasons": reasons,
                                                                      "updated_at": now.isoformat()}}, upsert=True)
    if ops:
        db().live_players.bulk_write(ops, ordered=False)
    return docs, alerts


def process_sessions(batch_df, batch_id: int) -> None:
    t0 = time.time()
    if batch_df.isEmpty() or not LIVE.refresh():
        return
    rows = batch_df.toPandas()
    docs, alerts = score_sessions(rows)
    write_es(batch_df.sparkSession, docs, config.IX_PLAYER_SESSIONS_LIVE)
    write_es(batch_df.sparkSession, alerts, config.IX_ALERTS)
    for a in alerts:
        kafka_util.send(prod(), config.T_ALERTS, a["doc_id"], a)
    if alerts:
        prod().flush(5)
    multi = rows[rows["n_games"] >= 2]
    log.warning("sessions batch %d: %d updated (%d over 2+ games, %d closed), %d player alerts, %.1f s",
                batch_id, len(rows), len(multi), int(rows["closed"].sum()), len(alerts), time.time() - t0)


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


def main():
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    spark = get_spark("s1_live_scoring")
    from pyspark.sql import functions as fn
    from pyspark.sql.streaming.state import GroupStateTimeout

    storage.ensure_es_indices()
    raw = (spark.readStream.format("kafka")
           .option("kafka.bootstrap.servers", config.KAFKA_BOOTSTRAP)
           .option("subscribe", config.T_MOVES_EVALUATED)
           .option("startingOffsets", "latest")
           .option("failOnDataLoss", "false")
           .load())
    events = raw.select(fn.from_json(fn.col("value").cast("string"), move_event_schema()).alias("e")).select("e.*")
    (events.writeStream.foreachBatch(process)
     .trigger(processingTime="5 seconds")
     .option("checkpointLocation", str(config.DATA_DIR / "checkpoints" / "s1"))
     .start())

    # player sessions: Spark state per player x time control; late events up to 2 minutes are still
    # folded in, and a player idle for SESSION_GAP_S of event time is closed by the timeout
    spark.conf.set("spark.sql.shuffle.partitions", SESSION_PARTITIONS)
    sessions = (session_rows(events).withWatermark("event_time", "2 minutes")
                .groupBy("player", "speed")
                .applyInPandasWithState(session_step, S.OUTPUT_DDL, S.STATE_DDL, "update",
                                        GroupStateTimeout.EventTimeTimeout))
    (sessions.writeStream.foreachBatch(process_sessions)
     .outputMode("update")   # a session's row again each time it changes
     .trigger(processingTime="10 seconds")
     .option("checkpointLocation", str(config.DATA_DIR / "checkpoints" / "s1_sessions"))
     .start())
    spark.streams.awaitAnyTermination()


if __name__ == "__main__":
    main()
