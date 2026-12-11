"""The batch layer in plain pandas, on a sample of chunks: no Spark, no Docker.

Runs the same shared functions the Spark jobs call (common.pgn, common.features, J4's
compute_baselines, common.models), so it checks the logic quickly on a laptop. The real pipeline
is still the Spark jobs (make batch).

    python -m tools.local_pipeline --train 2026-04 --test 2026-05 --max-games 30000
"""
from __future__ import annotations

import argparse
import itertools

import numpy as np
import pandas as pd

from common import config, storage
from common import features as F
from common import models as M
from common import pgn as P
from jobs.j4_baselines import compute_baselines


def load_month(month: str, max_games: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    games, moves = [], []
    chunks = sorted((config.CHUNK_DIR / f"month={month}").glob("part-*.pgn.zst"))
    for path in chunks:
        with open(path, "rb") as fh:
            for gt in itertools.islice(P.iter_games(P.read_zst_lines(fh)), max_games - len(games)):
                r = P.parse_game(gt)
                if r:
                    games.append(r[0])
                    moves += r[1]
        if len(games) >= max_games:
            break
    g = pd.DataFrame(games).assign(month=month)
    return g, pd.DataFrame(moves)


def player_table(g: pd.DataFrame, m: pd.DataFrame) -> pd.DataFrame:
    sides = pd.concat([
        g.assign(side="w", player=g["white"], elo=g["white_elo"], opp_elo=g["black_elo"]),
        g.assign(side="b", player=g["black"], elo=g["black_elo"], opp_elo=g["white_elo"]),
    ])[["game_id", "side", "player", "elo", "opp_elo", "result", "base_s", "inc_s", "utc_ts", "month", "speed"]]
    joined = m.merge(sides, on=["game_id", "side"])
    gf = pd.DataFrame([F.game_features(grp, grp.iloc[0].to_dict())
                       for _, grp in joined.groupby(["game_id", "side"], sort=False)])
    return pd.DataFrame([F.player_features(grp) for _, grp in gf.groupby(["player", "month", "speed"])])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--train", nargs="+", default=["2026-04"])
    ap.add_argument("--test", nargs="+", default=[])
    ap.add_argument("--max-games", type=int, default=30000, help="games per month")
    args = ap.parse_args()

    tables = []
    for month in args.train + args.test:
        g, m = load_month(month, args.max_games)
        pf = player_table(g, m)
        print(f"{month}: {len(g)} games, {len(m)} moves, {len(pf)} player rows")
        tables.append(pf)
    pf = pd.concat(tables, ignore_index=True)
    labels = storage.load_labels_pandas()
    print(f"labels: {len(labels)} checked, {int((labels['label'] == 1).sum())} flagged")

    train_pf = pf[pf["month"].isin(args.train)]
    flagged = set(labels.loc[labels["label"] == 1, "player"])
    base = compute_baselines(train_pf[~train_pf["player"].isin(flagged)], min_players=30)
    df = F.add_account_age(F.add_z_scores(pf, base), labels).merge(labels[["player", "label"]], on="player",
                                                                   how="left")
    lab = df[df["label"].notna()].copy()
    lab["label"] = lab["label"].astype(int)
    if args.test:
        tr, te = lab[lab["month"].isin(args.train)], lab[lab["month"].isin(args.test)]
    else:
        rng = np.random.default_rng(3)
        test_players = set(rng.choice(lab["player"].unique(), size=int(lab["player"].nunique() * 0.3),
                                      replace=False))
        tr, te = lab[~lab["player"].isin(test_players)], lab[lab["player"].isin(test_players)]
    print(f"train {len(tr)} ({tr['label'].sum()} flagged), test {len(te)} ({te['label'].sum()} flagged)")
    if tr["label"].sum() < 5 or te["label"].sum() < 2:
        print("too few flagged players for a model yet: let the crawler run")
        return
    cols = list(F.MODEL_FEATURES)
    results = {}
    for name, model in (("zscore", M.ZScoreModel(cols)), ("gbt", M.GBTModel(cols)),
                        ("iforest", M.IsoForestModel(cols)), ("swarm", M.SwarmModel(cols, n_members=15))):
        model.fit(tr if name != "iforest" else df[df["month"].isin(args.train)], tr["label"].to_numpy())
        results[name] = M.evaluate(te["label"].to_numpy(), model.predict(te))
    print(pd.DataFrame(results).T[["pr_auc", "precision_at_100", "recall_at_1pct_fpr", "positives", "n",
                                   "base_rate"]].to_string())
    gbt = M.GBTModel(cols).fit(tr, tr["label"].to_numpy())
    imp = sorted(gbt.feature_importance().items(), key=lambda kv: -kv[1])[:10]
    print("top GBT features:", ", ".join(f"{k} {v:.2f}" for k, v in imp))


if __name__ == "__main__":
    main()
