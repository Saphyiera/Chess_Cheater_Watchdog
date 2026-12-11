"""S1 live scoring: Spark Structured Streaming over moves.evaluated, 5-second micro-batches.

For every game touched in a micro-batch:
  1. append its new moves to MongoDB `live_games` (the per-game state, kept 6 h)
  2. compute live game features for each side with common.features.game_features
  3. blend them with the player's history from `player_profiles` (live_player_vector)
  4. add z-scores against the model's baselines and score with the current batch model
  5. write game-scores-live; above the model's alert threshold (and after enough moves) write an alert
     to Elasticsearch and to the Kafka `alerts` topic
Raw events are archived to lake/archive/stream/date=YYYY-MM-DD as Parquet.

Elasticsearch writes use foreachBatch + a normal batch write, because the es-hadoop streaming
sink is broken on Spark 3.5.1+.

    spark-submit streaming/s1_live_scoring.py
"""
from __future__ import annotations

import json
import logging
import math
import time
from datetime import datetime, timezone

import joblib
import numpy as np
import pandas as pd

from common import config, kafka_util, storage
from common import features as F
from common import models as M
from common.schemas import move_event_schema
from common.spark import get_spark

log = logging.getLogger("s1_live_scoring")
MIN_MOVES_FOR_ALERT = 12   # per side, after book moves: early scores are too noisy to alert on


class LiveModel:
    """The current batch model; reloaded when J5 publishes a new version."""

    def __init__(self):
        self.version = None
        self.model = None
        self.baselines = None
        self.threshold = config.DEFAULT_ALERT_THRESHOLD

    def refresh(self):
        cur_path = config.MODELS_DIR / "current.json"
        if not cur_path.exists():
            return False
        cur = json.loads(cur_path.read_text())
        tag = f"{cur['version']}/{cur['model']}"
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


def db():
    global _db
    if _db is None:
        _db = storage.mongo_db()
        storage.ensure_mongo_indexes(_db)
    return _db


def prod():
    global _prod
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
                                                   "ts", "url")} | {"doc_id": doc["doc_id"], "side": side})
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
    batch_df.write.mode("append").parquet(str(config.DATA_DIR / "lake" / "archive" / "stream" / f"date={day}"))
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


def main():
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    spark = get_spark("s1_live_scoring")
    from pyspark.sql import functions as fn

    storage.ensure_es_indices()
    raw = (spark.readStream.format("kafka")
           .option("kafka.bootstrap.servers", config.KAFKA_BOOTSTRAP)
           .option("subscribe", config.T_MOVES_EVALUATED)
           .option("startingOffsets", "latest")
           .option("failOnDataLoss", "false")
           .load())
    events = raw.select(fn.from_json(fn.col("value").cast("string"), move_event_schema()).alias("e")).select("e.*")
    query = (events.writeStream.foreachBatch(process)
             .trigger(processingTime="5 seconds")
             .option("checkpointLocation", str(config.DATA_DIR / "checkpoints" / "s1"))
             .start())
    query.awaitTermination()


if __name__ == "__main__":
    main()
