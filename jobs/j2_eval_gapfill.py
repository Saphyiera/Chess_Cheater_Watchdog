"""J2 eval_gapfill: our own Stockfish evaluations where Lichess has none.

Targets:
  * the calibration sample (unanalysed games kept by the stream filter), which matters because
    Lichess-analysed games are a biased sample (someone asked for the analysis);
  * games from thin cells (coverage.gap_to_target > 0), up to --max-games;
  * --calib-analysed N already-analysed games, re-evaluated so our evals can be compared with Lichess's.

Each Spark task owns one Stockfish process (Threads=1, fixed node budget).
Output: lake/moves_ours (same schema as lake/moves) and lake/eval_calibration.

    spark-submit jobs/j2_eval_gapfill.py --months 2026-04 --max-games 2000 --calib-analysed 200
"""
from __future__ import annotations

import argparse

import pandas as pd

from common.schemas import moves_schema
from common.spark import get_spark, lake_path


def eval_game_pdf(pdf: pd.DataFrame) -> pd.DataFrame:
    """One game's moves (san, clock_s) -> the same rows with our evals and derived values."""
    import chess

    from common import engine
    from common import pgn as P

    pdf = pdf.sort_values("ply")
    board = chess.Board()
    plies = []
    for row in pdf.itertuples():
        try:
            board.push_san(row.san)
        except ValueError:
            break  # illegal/garbled SAN: keep what we have
        cp, mate = engine.evaluate(board)
        plies.append({"san": row.san, "eval_cp": cp, "mate": mate,
                      "clock_s": None if pd.isna(row.clock_s) else float(row.clock_s)})
    first = pdf.iloc[0]
    base = None if pd.isna(first.base_s) else int(first.base_s)
    inc = None if pd.isna(first.inc_s) else int(first.inc_s)
    rows = P.annotate_plies(plies, base, inc)
    out = pd.DataFrame([{"game_id": first.game_id, **r} for r in rows])
    if out.empty:
        return pd.DataFrame(columns=moves_schema().fieldNames() + ["month", "speed"])
    out["month"], out["speed"] = first.month, first.speed
    return out[moves_schema().fieldNames() + ["month", "speed"]]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--months", nargs="+", required=True)
    ap.add_argument("--max-games", type=int, default=2000, help="unanalysed games to evaluate")
    ap.add_argument("--calib-analysed", type=int, default=200, help="analysed games to re-evaluate")
    args = ap.parse_args()

    spark = get_spark("j2_eval_gapfill")
    from pyspark.sql import functions as fn
    from pyspark.sql import types as T

    games = spark.read.parquet(lake_path("games")).where(fn.col("month").isin(args.months))
    moves = spark.read.parquet(lake_path("moves")).where(fn.col("month").isin(args.months))
    try:
        cov = spark.read.parquet(lake_path("coverage")).where(fn.col("month").isin(args.months))
        thin = cov.where("gap_to_target > 0").select("month", "speed", "band")
    except Exception:  # noqa: BLE001 - no coverage table yet
        thin = None

    g = games.withColumn("band", (fn.floor((fn.col("white_elo") + fn.col("black_elo")) / 400) * 200).cast("int"))
    unanalysed = g.where(~fn.col("has_eval"))
    if thin is not None:
        # thin cells first, then the rest of the calibration sample
        unanalysed = unanalysed.join(thin.withColumn("thin", fn.lit(1)), ["month", "speed", "band"], "left")
        unanalysed = unanalysed.orderBy(fn.col("thin").desc_nulls_last(), fn.rand(7))
    targets = unanalysed.select("game_id").limit(args.max_games).withColumn("purpose", fn.lit("gapfill"))
    calib = g.where("has_eval").orderBy(fn.rand(11)).select("game_id").limit(args.calib_analysed) \
        .withColumn("purpose", fn.lit("calibration"))
    targets = targets.unionByName(calib).cache()
    print(f"evaluating {targets.count()} games")

    todo = (moves.join(targets, "game_id")
            .join(games.select("game_id", "base_s", "inc_s"), "game_id")
            .select("game_id", "ply", "san", "clock_s", "base_s", "inc_s", "month", "speed"))
    out_schema = T.StructType(moves_schema().fields + [T.StructField("month", T.StringType()),
                                                       T.StructField("speed", T.StringType())])
    n_tasks = max(2, spark.sparkContext.defaultParallelism)
    ours = todo.repartition(n_tasks, "game_id").groupBy("game_id").applyInPandas(eval_game_pdf, out_schema).cache()

    spark.conf.set("spark.sql.sources.partitionOverwriteMode", "dynamic")
    (ours.join(targets.where("purpose = 'gapfill'").select("game_id"), "game_id")
         .write.mode("overwrite").partitionBy("month", "speed").parquet(lake_path("moves_ours")))

    # calibration: our accuracy vs Lichess's on the same moves
    lich = moves.join(targets.where("purpose = 'calibration'").select("game_id"), "game_id") \
        .select("game_id", "ply", fn.col("accuracy").alias("acc_lichess"), fn.col("cp_loss").alias("cpl_lichess"))
    cmp_ = ours.select("game_id", "ply", "speed", fn.col("accuracy").alias("acc_ours"),
                       fn.col("cp_loss").alias("cpl_ours")).join(lich, ["game_id", "ply"])
    summary = cmp_.groupBy("speed").agg(
        fn.count("*").alias("moves"),
        fn.avg(fn.abs(fn.col("acc_ours") - fn.col("acc_lichess"))).alias("acc_mae"),
        fn.avg(fn.col("acc_ours") - fn.col("acc_lichess")).alias("acc_bias"),
        fn.corr("acc_ours", "acc_lichess").alias("acc_corr"),
        fn.avg(fn.abs(fn.col("cpl_ours") - fn.col("cpl_lichess"))).alias("cpl_mae"))
    summary.write.mode("overwrite").parquet(lake_path("eval_calibration"))
    summary.show(truncate=False)
    spark.stop()


if __name__ == "__main__":
    main()
