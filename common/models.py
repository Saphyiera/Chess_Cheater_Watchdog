"""Model wrappers and metrics. Saved with joblib, loaded by J6 and the streaming job.

Every model takes a player feature DataFrame (features.MODEL_FEATURES) and returns a risk score
in 0..1 where higher = more engine-like. Reasons are model-agnostic: the most suspicious z-scores.
"""
from __future__ import annotations

import math
import os

import numpy as np

os.environ.setdefault("LOKY_MAX_CPU_COUNT", str(os.cpu_count() or 4))  # silences a joblib warning on Windows
import pandas as pd

from common import features as F

READABLE = {
    "acc_mean": "accuracy", "acpl": "avg centipawn loss", "pct_best": "share of best moves",
    "pct_blunder": "blunder rate", "acc_balanced": "accuracy in balanced positions",
    "switch_on_delta": "accuracy jump when behind", "think_cv": "think-time variation",
    "think_diff_corr": "think time vs difficulty", "perf_minus_exp": "results vs rating",
    "acc_game_max": "best-game accuracy",
}


def _matrix(df: pd.DataFrame, cols: list[str]) -> np.ndarray:
    X = df.reindex(columns=cols).astype(float).to_numpy()
    return X


class BaseModel:
    name = "base"

    def __init__(self, feature_cols: list[str] | None = None):
        self.feature_cols = feature_cols or list(F.MODEL_FEATURES)

    def fit(self, df: pd.DataFrame, y: np.ndarray) -> BaseModel:
        return self

    def predict(self, df: pd.DataFrame) -> np.ndarray:
        raise NotImplementedError

    def feature_importance(self) -> dict[str, float]:
        return {}


class ZScoreModel(BaseModel):
    """Regan-style baseline: compare with peers in the same speed x band, flag high z."""
    name = "zscore"

    def predict(self, df: pd.DataFrame) -> np.ndarray:
        z = F.z_suspicion(df).fillna(0.0).to_numpy()
        return 1.0 / (1.0 + np.exp(-1.5 * (z - 2.0)))

    def feature_importance(self) -> dict[str, float]:
        return {f"z_{k}": 1.0 / len(F.SUSPICION_DIRECTION) for k in F.SUSPICION_DIRECTION}


class GBTModel(BaseModel):
    """Gradient-boosted trees (LightGBM), class-weighted for the imbalance."""
    name = "gbt"

    def __init__(self, feature_cols=None, seed: int = 7, **params):
        super().__init__(feature_cols)
        self.seed = seed
        self.params = {"n_estimators": 400, "learning_rate": 0.03, "num_leaves": 31,
                       "min_child_samples": 20, "subsample": 0.8, "subsample_freq": 1,
                       "colsample_bytree": 0.8, "verbose": -1, **params}
        self.model = None

    def fit(self, df, y):
        import lightgbm as lgb

        pos = max(1, int(y.sum()))
        neg = max(1, int(len(y) - pos))
        self.model = lgb.LGBMClassifier(random_state=self.seed, scale_pos_weight=neg / pos, **self.params)
        self.model.fit(_matrix(df, self.feature_cols), y)
        return self

    def predict(self, df):
        return self.model.predict_proba(_matrix(df, self.feature_cols))[:, 1]

    def feature_importance(self):
        imp = self.model.booster_.feature_importance(importance_type="gain")
        total = imp.sum() or 1.0
        return {c: float(v / total) for c, v in zip(self.feature_cols, imp, strict=False)}


class IsoForestModel(BaseModel):
    """Isolation Forest on unlabelled players: catches outliers the labels miss."""
    name = "iforest"

    def fit(self, df, y=None):
        from sklearn.ensemble import IsolationForest

        X = _matrix(df, self.feature_cols)
        self.medians = np.nanmedian(X, axis=0)
        self.medians = np.where(np.isnan(self.medians), 0.0, self.medians)
        self.model = IsolationForest(n_estimators=300, contamination="auto", random_state=7)
        self.model.fit(self._fill(X))
        raw = -self.model.score_samples(self._fill(X))
        self.lo, self.hi = float(np.percentile(raw, 1)), float(np.percentile(raw, 99.9))
        return self

    def _fill(self, X):
        return np.where(np.isnan(X), self.medians, X)

    def predict(self, df):
        raw = -self.model.score_samples(self._fill(_matrix(df, self.feature_cols)))
        return np.clip((raw - self.lo) / max(1e-9, self.hi - self.lo), 0.0, 1.0)


