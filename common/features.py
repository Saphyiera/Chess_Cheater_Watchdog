"""Feature definitions: move -> game -> player.

Pure pandas/numpy functions. The batch layer runs them inside Spark (`applyInPandas`), the
streaming job runs them on each live game, so a player gets the same numbers from both layers.

Signals (from the deep dive): move quality, clock use, game flow, results and rating, context.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from common import chessmath as cm

# ---------------------------------------------------------------- game level (one side of one game)

GAME_KEY_COLS = ["game_id", "side", "player", "speed", "utc_ts", "month"]
GAME_FEATURE_COLS = [
    "n_moves", "n_eval_moves",
    # move quality
    "acpl", "acc_mean", "acc_median", "acc_std", "pct_best", "pct_mistake", "pct_blunder",
    "acc_balanced",
    # game flow
    "acc_opening", "acc_middlegame", "acc_endgame", "acc_behind", "switch_on_delta",
    # clock use
    "think_mean", "think_std", "think_cv", "think_diff_corr", "instant_critical", "time_used_pct",
    # results and rating
    "elo", "opp_elo", "score", "expected",
]

INSTANT_S = 1.0          # a move faster than this is "instant"
CRITICAL_SWING = 10.0    # opponent's last move moved our win chance by 10+ points
BEHIND_WIN = 35.0        # mover's win chance below 35% = behind
BALANCED = (35.0, 65.0)  # win chance in this band = balanced, usually harder positions
MISTAKE_DROP, BLUNDER_DROP = 20.0, 30.0   # Lichess's win-chance thresholds
BEST_CP = 10.0           # within 10 centipawns of the engine's choice counts as "best"


def _nanmean(x) -> float:
    x = np.asarray(x, dtype=float)
    x = x[~np.isnan(x)]
    return float(x.mean()) if x.size else math.nan


def _nanstd(x) -> float:
    x = np.asarray(x, dtype=float)
    x = x[~np.isnan(x)]
    return float(x.std()) if x.size > 1 else math.nan


GAME_INFO_COLS = ["elo", "opp_elo", "result", "base_s"]
MOVE_COLS = ["ply", "accuracy", "cp_loss", "win_pct", "win_drop", "think_s", "clock_s", "phase"]


def game_features_frame(moves: pd.DataFrame) -> pd.DataFrame:
    """Features for many (game_id, side) pairs at once, fully vectorized.

    moves: moves rows (MOVE_COLS) joined with the game columns of the mover (GAME_KEY_COLS that are
    present, plus elo, opp_elo, result, base_s). Any row order. Returns one row per (game_id, side).
    This is the single definition: game_features (streaming) calls it on one game.
    """
    keys = ["game_id", "side"]
    df = moves.sort_values(keys + ["ply"], kind="stable").reset_index(drop=True)
    for c in ("accuracy", "cp_loss", "win_pct", "win_drop", "think_s", "clock_s"):
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    g = df.groupby(keys, sort=False)

    acc, cpl, wdrop = df["accuracy"], df["cp_loss"], df["win_drop"]
    ev = (df["ply"] > cm.BOOK_PLIES) & acc.notna()          # quality features skip book moves
    wb = df["win_pct"] + wdrop                               # mover's win chance before the move
    # how much the opponent's last move changed our win chance: a proxy for position difficulty
    swing = (wb - g["win_pct"].shift(1)).abs()
    think = df["think_s"]

    def masked(values: pd.Series, mask: pd.Series) -> pd.Series:
        return values.where(mask)

    cols = {
        "_acc_ev": masked(acc, ev),
        "_cpl_ev": masked(cpl, ev),
        "_best": masked((cpl <= BEST_CP).astype(float), ev),
        "_mistake": masked((wdrop >= MISTAKE_DROP).astype(float), ev),
        "_blunder": masked((wdrop >= BLUNDER_DROP).astype(float), ev),
        "_acc_bal": masked(acc, ev & (wb >= BALANCED[0]) & (wb <= BALANCED[1])),
        "_acc_behind": masked(acc, ev & (wb < BEHIND_WIN)),
        "_think": think,
    }
    for phase in ("opening", "middlegame", "endgame"):
        cols[f"_acc_{phase}"] = masked(acc, df["phase"] == phase)   # every move, book included
    crit = (swing >= CRITICAL_SWING) & think.notna()
    cols["_instant"] = masked((think < INSTANT_S).astype(float), crit)
    # Pearson correlation of think time and swing from per-group sums (rows where both exist)
    both = think.notna() & swing.notna()
    x, y = think.where(both), swing.where(both)
    cols.update({"_n": both.astype(float), "_x": x, "_y": y, "_xx": x * x, "_yy": y * y, "_xy": x * y})
    work = pd.DataFrame(cols)
    work[keys] = df[keys]
    wg = work.groupby(keys, sort=False)
    means = wg[[c for c in cols if not c.startswith(("_n", "_x", "_y"))]].mean()
    sums = wg[["_n", "_x", "_y", "_xx", "_yy", "_xy"]].sum(min_count=1)
    counts = wg[["_acc_ev", "_think"]].count()

    out = g[[c for c in GAME_KEY_COLS + GAME_INFO_COLS if c in df.columns and c not in keys]].first()
    out["n_moves"] = g.size().astype(int)
    out["n_eval_moves"] = counts["_acc_ev"].astype(int)
    out["acpl"] = means["_cpl_ev"]
    out["acc_mean"] = means["_acc_ev"]
    out["acc_median"] = wg["_acc_ev"].median()
    out["acc_std"] = wg["_acc_ev"].std(ddof=0).where(counts["_acc_ev"] > 1)
    out["pct_best"] = means["_best"]
    out["pct_mistake"] = means["_mistake"]
    out["pct_blunder"] = means["_blunder"]
    out["acc_balanced"] = means["_acc_bal"]
    for phase in ("opening", "middlegame", "endgame"):
        out[f"acc_{phase}"] = means[f"_acc_{phase}"]
    out["acc_behind"] = means["_acc_behind"]
    out["switch_on_delta"] = out["acc_behind"] - out["acc_mean"]

    out["think_mean"] = means["_think"]
    out["think_std"] = wg["_think"].std(ddof=0).where(counts["_think"] > 1)
    out["think_cv"] = (out["think_std"] / out["think_mean"]).where(out["think_mean"] != 0)
    n = sums["_n"]
    var_x = sums["_xx"] / n - (sums["_x"] / n) ** 2
    var_y = sums["_yy"] / n - (sums["_y"] / n) ** 2
    cov = sums["_xy"] / n - (sums["_x"] / n) * (sums["_y"] / n)
    ok = (n >= 5) & (var_x > 1e-12) & (var_y > 1e-12)
    out["think_diff_corr"] = (cov / np.sqrt(var_x.clip(lower=1e-300) * var_y.clip(lower=1e-300))).where(ok)
    out["instant_critical"] = means["_instant"]

    last_clock = g["clock_s"].last()          # last non-null clock of the side
    base = pd.to_numeric(out["base_s"], errors="coerce") if "base_s" in out else np.nan
    out["time_used_pct"] = ((base - last_clock) / base).clip(lower=0.0).where(base > 0)

    elo = pd.to_numeric(out.get("elo"), errors="coerce").astype(float)
    opp = pd.to_numeric(out.get("opp_elo"), errors="coerce").astype(float)
    out["elo"], out["opp_elo"] = elo, opp
    side = out.index.get_level_values("side")
    result = out.get("result")
    white_score = result.map({"1-0": 1.0, "0-1": 0.0, "1/2-1/2": 0.5}) if result is not None else np.nan
    out["score"] = np.where(side == "w", white_score, 1.0 - white_score)
    out["expected"] = 1.0 / (1.0 + 10 ** ((opp - elo) / 400.0))

    out = out.reset_index()
    for k in GAME_KEY_COLS:
        if k not in out:
            out[k] = None
    return out[GAME_KEY_COLS + GAME_FEATURE_COLS]


def game_features(moves: pd.DataFrame, game: dict) -> dict:
    """Features for one side of one game (the streaming job's entry point).

    moves: that side's rows of the moves table (MOVE_COLS), in any order.
    game: side, elo, opp_elo, result, base_s plus key columns.
    """
    df = moves[[c for c in MOVE_COLS if c in moves.columns]].copy()
    for k in GAME_KEY_COLS + GAME_INFO_COLS:
        df[k] = game.get(k)
    if df.empty:
        return {k: game.get(k) for k in GAME_KEY_COLS} | {"n_moves": 0, "n_eval_moves": 0}
    row = game_features_frame(df).iloc[0].to_dict()
    return {k: (None if k in GAME_KEY_COLS and isinstance(v, float) and math.isnan(v) else v)
            for k, v in row.items()}


def game_features_pdf(pdf: pd.DataFrame) -> pd.DataFrame:
    """applyInPandas wrapper: one group = a bucket of many games (moves joined with game columns)."""
    return game_features_frame(pdf)


# ---------------------------------------------------------------- player level (player x month x speed)

PLAYER_KEY_COLS = ["player", "month", "speed"]
MEAN_OF_GAME_COLS = [
    "acc_mean", "acpl", "acc_std", "pct_best", "pct_mistake", "pct_blunder", "acc_balanced",
    "acc_opening", "acc_middlegame", "acc_endgame", "switch_on_delta",
    "think_mean", "think_cv", "think_diff_corr", "instant_critical", "time_used_pct",
]
PLAYER_FEATURE_COLS = ["n_games", "n_eval_games", *MEAN_OF_GAME_COLS,
                       "acc_game_std", "acc_game_max", "pct_games_acc90",
                       "score_mean", "perf_minus_exp", "win_rate_vs_stronger",
                       "rating_change", "elo_mean", "games_per_day"]

# Direction in which each feature looks like engine use; used by the z-score baseline.
SUSPICION_DIRECTION = {
    "acc_mean": +1, "acpl": -1, "pct_best": +1, "pct_blunder": -1, "acc_balanced": +1,
    "switch_on_delta": +1, "think_cv": -1, "think_diff_corr": -1, "perf_minus_exp": +1,
    "acc_game_max": +1,
}
MODEL_FEATURES = PLAYER_FEATURE_COLS + ["band", "account_age_days"] + [f"z_{k}" for k in SUSPICION_DIRECTION]


def add_account_age(players: pd.DataFrame, labels: pd.DataFrame, at=None) -> pd.DataFrame:
    """account_age_days at the start of the player's month (or at `at` for live scoring)."""
    out = players.merge(labels[["player", "created_at"]], on="player", how="left") \
        if "created_at" not in players else players.copy()
    ref = pd.to_datetime(out["month"] + "-01", utc=True) if at is None else pd.Timestamp(at, tz="UTC")
    out["account_age_days"] = (ref - pd.to_datetime(out["created_at"], utc=True)).dt.days.astype(float)
    return out.drop(columns=["created_at"])


def player_features_frame(games: pd.DataFrame) -> pd.DataFrame:
    """Aggregate game features per player x month x time control, vectorized (one row per group)."""
    keys = PLAYER_KEY_COLS
    df = games.sort_values("utc_ts", kind="stable").reset_index(drop=True)
    num = [*MEAN_OF_GAME_COLS, "acc_mean", "score", "expected", "elo", "opp_elo", "n_eval_moves"]
    for c in set(num):
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    ev = df["n_eval_moves"] > 0
    acc_ev = df["acc_mean"].where(ev)
    work = pd.DataFrame({
        "_ev": ev.astype(float),
        "_acc_ev": acc_ev,
        "_acc90": (acc_ev >= 90).astype(float).where(acc_ev.notna()),
        "_perf": df["score"] - df["expected"],
        "_stronger": df["score"].where(df["opp_elo"] > df["elo"] + 100),
        "_date": pd.to_datetime(df["utc_ts"]).dt.normalize(),
        **{c: df[c] for c in {*MEAN_OF_GAME_COLS, "score", "elo"}},
    })
    work[keys] = df[keys]
    g = work.groupby(keys, sort=False, dropna=False)

    out = g[MEAN_OF_GAME_COLS].mean()
    out["n_games"] = g.size().astype(int)
    out["n_eval_games"] = g["_ev"].sum().astype(int)
    n_acc = g["_acc_ev"].count()
    out["acc_game_std"] = g["_acc_ev"].std(ddof=0).where(n_acc > 1)
    out["acc_game_max"] = g["_acc_ev"].max()
    out["pct_games_acc90"] = g["_acc90"].mean()
    out["score_mean"] = g["score"].mean()
    out["perf_minus_exp"] = g["_perf"].mean()
    out["win_rate_vs_stronger"] = g["_stronger"].mean()
    n_elo = g["elo"].count()
    out["rating_change"] = (g["elo"].last() - g["elo"].first()).where(n_elo > 1, 0.0)
    out["elo_mean"] = g["elo"].mean()
    days = g["_date"].nunique()
    out["games_per_day"] = (out["n_games"] / days).where(days > 0)
    band = (np.floor(out["elo_mean"] / 200) * 200).clip(600, 2800)
    out["band"] = band.astype(object).where(band.notna(), None).map(lambda b: None if b is None else int(b))
    out = out.reset_index()
    return out[[*keys, *PLAYER_FEATURE_COLS, "band"]]


def player_features(games: pd.DataFrame) -> dict:
    """One player's features (one month, one time control)."""
    return player_features_frame(games).iloc[0].to_dict()


def player_features_pdf(pdf: pd.DataFrame) -> pd.DataFrame:
    """applyInPandas wrapper: one group = a bucket of many players."""
    return player_features_frame(pdf)


# ---------------------------------------------------------------- baselines and z-scores

def add_z_scores(players: pd.DataFrame, baselines: pd.DataFrame) -> pd.DataFrame:
    """Join speed x band baselines (long format: speed, band, feature, mean, std) and add z_<feature>."""
    out = players.copy()
    wide = baselines.pivot_table(index=["speed", "band"], columns="feature", values=["mean", "std"])
    wide.columns = [f"{stat}__{feat}" for stat, feat in wide.columns]
    wide = wide.reset_index()
    # bands compared as numbers: a player without a rating has band None, which would make the column
    # object-typed and the join fail
    wide["_band"] = pd.to_numeric(wide.pop("band"), errors="coerce").astype(float)
    out["_band"] = pd.to_numeric(out["band"], errors="coerce").astype(float)
    out = out.merge(wide, on=["speed", "_band"], how="left").drop(columns="_band")
    for feat in SUSPICION_DIRECTION:
        mu, sd = out.get(f"mean__{feat}"), out.get(f"std__{feat}")
        if mu is None or sd is None:
            out[f"z_{feat}"] = np.nan
            continue
        out[f"z_{feat}"] = (out[feat] - mu) / sd.where(sd > 1e-9)
    return out.drop(columns=[c for c in out.columns if c.startswith(("mean__", "std__"))])


def z_suspicion(df: pd.DataFrame) -> pd.Series:
    """Statistical baseline: mean of z-scores signed so that positive = more engine-like."""
    parts = [df[f"z_{k}"] * d for k, d in SUSPICION_DIRECTION.items() if f"z_{k}" in df]
    return pd.concat(parts, axis=1).mean(axis=1, skipna=True)


# ---------------------------------------------------------------- live: profile + current game

def live_player_vector(profile: dict | None, game: dict) -> dict:
    """Player features as if the live game were one more game in the player's history.

    profile: the player's row from `player_profiles` (means over their history) or None.
    game: output of game_features for the live game so far.
    """
    gf = {**game}
    if not profile:
        vec = {col: gf.get(col, math.nan) for col in MEAN_OF_GAME_COLS}
        accs = gf.get("acc_mean", math.nan)
        vec.update({
            "n_games": 1, "n_eval_games": int(gf.get("n_eval_moves", 0) > 0),
            "acc_game_std": math.nan, "acc_game_max": accs,
            "pct_games_acc90": float(accs >= 90) if not _isnan(accs) else math.nan,
            "score_mean": gf.get("score", math.nan),
            "perf_minus_exp": math.nan, "win_rate_vs_stronger": math.nan,
            "rating_change": 0.0, "elo_mean": gf.get("elo", math.nan), "games_per_day": 1.0,
        })
    else:
        n = float(profile.get("n_games") or 0)
        vec = dict(profile)
        for col in MEAN_OF_GAME_COLS:
            old, new = profile.get(col), gf.get(col)
            if _isnan(new):
                continue
            vec[col] = new if _isnan(old) else (old * n + new) / (n + 1)
        vec["n_games"] = n + 1
        if not _isnan(gf.get("acc_mean")):
            vec["acc_game_max"] = max(_nz(profile.get("acc_game_max"), 0), gf["acc_mean"])
    vec["band"] = cm.rating_band(vec.get("elo_mean") if not _isnan(vec.get("elo_mean")) else gf.get("elo"))
    return vec


def _isnan(x) -> bool:
    return x is None or (isinstance(x, float) and math.isnan(x))


def _nz(x, default):
    return default if _isnan(x) else x
