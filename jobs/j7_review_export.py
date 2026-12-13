"""J7 review export: the batch side of the review web app (ui/).

For the top-risk players of a month (scored exactly as J6 does) it writes to MongoDB:
  * review_queue     : one entry per player x time control: risk, reasons, how the model got to the risk
                       (models.explain), Lichess label, their games
  * review_games     : each listed game, replayed (FEN per move), tagged, with features vs peers
  * review_baselines : game-level peer mean/std per time control x rating band (the live game page uses it too)
  * review_think_curves : how long players not flagged by Lichess think as positions get sharper, per
                       time control x rating band (quartiles of think time per difficulty bucket)
Reviewer decisions live in `reviews` and are never touched here, so a rerun keeps them.

    spark-submit jobs/j7_review_export.py --month 2026-06 --top 300 --games 8
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from common import config, storage
from common import features as F
from common import models as M
from common import review as R
from common.spark import get_spark, lake_path
from jobs.j6_score_publish import _clean, score_month


def think_curves(spark, month: str, labels: pd.DataFrame, min_moves: int = 30) -> pd.DataFrame:
    """Quartiles of think time per time control x rating band x difficulty bucket (R.DIFFICULTY_EDGES).

    Difficulty is the swing of common.features: how much the opponent's last move changed the mover's
    win chance (win chance before this move minus after the mover's own previous move). Moves of
    players flagged by Lichess are left out; cells with fewer than min_moves moves are dropped.
    """
    from pyspark.sql import Window
    from pyspark.sql import functions as fn

    games = (spark.read.parquet(lake_path("games")).where(fn.col("month") == month)
             .select("game_id", "white", "black", "white_elo", "black_elo"))
    m = (spark.read.parquet(lake_path("moves")).where(fn.col("month") == month)
         .select("game_id", "side", "ply", "speed", "win_pct", "win_drop", "think_s").join(games, "game_id"))
    white = fn.col("side") == "w"
    m = (m.withColumn("player", fn.when(white, fn.col("white")).otherwise(fn.col("black")))
          .withColumn("elo", fn.when(white, fn.col("white_elo")).otherwise(fn.col("black_elo"))))
    prev = fn.lag("win_pct").over(Window.partitionBy("game_id", "side").orderBy("ply"))
    m = m.withColumn("swing", fn.abs(fn.col("win_pct") + fn.col("win_drop") - prev))
    m = m.where(fn.col("swing").isNotNull() & fn.col("think_s").isNotNull() & fn.col("elo").isNotNull())
    flagged = labels.loc[labels["label"] == 1, ["player"]].drop_duplicates()
    if len(flagged):
        m = m.join(fn.broadcast(spark.createDataFrame(flagged)), "player", "left_anti")
    bucket = fn.lit(len(R.DIFFICULTY_EDGES))
    for i, edge in reversed(list(enumerate(R.DIFFICULTY_EDGES))):
        bucket = fn.when(fn.col("swing") < edge, fn.lit(i)).otherwise(bucket)
    band = fn.greatest(fn.lit(600), fn.least(fn.lit(2800), (fn.floor(fn.col("elo") / 200) * 200).cast("int")))
    out = (m.withColumn("bucket", bucket).withColumn("band", band)
           .groupBy("speed", "band", "bucket")
           .agg(fn.percentile_approx("think_s", [0.25, 0.5, 0.75], 1000).alias("q"), fn.count("*").alias("n"))
           .where(fn.col("n") >= min_moves)
           .toPandas())
    out[["q25", "q50", "q75"]] = pd.DataFrame(out.pop("q").tolist(), index=out.index).astype(float)
    out["month"] = month
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", required=True)
    ap.add_argument("--top", type=int, default=300, help="players in the review queue")
    ap.add_argument("--games", type=int, default=8, help="games per player, most accurate first")
    args = ap.parse_args()

    spark = get_spark("j7_review_export")
    from pyspark.sql import functions as fn

    labels = storage.load_labels_pandas()
    version, model, df = score_month(spark, args.month, labels)
    queue = (df[df["risk_score"].notna()].sort_values("risk_score", ascending=False)
             .head(args.top).reset_index(drop=True))
    queue["rank"] = np.arange(1, len(queue) + 1)
    queue["explain"] = M.explain(model, queue)
    print(f"{version}: {len(queue)} players in the queue (risk {queue['risk_score'].min():.3f} and up)")

    gf_all = spark.read.parquet(lake_path("game_features")).where(fn.col("month") == args.month)
    # peer baselines over every game side of the month
    feats = list(R.EXPLAIN) + R.INFO
    baselines = R.game_baselines(gf_all.select("speed", "elo", *feats).toPandas())

    keys = spark.createDataFrame(queue[["player", "speed"]])
    mine = gf_all.join(fn.broadcast(keys), ["player", "speed"]).toPandas()
    mine = mine.sort_values(["player", "speed", "acc_mean"], ascending=[True, True, False], na_position="last")
    chosen = mine.groupby(["player", "speed"]).head(args.games)
    ids = spark.createDataFrame(pd.DataFrame({"game_id": chosen["game_id"].unique()}))

    games = (spark.read.parquet(lake_path("games")).where(fn.col("month") == args.month)
             .join(fn.broadcast(ids), "game_id").toPandas())
    moves = spark.read.parquet(lake_path("moves")).where(fn.col("month") == args.month)
    try:
        ours = spark.read.parquet(lake_path("moves_ours")).where(fn.col("month") == args.month)
        moves = moves.join(ours.select("game_id").distinct(), "game_id", "left_anti").unionByName(ours)
    except Exception:  # noqa: BLE001 - J2 not run
        pass
    moves = moves.join(fn.broadcast(ids), "game_id").toPandas()
    both_sides = gf_all.join(fn.broadcast(ids), "game_id").toPandas()   # opponent's features too
    curves = think_curves(spark, args.month, labels)
    spark.stop()

    now = datetime.now(timezone.utc).isoformat()
    feats_by = {(r["game_id"], r["side"]): r for r in both_sides.to_dict("records")}
    moves_by = {gid: g.drop(columns=["month", "speed", "game_id"]).to_dict("records")
                for gid, g in moves.groupby("game_id")}
    flagged_sides = chosen.groupby("game_id")["side"].apply(list).to_dict()

    game_docs = []
    for g in games.to_dict("records"):
        gid = g["game_id"]
        meta = _clean({k: g.get(k) for k in ("white", "black", "white_elo", "black_elo", "result", "termination",
                                               "eco", "speed", "base_s", "inc_s", "eval_source", "month")})
        meta["utc_ts"] = g["utc_ts"].isoformat() if pd.notna(g.get("utc_ts")) else None
        meta["url"] = f"https://lichess.org/{gid}"
        features = {s: feats_by.get((gid, s), {}) for s in ("w", "b")}
        peers = {s: R.peers_for(baselines, g["speed"], g["white_elo" if s == "w" else "black_elo"])
                 for s in ("w", "b")}
        view = R.game_view(meta, moves_by.get(gid, []), features, peers)
        game_docs.append({"_id": gid, "source": "batch", "flagged_sides": flagged_sides.get(gid, []),
                          "exported_at": now, **view})

    queue_docs = []
    for r in queue.to_dict("records"):
        mine_games = chosen[(chosen["player"] == r["player"]) & (chosen["speed"] == r["speed"])]
        gl = []
        for x in mine_games.to_dict("records"):
            gl.append(_clean({"game_id": x["game_id"], "side": x["side"], "acc_mean": x["acc_mean"],
                              "pct_best": x["pct_best"], "acpl": x["acpl"], "n_eval_moves": x["n_eval_moves"],
                              "elo": x["elo"], "opp_elo": x["opp_elo"], "score": x["score"],
                              "utc_ts": x["utc_ts"].isoformat() if pd.notna(x["utc_ts"]) else None}))
        label = None if pd.isna(r.get("label")) else int(r["label"])
        doc = {"_id": f"{r['player']}|{r['speed']}|{args.month}", "player": r["player"], "speed": r["speed"],
               "month": args.month, "rank": int(r["rank"]), "band": r.get("band"),
               "risk_score": r["risk_score"], "zscore": r["zscore"], "reasons": M.top_reasons(r),
               "label": label, "disabled": bool(r.get("disabled")) if pd.notna(r.get("disabled")) else None,
               "n_games": r["n_games"], "n_eval_games": r["n_eval_games"], "acc_mean": r["acc_mean"],
               "pct_best": r.get("pct_best"), "think_cv": r.get("think_cv"),
               "z": {k: r.get(f"z_{k}") for k in F.SUSPICION_DIRECTION}, "explain": r["explain"],
               "games": gl, "model_version": version, "exported_at": now}
        doc = _clean(doc)
        doc["z"] = _clean(doc["z"])
        queue_docs.append(doc)

    db = storage.mongo_db()
    db.review_queue.delete_many({"month": args.month})
    if queue_docs:
        db.review_queue.insert_many(queue_docs)
    from pymongo import ReplaceOne

    for i in range(0, len(game_docs), 200):
        db.review_games.bulk_write([ReplaceOne({"_id": d["_id"]}, d, upsert=True) for d in game_docs[i:i + 200]],
                                   ordered=False)
    db.review_baselines.delete_many({})
    db.review_baselines.insert_many([_clean({**b, "band": int(b["band"])}) for b in baselines.to_dict("records")])
    db.review_think_curves.delete_many({})
    if len(curves):
        db.review_think_curves.insert_many([_clean({**c, "band": int(c["band"]), "bucket": int(c["bucket"]),
                                                    "n": int(c["n"])}) for c in curves.to_dict("records")])
    db.review_queue.create_index([("month", 1), ("rank", 1)])
    db.reviews.create_index("decided_at")
    print(f"review_queue: {len(queue_docs)}; review_games: {len(game_docs)}; "
          f"review_baselines: {len(baselines)} rows; review_think_curves: {len(curves)} cells; "
          f"alert threshold {config.alert_threshold()}")


if __name__ == "__main__":
    main()
