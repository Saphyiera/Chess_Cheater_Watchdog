"""J4 baselines: mean and spread of each feature per time control x 200-point band, from clean players.

Cells with fewer than --min-players clean players borrow from neighbouring bands (+-200, then
+-400), and finally from the whole time control, so every cell gets a baseline.

    spark-submit jobs/j4_baselines.py --months 2026-04 2026-05
"""
from __future__ import annotations

import argparse

import pandas as pd

from common import features as F
from common import storage
from common.spark import get_spark, lake_path


def compute_baselines(players: pd.DataFrame, min_players: int) -> pd.DataFrame:
    rows = []
    feats = list(F.SUSPICION_DIRECTION)
    for speed, sp in players.groupby("speed"):
        bands = sorted(sp["band"].dropna().unique())
        for band in bands:
            pool, source = sp[sp["band"] == band], "cell"
            for width in (200, 400):
                if len(pool) >= min_players:
                    break
                pool, source = sp[(sp["band"] - band).abs() <= width], f"band+-{width}"
            if len(pool) < min_players:
                pool, source = sp, "speed"
            for feat in feats:
                x = pool[feat].astype(float).dropna()
                if len(x) < 2:
                    continue
                # robust spread: trims the extremes a few cheaters among "clean" players would add
                lo, hi = x.quantile([0.01, 0.99])
                xt = x[(x >= lo) & (x <= hi)]
                rows.append({"speed": speed, "band": int(band), "feature": feat, "mean": float(xt.mean()),
                             "std": float(xt.std()), "n_players": int(len(x)), "source": source})
    return pd.DataFrame(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--months", nargs="+", required=True, help="training months")
    ap.add_argument("--min-players", type=int, default=50)
    ap.add_argument("--min-eval-games", type=int, default=1)
    args = ap.parse_args()

    spark = get_spark("j4_baselines")
    from pyspark.sql import functions as fn

    pf = (spark.read.parquet(lake_path("player_features"))
          .where(fn.col("month").isin(args.months) & (fn.col("n_eval_games") >= args.min_eval_games))
          .toPandas())
    labels = storage.load_labels_pandas()
    # clean = checked and not flagged; unchecked players are mostly clean too, so use them if few are checked
    clean = pf.merge(labels[labels["label"] == 0][["player"]], on="player")
    if len(clean) < 5 * args.min_players:
        flagged = set(labels.loc[labels["label"] == 1, "player"])
        clean = pf[~pf["player"].isin(flagged)]
        print(f"only a few checked clean players; using all {len(clean)} non-flagged players")
    base = compute_baselines(clean, args.min_players)
    spark.createDataFrame(base).write.mode("overwrite").partitionBy("speed").parquet(lake_path("baselines"))
    print(base.groupby(["speed", "source"]).size().to_string())
    spark.stop()


if __name__ == "__main__":
    main()