class SwarmModel(BaseModel):
    """Swarm experiment: many small GBTs, each on a bootstrap and a random half of the features.

    Their votes are averaged. Compared against the single GBT in J5.
    """
    name = "swarm"

    def __init__(self, feature_cols=None, n_members: int = 25, seed: int = 11):
        super().__init__(feature_cols)
        self.n_members, self.seed = n_members, seed
        self.members: list[GBTModel] = []

    def fit(self, df, y):
        rng = np.random.default_rng(self.seed)
        cols = np.array(self.feature_cols)
        k = max(4, len(cols) // 2)
        self.members = []
        for i in range(self.n_members):
            idx = rng.integers(0, len(df), len(df))
            if y[idx].sum() == 0:
                continue
            member = GBTModel(list(rng.choice(cols, size=k, replace=False)), seed=self.seed + i,
                              n_estimators=120, num_leaves=15)
            member.fit(df.iloc[idx], y[idx])
            self.members.append(member)
        return self

    def predict(self, df):
        return np.mean([m.predict(df) for m in self.members], axis=0)

    def feature_importance(self):
        agg: dict[str, float] = {}
        for m in self.members:
            for c, v in m.feature_importance().items():
                agg[c] = agg.get(c, 0.0) + v / len(self.members)
        return agg


MODEL_CLASSES = {c.name: c for c in (ZScoreModel, GBTModel, IsoForestModel, SwarmModel)}


def top_reasons(row: pd.Series | dict, k: int = 3) -> list[str]:
    """The k most engine-like z-scores of one player, in words."""
    scored = []
    for feat, direction in F.SUSPICION_DIRECTION.items():
        z = row.get(f"z_{feat}")
        if z is None or (isinstance(z, float) and math.isnan(z)):
            continue
        scored.append((z * direction, feat, z))
    scored.sort(reverse=True)
    return [f"{READABLE[f]} {z:+.1f}σ vs peers" for s, f, z in scored[:k] if s > 1.0]


# ---------------------------------------------------------------- metrics

def recall_at_fpr(y: np.ndarray, s: np.ndarray, fpr: float = 0.01) -> float:
    neg = s[y == 0]
    if len(neg) == 0 or y.sum() == 0:
        return math.nan
    thr = np.quantile(neg, 1.0 - fpr)
    return float((s[y == 1] > thr).mean())


def precision_at_k(y: np.ndarray, s: np.ndarray, k: int = 100) -> float:
    if len(s) == 0:
        return math.nan
    top = np.argsort(-s)[: min(k, len(s))]
    return float(y[top].mean())


def evaluate(y: np.ndarray, s: np.ndarray) -> dict:
    from sklearn.metrics import average_precision_score, precision_recall_curve

    y = np.asarray(y).astype(int)
    s = np.asarray(s, dtype=float)
    out = {"n": int(len(y)), "positives": int(y.sum()), "base_rate": float(y.mean()) if len(y) else math.nan}
    if y.sum() == 0 or y.sum() == len(y):
        out.update(pr_auc=math.nan, precision_at_100=math.nan, recall_at_1pct_fpr=math.nan, pr_curve=[])
        return out
    out["pr_auc"] = float(average_precision_score(y, s))
    out["precision_at_100"] = precision_at_k(y, s, 100)
    out["recall_at_1pct_fpr"] = recall_at_fpr(y, s, 0.01)
    p, r, _ = precision_recall_curve(y, s)
    pick = np.linspace(0, len(p) - 1, num=min(50, len(p))).astype(int)
    out["pr_curve"] = [{"precision": float(p[i]), "recall": float(r[i])} for i in pick]
    return out
