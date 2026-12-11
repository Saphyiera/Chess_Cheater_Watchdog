"""Pipeline status at a glance: chunks, lake tables, labels, models.

    python -m tools.status
"""
from __future__ import annotations

import json

from common import config, storage


def main():
    print("== stream filter")
    for stats in sorted(config.CHUNK_DIR.glob("month=*/_STATS.json")):
        s = json.loads(stats.read_text())
        print(f"  {s['month']}: {s['games_scanned']:>10,} scanned  {s['kept']:>8,} kept "
              f"({s['kept_analysed']:,} analysed, {s['kept_calibration']:,} calibration)  {s['chunks']} chunks")

    print("== lake")
    for table in ("games", "moves", "moves_ours", "game_features", "player_features", "baselines"):
        path = config.LAKE_DIR / table
        if not path.exists():
            print(f"  {table:16} -")
            continue
        size = sum(p.stat().st_size for p in path.rglob("*.parquet"))
        months = sorted({p.name for p in path.glob("month=*")})
        print(f"  {table:16} {size / 1e6:8.1f} MB  {', '.join(m[6:] for m in months)}")

    print("== labels")
    labels = storage.load_labels_pandas()
    if len(labels):
        n, flagged = len(labels), int((labels["label"] == 1).sum())
        print(f"  {n:,} players checked, {flagged:,} tosViolation ({flagged / n:.2%}), "
              f"{int(labels['disabled'].sum()):,} closed")
    else:
        print("  none yet")

    print("== models")
    cur = config.MODELS_DIR / "current.json"
    if cur.exists():
        c = json.loads(cur.read_text())
        m = json.loads((config.MODELS_DIR / c["version"] / "metrics.json").read_text())
        print(f"  current {c['version']} ({c['model']}), trained {m['trained_at'][:16]}")
        for name, r in m["metrics"].items():
            print(f"    {name:10} PR-AUC {r.get('pr_auc') or float('nan'):.3f}  "
                  f"P@100 {r.get('precision_at_100') or float('nan'):.2f}  "
                  f"R@1%FPR {r.get('recall_at_1pct_fpr') or float('nan'):.2f}")
    else:
        print("  none yet")


if __name__ == "__main__":
    main()
