"""J3 features: moves -> game features -> player features (shared definitions in common.features).

Our gap-fill evaluations (lake/moves_ours) replace the eval-less rows of the same games.
The feature functions are vectorized, so each pandas call gets a bucket of many games (or players)
by hashing the key, instead of one group per game: ~650k tiny Python calls become a few hundred.

    spark-submit jobs/j3_features.py --months 2026-04 2026-05 2026-06
"""
from __future__ import annotations

import argparse

from common import features as F
from common.schemas import game_features_schema, player_features_schema
from common.spark import get_spark, lake_path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--months", nargs="+", required=True)
    ap.add_argument("--buckets", type=int, default=96, help="pandas batches per month")
    args = ap.parse_args()

    spark = get_spark("j3_features")
    from pyspark.sql import functions as fn

    games = spark.read.parquet(lake_path("games")).where(fn.col("month").isin(args.months))
    moves = spark.read.parquet(lake_path("moves")).where(fn.col("month").isin(args.months))
    try:
        ours = spark.read.parquet(lake_path("moves_ours")).where(fn.col("month").isin(args.months))
        moves = moves.join(ours.select("game_id").distinct(), "game_id", "left_anti").unionByName(ours)
    except Exception:  # noqa: BLE001 - J2 not run yet
        pass

    side_cols = ["game_id", "side", "player", "elo", "opp_elo", "result", "base_s", "inc_s", "utc_ts", "month"]
    white = games.select("game_id", fn.lit("w").alias("side"), fn.col("white").alias("player"),
                         fn.col("white_elo").alias("elo"), fn.col("black_elo").alias("opp_elo"),
                         "result", "base_s", "inc_s", "utc_ts", "month")
    black = games.select("game_id", fn.lit("b").alias("side"), fn.col("black").alias("player"),
                         fn.col("black_elo").alias("elo"), fn.col("white_elo").alias("opp_elo"),
                         "result", "base_s", "inc_s", "utc_ts", "month")
    sides = white.unionByName(black).select(*side_cols)

    m = moves.select("game_id", "side", "ply", "speed", "accuracy", "cp_loss", "win_pct", "win_drop",
                     "think_s", "clock_s", "phase")
    joined = m.join(sides, ["game_id", "side"])

    # a game's two sides land in the same bucket; the function groups by (game_id, side) inside
    joined = joined.withColumn("bucket", fn.pmod(fn.hash("game_id"), fn.lit(args.buckets)))
    game_feats = joined.groupBy("month", "bucket").applyInPandas(F.game_features_pdf, game_features_schema())
    spark.conf.set("spark.sql.sources.partitionOverwriteMode", "dynamic")
    game_feats.write.mode("overwrite").partitionBy("month", "speed").parquet(lake_path("game_features"))

    gf = spark.read.parquet(lake_path("game_features")).where(fn.col("month").isin(args.months))
    gf = gf.withColumn("bucket", fn.pmod(fn.hash("player"), fn.lit(args.buckets)))
    players = gf.groupBy("month", "bucket").applyInPandas(F.player_features_pdf, player_features_schema())
    players.write.mode("overwrite").partitionBy("month", "speed").parquet(lake_path("player_features"))

    pf = spark.read.parquet(lake_path("player_features")).where(fn.col("month").isin(args.months))
    pf.groupBy("month", "speed").agg(fn.count("*").alias("players"), fn.sum("n_games").alias("games"),
                                     fn.avg("acc_mean").alias("acc_mean")).orderBy("month", "speed").show()
    spark.stop()


if __name__ == "__main__":
    main()
