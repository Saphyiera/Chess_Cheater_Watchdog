"""J6 score_publish: score every player with the current model and publish the batch view.

  * Elasticsearch player-scores  : risk score, z-scores, reasons per player x time control
  * Elasticsearch stats-daily    : flag rates by cell, hour, weekday; accuracy by move number
  * MongoDB watchlist            : top-risk players who can still play (live producers follow them)
  * MongoDB player_profiles      : history features the streaming job blends with live games

    spark-submit jobs/j6_score_publish.py --month 2026-06
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone

import joblib
import numpy as np
import pandas as pd

from common import config, storage
from common import features as F
from common import models as M
from common.spark import get_spark, lake_path


def load_current():
    cur = json.loads((config.MODELS_DIR / "current.json").read_text())
    vdir = config.MODELS_DIR / cur["version"]
    return (cur["version"], joblib.load(vdir / f"{cur['model']}.joblib"),
            pd.read_parquet(vdir / "baselines.parquet"))


def _clean(d: dict) -> dict:
    out = {}
    for k, v in d.items():
        if isinstance(v, (np.floating, float)):
            v = None if math.isnan(v) else float(v)
        elif isinstance(v, np.integer):
            v = int(v)
        elif isinstance(v, np.bool_):
            v = bool(v)
        out[k] = v
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", required=True, help="month to score and publish")
    ap.add_argument("--min-eval-games", type=int, default=1)
    args = ap.parse_args()

    spark = get_spark("j6_score_publish")
    labels = storage.load_labels_pandas()
    version, _, df = score_month(spark, args.month, labels, args.min_eval_games)
    scorable = df["risk_score"].notna()
    print(f"{version}: scored {int(scorable.sum())} of {len(df)} player rows, "
          f"{int(df['flagged'].sum())} above {config.alert_threshold()}")

    now = datetime.now(timezone.utc).isoformat()
    es = None
    try:
        es = storage.es_client()
        storage.ensure_es_indices(es)
    except Exception as exc:  # noqa: BLE001
        print(f"Elasticsearch not reachable ({exc}); skipping ES writes")

    if es is not None:
        docs = []
        for r in df[scorable].to_dict("records"):
            d = {"player_hash": r["player_hash"], "speed": r["speed"], "band": r["band"], "month": args.month,
                 "risk_score": r["risk_score"], "zscore": r["zscore"], "flagged": r["flagged"],
                 "label": None if pd.isna(r["label"]) else int(r["label"]),
                 "reasons": M.top_reasons(r), "model_version": version, "scored_at": now,
                 "acc_mean": r["acc_mean"], "think_cv": r["think_cv"], "n_games": r["n_games"],
                 **{k: r[k] for k in F.SUSPICION_DIRECTION}, **{f"z_{k}": r[f"z_{k}"] for k in F.SUSPICION_DIRECTION}}
            d["_id"] = f"{r['player_hash']}_{r['speed']}_{args.month}"
            docs.append(_clean(d))
        print(f"player-scores: {storage.es_bulk(config.IX_PLAYER_SCORES, docs, id_field='_id', es=es)} docs")
        for d in docs:
            d.pop("_id", None)

        stats = [_clean(s) for s in build_stats(spark, df, labels, args.month)]
        keys = ("kind", "month", "speed", "band", "hour", "weekday", "ply_bucket", "group")
        for s in stats:  # deterministic ids: a rerun overwrites instead of duplicating
            s["_id"] = "_".join(str(s.get(k)) for k in keys if s.get(k) is not None)
        print(f"stats-daily: {storage.es_bulk(config.IX_STATS_DAILY, stats, id_field='_id', es=es)} docs")

    publish_mongo(df[scorable], now)
    spark.stop()


def score_month(spark, month: str, labels: pd.DataFrame,
                min_eval_games: int = 1) -> tuple[str, M.BaseModel, pd.DataFrame]:
    """Score every player x time control of one month with the current model (also used by J7).

    Returns the model version, the model and the scored rows. Rows with fewer than min_eval_games
    evaluated games keep risk_score = NaN.
    """
    from pyspark.sql import functions as fn

    version, model, baselines = load_current()
    pf = spark.read.parquet(lake_path("player_features")).where(fn.col("month") == month).toPandas()
    df = F.add_account_age(F.add_z_scores(pf, baselines), labels)
    df = df.merge(labels[["player", "label", "disabled"]], on="player", how="left")
    scorable = df["n_eval_games"] >= min_eval_games
    df["risk_score"] = np.nan
    df.loc[scorable, "risk_score"] = model.predict(df[scorable])
    df["zscore"] = F.z_suspicion(df)
    df["flagged"] = df["risk_score"] >= config.alert_threshold()
    df["player_hash"] = df["player"].map(storage.player_hash)
    return version, model, df


def build_stats(spark, df: pd.DataFrame, labels: pd.DataFrame, month: str) -> list[dict]:
    from pyspark.sql import functions as fn

    date = f"{month}-01"
    stats = []
    lab = df[df["label"].notna()]
    for (speed, band), g in df.groupby(["speed", "band"]):
        gl = lab[(lab["speed"] == speed) & (lab["band"] == band)]
        stats.append({"kind": "cell", "speed": speed, "band": int(band), "month": month, "date": date,
                      "players": len(g), "checked": len(gl), "flagged": int(gl["label"].sum()),
                      "flag_rate": float(gl["label"].mean()) if len(gl) else None,
                      "model_flag_rate": float(g["flagged"].mean())})

    flagged = spark.createDataFrame(labels[labels["label"].notna()][["player", "label"]]
                                    .astype({"label": int}))
    gf = (spark.read.parquet(lake_path("game_features")).where(fn.col("month") == month)
          .join(flagged, "player"))
    gf = gf.withColumn("hour", fn.hour("utc_ts")).withColumn("weekday", fn.dayofweek("utc_ts"))
    for kind in ("hour", "weekday"):
        rows = gf.groupBy(kind).agg(fn.count("*").alias("games"), fn.sum("label").alias("flagged_games")).collect()
        for r in rows:
            stats.append({"kind": kind, kind: int(r[kind]), "month": month, "date": date, "games": int(r["games"]),
                          "flagged": int(r["flagged_games"]), "flag_rate": r["flagged_games"] / r["games"]})

    # Switch-on panel: average accuracy by move number, flagged vs clean
    games = spark.read.parquet(lake_path("games")).where(fn.col("month") == month)
    sides = games.select("game_id", fn.lit("w").alias("side"), fn.col("white").alias("player")).unionByName(
        games.select("game_id", fn.lit("b").alias("side"), fn.col("black").alias("player")))
    moves = spark.read.parquet(lake_path("moves")).where((fn.col("month") == month) & fn.col("accuracy").isNotNull())
    ply = (moves.join(sides, ["game_id", "side"]).join(flagged, "player")
           .withColumn("ply_bucket", (fn.floor((fn.col("ply") - 1) / 10) * 10 + 1).cast("int"))
           .where(fn.col("ply_bucket") <= 121)
           .groupBy("ply_bucket", "label").agg(fn.avg("accuracy").alias("acc_mean"), fn.count("*").alias("moves"))
           .collect())
    for r in ply:
        stats.append({"kind": "ply", "ply_bucket": int(r["ply_bucket"]), "group": "flagged" if r["label"] else "clean",
                      "acc_mean": float(r["acc_mean"]), "games": int(r["moves"]), "month": month, "date": date})
    return stats


def publish_mongo(df: pd.DataFrame, now: str) -> None:
    db = storage.try_mongo_db()
    if db is None:
        print("MongoDB not reachable; skipping watchlist and profiles")
        return
    from pymongo import ReplaceOne

    storage.ensure_mongo_indexes(db)
    can_play = df[(df["label"] != 1) & (df["disabled"] != True)]  # noqa: E712 - NaN-safe comparison
    top = can_play.sort_values("risk_score", ascending=False).drop_duplicates("player").head(config.WATCHLIST_SIZE)
    db[config.C_WATCHLIST].delete_many({})
    if len(top):
        db[config.C_WATCHLIST].insert_many([_clean({"_id": r["player"], "score": r["risk_score"], "speed": r["speed"],
                                          "reasons": M.top_reasons(r), "updated_at": now})
                                  for r in top.to_dict("records")])
    keep = ["player", "speed", "band", *F.PLAYER_FEATURE_COLS, "account_age_days"]
    ops = [ReplaceOne({"player": r["player"], "speed": r["speed"]}, _clean({**r, "updated_at": now}), upsert=True)
           for r in df[keep].to_dict("records")]
    for i in range(0, len(ops), 5000):
        db.player_profiles.bulk_write(ops[i:i + 5000], ordered=False)
    print(f"watchlist: {len(top)} players; player_profiles: {len(ops)} upserts")


if __name__ == "__main__":
    main()
