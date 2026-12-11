"""J1 parse_pgn: chunks -> lake/games and lake/moves (Parquet, zstd, partitioned by month and speed).

zstd chunks are not splittable by Hadoop, so the job distributes the chunk *paths* and each task
decompresses and parses whole chunks with the shared regex parser (common.pgn).

    spark-submit jobs/j1_parse_pgn.py --months 2026-04 2026-05 2026-06
"""
from __future__ import annotations

import argparse

from common import config
from common.schemas import games_schema, moves_schema
from common.spark import get_spark, lake_path


def parse_chunk(path: str):
    from common import pgn as P

    with open(path, "rb") as fh:
        for game_text in P.iter_games(P.read_zst_lines(fh)):
            parsed = P.parse_game(game_text)
            if parsed is None:
                continue
            game, moves = parsed
            yield ("g", game)
            for m in moves:
                yield ("m", m)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--months", nargs="+", required=True)
    args = ap.parse_args()

    spark = get_spark("j1_parse_pgn")
    from pyspark.sql import functions as fn

    g_fields = games_schema().fieldNames()
    m_fields = moves_schema().fieldNames()

    for month in args.months:
        chunks = sorted(str(p) for p in (config.CHUNK_DIR / f"month={month}").glob("part-*.pgn.zst"))
        if not chunks:
            print(f"no chunks for {month}; run the stream filter first")
            continue
        rdd = spark.sparkContext.parallelize(chunks, len(chunks)).flatMap(parse_chunk).cache()
        games = spark.createDataFrame(
            rdd.filter(lambda r: r[0] == "g").map(lambda r: tuple(r[1].get(f) for f in g_fields)), games_schema())
        moves = spark.createDataFrame(
            rdd.filter(lambda r: r[0] == "m").map(lambda r: tuple(r[1].get(f) for f in m_fields)), moves_schema())
        games = games.dropDuplicates(["game_id"]).withColumn("month", fn.lit(month))
        # moves carry month and speed so they partition like games
        moves = moves.join(games.select("game_id", "speed", "month"), "game_id")

        # overwrite only this month's partitions
        spark.conf.set("spark.sql.sources.partitionOverwriteMode", "dynamic")
        games.write.mode("overwrite").partitionBy("month", "speed").parquet(lake_path("games"))
        moves.write.mode("overwrite").partitionBy("month", "speed").parquet(lake_path("moves"))
        n_games = spark.read.parquet(lake_path("games")).where(fn.col("month") == month).count()
        print(f"{month}: {len(chunks)} chunks -> {n_games} games")
        rdd.unpersist()
    spark.stop()


if __name__ == "__main__":
    main()
