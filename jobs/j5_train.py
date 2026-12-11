"""J5 train: z-score baseline, gradient-boosted trees, Isolation Forest and the swarm, evaluated on a
later month (time-based split). Also trains Spark MLlib GBT on the same data for comparison.

With the time split, players who also appear in a training month are removed from the test set
(their label is the same in both months, so keeping them would let the model recognise players
instead of behaviour); --keep-overlap turns that off.

The alert threshold is the best model's score at the top ALERT_RATE (default 1%) of all players in
the test months, labelled or not; it is stored in models/current.json for J6, the streaming job and
the review app.

Writes models/vNNN/ (joblib models, baselines, metrics.json), models/current.json, and the metrics
to Elasticsearch `model-metrics` when it is reachable.

    spark-submit jobs/j5_train.py --train-months 2026-04 2026-05 --test-months 2026-06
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


def next_version() -> str:
    config.MODELS_DIR.mkdir(parents=True, exist_ok=True)
    nums = [int(p.name[1:]) for p in config.MODELS_DIR.glob("v[0-9][0-9][0-9]") if p.is_dir()]
    return f"v{(max(nums) + 1 if nums else 1):03d}"


def prepare(pf: pd.DataFrame, labels: pd.DataFrame, baselines: pd.DataFrame) -> pd.DataFrame:
    df = F.add_z_scores(pf, baselines)
    df = F.add_account_age(df, labels)
    return df.merge(labels[["player", "label"]], on="player", how="left")


def mllib_gbt(spark, train: pd.DataFrame, test: pd.DataFrame, cols: list[str]) -> np.ndarray:
    from pyspark.ml import Pipeline
    from pyspark.ml.classification import GBTClassifier
    from pyspark.ml.feature import Imputer, VectorAssembler
    from pyspark.sql import functions as fn

    def to_spark(df):
        # Imputer needs every column present; all-NaN columns get 0 so the median exists
        d = df[cols + ["label"]].astype(float)
        d = d.fillna({c: 0.0 for c in cols if d[c].isna().all()})
        return spark.createDataFrame(d.astype(object).where(d.notna(), None))

    pos = float(train["label"].mean())
    tr = to_spark(train).withColumn(
        "w", fn.when(fn.col("label") == 1, (1 - pos) / max(pos, 1e-6)).otherwise(1.0))
    imputed = [f"{c}_i" for c in cols]
    pipe = Pipeline(stages=[
        Imputer(inputCols=cols, outputCols=imputed, strategy="median"),
        VectorAssembler(inputCols=imputed, outputCol="features", handleInvalid="keep"),
        GBTClassifier(labelCol="label", featuresCol="features", weightCol="w", maxIter=60, maxDepth=5, seed=7),
    ])
    model = pipe.fit(tr)
    pred = model.transform(to_spark(test)).select("probability").toPandas()
    return np.array([p[1] for p in pred["probability"]])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--train-months", nargs="+", required=True)
    ap.add_argument("--test-months", nargs="+", default=[])
    ap.add_argument("--min-eval-games", type=int, default=1)
    ap.add_argument("--split", choices=["time", "random"], default="time",
                    help="random = hold out 30%% of players (when the test month has too few labels)")
    ap.add_argument("--skip-mllib", action="store_true")
    ap.add_argument("--keep-overlap", action="store_true",
                    help="keep test players who also appear in a training month (optimistic)")
    ap.add_argument("--alert-rate", type=float, default=config.ALERT_RATE,
                    help="share of test-month players above the alert threshold")
    args = ap.parse_args()

    spark = get_spark("j5_train")
    from pyspark.sql import functions as fn

    months = args.train_months + args.test_months
    pf = (spark.read.parquet(lake_path("player_features"))
          .where(fn.col("month").isin(months) & (fn.col("n_eval_games") >= args.min_eval_games)).toPandas())
    baselines = spark.read.parquet(lake_path("baselines")).toPandas()
    labels = storage.load_labels_pandas()
    df = prepare(pf, labels, baselines)
    labelled = df[df["label"].notna()].copy()
    labelled["label"] = labelled["label"].astype(int)

    if args.split == "time" and args.test_months:
        train = labelled[labelled["month"].isin(args.train_months)]
        test = labelled[labelled["month"].isin(args.test_months)]
        if not args.keep_overlap:
            seen = set(train["player"])
            overlap = test["player"].isin(seen)
            print(f"test: dropping {int(overlap.sum())} rows ({int(test.loc[overlap, 'label'].sum())} flagged) "
                  f"of players who are also in the training months")
            test = test[~overlap]
    else:
        rng = np.random.default_rng(3)
        players = labelled["player"].unique()
        test_players = set(rng.choice(players, size=int(len(players) * 0.3), replace=False))
        test = labelled[labelled["player"].isin(test_players)]
        train = labelled[~labelled["player"].isin(test_players)]
    print(f"train {len(train)} rows ({int(train['label'].sum())} flagged), "
          f"test {len(test)} rows ({int(test['label'].sum())} flagged), unlabelled {int(df['label'].isna().sum())}")
    if train["label"].sum() < 5 or test["label"].sum() < 2:
        raise SystemExit("too few flagged players: let the label crawler run longer, or use --split random")

    cols = list(F.MODEL_FEATURES)
    y_tr, y_te = train["label"].to_numpy(), test["label"].to_numpy()
    fitted: dict[str, M.BaseModel] = {
        "zscore": M.ZScoreModel(cols).fit(train, y_tr),
        "gbt": M.GBTModel(cols).fit(train, y_tr),
        "iforest": M.IsoForestModel(cols).fit(df[df["month"].isin(args.train_months)], None),
        "swarm": M.SwarmModel(cols).fit(train, y_tr),
    }
    results = {name: M.evaluate(y_te, m.predict(test)) for name, m in fitted.items()}
    if not args.skip_mllib:
        try:
            results["mllib_gbt"] = M.evaluate(y_te, mllib_gbt(spark, train, test, cols))
        except Exception as exc:  # noqa: BLE001
            print(f"MLlib GBT skipped: {exc}")

    # alert threshold: the best supervised model's score at the top alert_rate of test-month players
    supervised = {k: v for k, v in results.items() if k in fitted and not math.isnan(v.get("pr_auc", math.nan))}
    best = max(supervised, key=lambda k: supervised[k]["pr_auc"])
    population = df[df["month"].isin(args.test_months)] if args.test_months else df
    pop_scores = fitted[best].predict(population)
    threshold = float(np.quantile(pop_scores, 1.0 - args.alert_rate))
    s_te = fitted[best].predict(test)
    above = s_te >= threshold
    alert_stats = {"alert_rate": args.alert_rate, "alert_threshold": threshold, "population": int(len(population)),
                   "test_above": int(above.sum()), "test_precision": float(y_te[above].mean()) if above.any() else None,
                   "test_recall": float(above[y_te == 1].mean()) if (y_te == 1).any() else None}
    print(f"alert threshold {threshold:.3f} (top {args.alert_rate:.1%} of {len(population)} test-month players); "
          f"on labelled test rows: {alert_stats['test_above']} above, precision {alert_stats['test_precision']}, "
          f"recall {alert_stats['test_recall']}")

    version = next_version()
    out = config.MODELS_DIR / version
    out.mkdir(parents=True)
    for name, m in fitted.items():
        joblib.dump(m, out / f"{name}.joblib")
    baselines.to_parquet(out / "baselines.parquet", index=False)
    meta = {"version": version, "best_model": best, "alert": alert_stats, "keep_overlap": args.keep_overlap,
            "trained_at": datetime.now(timezone.utc).isoformat(),
            "train_months": args.train_months, "test_months": args.test_months, "split": args.split,
            "n_train": int(len(train)), "n_test": int(len(test)), "features": cols,
            "metrics": {k: {kk: vv for kk, vv in v.items() if kk != "pr_curve"} for k, v in results.items()}}
    (out / "metrics.json").write_text(json.dumps(meta, indent=2, default=float))
    (config.MODELS_DIR / "current.json").write_text(json.dumps(
        {"version": version, "model": best, "alert_threshold": threshold, "alert_rate": args.alert_rate}, indent=2))

    print(f"\n{version}: best = {best}")
    print(pd.DataFrame(meta["metrics"]).T[["pr_auc", "precision_at_100", "recall_at_1pct_fpr", "positives", "n"]]
          .to_string())
    publish_metrics(version, best, results, fitted)
    spark.stop()


def publish_metrics(version: str, best: str, results: dict, fitted: dict) -> None:
    try:
        es = storage.es_client()
        storage.ensure_es_indices(es)
    except Exception as exc:  # noqa: BLE001
        print(f"Elasticsearch not reachable, metrics only on disk: {exc}")
        return
    ts = datetime.now(timezone.utc).isoformat()
    docs = []
    for name, r in results.items():
        base = {"run_id": version, "model": name, "ts": ts, "is_current": name == best}
        docs.append({**base, "kind": "summary", **{k: r.get(k) for k in ("pr_auc", "precision_at_100",
                                                                           "recall_at_1pct_fpr")}})
        docs += [{**base, "kind": "pr_point", **pt} for pt in r.get("pr_curve", [])]
    for name, m in fitted.items():
        imp = sorted(m.feature_importance().items(), key=lambda kv: -kv[1])[:15]
        docs += [{"run_id": version, "model": name, "ts": ts, "kind": "importance", "feature": f,
                  "importance": v, "is_current": name == best} for f, v in imp]
    docs = [{k: (None if isinstance(v, float) and math.isnan(v) else v) for k, v in d.items()} | {"is_latest_run": True}
            for d in docs]
    # older runs stay for history but drop out of the "latest" panels
    es.update_by_query(index=config.IX_MODEL_METRICS, query={"term": {"is_latest_run": True}},
                       script={"source": "ctx._source.is_latest_run = false"}, conflicts="proceed", refresh=True)
    print(f"model-metrics: {storage.es_bulk(config.IX_MODEL_METRICS, docs, es=es)} docs")


if __name__ == "__main__":
    main()
