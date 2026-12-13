"""Opponent graph (J8 and the review app): who played whom, groups of banned or high-risk accounts
that played each other, series that look like rating farming, and one player's opponents.

Everything is plain pandas/Python except connected_components, which runs on Spark DataFrames.
None of it feeds the model: an opponent's ban is a label, and Lichess pairs banned accounts with
each other, so "plays banned accounts" partly means "already banned" (label leakage).
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

STATUS_ORDER = {"flagged": 0, "closed": 1, "open": 2, "unknown": 3}
CHECKED = ("flagged", "closed", "open")
REPEAT_GAMES = 3            # a pair that met this often counts as a repeated pairing
SHORT_PLIES = 20            # a decisive game over within 10 moves each: a resignation or a dropped game
FARM_MIN_GAMES = 3          # rating farming: at least this many decided games between the two accounts
FARM_MIN_SHARE = 0.8        # ... the winner took at least this share of the points
FARM_NEW_DAYS = 30          # ... and the loser was banned or closed, at most this many days old at the first
FARM_SHORT_SHARE = 0.5      #     game, or at least this share of the games were short
SHARE_EDGES = [0.1, 0.25, 0.5]   # buckets of the share of a player's checked opponents that Lichess banned


def _num(x) -> float | None:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(x) else x


def statuses(labels: pd.DataFrame) -> pd.DataFrame:
    """player, status, created_at from storage.load_labels_pandas(): flagged = Lichess ToS violation,
    closed = account closed for another or unknown reason, open = open and unmarked when checked."""
    out = labels[["player", "created_at"]].copy()
    out["status"] = np.where(labels["tos_violation"], "flagged", np.where(labels["disabled"], "closed", "open"))
    return out


# ---------------------------------------------------------------- Spark: connected components

def connected_components(edges, max_rounds: int = 100):
    """Connected components of an undirected graph with plain Spark joins (no GraphFrames).

    edges: Spark DataFrame (src, dst). Every node starts labelled with its own name and takes the
    smallest label among itself and its neighbours until no label changes (min-label propagation):
    one round per step of the longest shortest path in a component, plus one to see nothing changed.
    Returns (Spark DataFrame (node, comp), rounds); comp is the smallest node name of the component.
    """
    from pyspark.sql import functions as fn

    both = (edges.select("src", "dst")
            .unionByName(edges.select(fn.col("dst").alias("src"), fn.col("src").alias("dst")))
            .where(fn.col("src") != fn.col("dst")).distinct().localCheckpoint())
    comp = both.select(fn.col("src").alias("node")).distinct().withColumn("comp", fn.col("node")).localCheckpoint()
    for rounds in range(1, max_rounds + 1):
        smallest = (both.join(comp.select(fn.col("node").alias("dst"), fn.col("comp").alias("c")), "dst")
                    .groupBy(fn.col("src").alias("node")).agg(fn.min("c").alias("nb")))
        new = (comp.join(smallest, "node", "left")
               .select("node", fn.least("comp", fn.coalesce("nb", "comp")).alias("comp")).localCheckpoint())
        changed = (new.join(comp.select("node", fn.col("comp").alias("old")), "node")
                   .where(fn.col("comp") != fn.col("old")).count())
        comp = new
        if changed == 0:
            return comp, rounds
    raise RuntimeError(f"connected components did not settle in {max_rounds} rounds")


# ---------------------------------------------------------------- statistics

def flag_rate_by_share(players: pd.DataFrame) -> list[dict]:
    """How often a checked player is banned, by the share of their checked opponents Lichess banned.

    players: status, flagged_opponents, checked_opponents (one row per checked player).
    """
    df = players[players["checked_opponents"] > 0]
    share = df["flagged_opponents"] / df["checked_opponents"]
    cuts = [0.0, *SHARE_EDGES, 1.0]
    buckets = [("none", share == 0, 0.0, 0.0)]
    for lo, hi in zip(cuts[:-1], cuts[1:], strict=True):
        label = f"up to {hi:.0%}" if lo == 0 else f"over {lo:.0%}" if hi == 1.0 else f"{lo:.0%}–{hi:.0%}"
        buckets.append((label, (share > lo) & (share <= hi), lo, hi))
    out = []
    for label, sel, lo, hi in buckets:
        n, k = int(sel.sum()), int((df.loc[sel, "status"] == "flagged").sum())
        out.append({"bucket": label, "lo": lo, "hi": hi, "players": n, "flagged": k, "rate": k / n if n else None})
    return out


def pairs_vs_chance(checked_pairs: int, flagged_pairs: int, flagged_degree: int) -> float | None:
    """Pairs of banned players expected by chance among checked pairs, keeping every player's number
    of opponents (configuration model): D^2 / 4m, D = opponents of banned players, m = checked pairs."""
    return flagged_degree ** 2 / (4 * checked_pairs) if checked_pairs else None


# ---------------------------------------------------------------- clusters

def cluster_docs(comp: pd.DataFrame, edges: pd.DataFrame, people: pd.DataFrame, threshold: float,
                 min_size: int = 3) -> list[dict]:
    """One document per connected group of banned or high-risk accounts (min_size+ members), largest first.

    comp: node, comp (connected_components); edges: a, b, games, speeds, months (pairs between two
    such accounts); people: player, status, max_risk. A lead is a member Lichess has not banned whose
    risk is at or above the alert threshold.
    """
    if comp.empty:
        return []
    comp = comp[comp.groupby("comp")["node"].transform("size") >= min_size]
    status_of = dict(zip(people["player"], people["status"], strict=True))
    risk_of = dict(zip(people["player"], people["max_risk"], strict=True))
    ends = pd.concat([edges[["a", "games"]].rename(columns={"a": "node"}),
                      edges[["b", "games"]].rename(columns={"b": "node"})]).groupby("node")["games"]
    played, degree = ends.sum(), ends.size()
    comp_of = comp.set_index("node")["comp"]
    e = edges[edges["a"].isin(comp_of.index)].assign(comp=lambda d: d["a"].map(comp_of))
    docs = []
    for cid, members in comp.groupby("comp"):
        rows = []
        for p in members["node"]:
            st = status_of.get(p)
            st = st if isinstance(st, str) else "unknown"
            risk = _num(risk_of.get(p))
            rows.append({"player": p, "status": st, "risk": risk, "games": int(played.get(p, 0)),
                         "opponents": int(degree.get(p, 0)),
                         "lead": st != "flagged" and risk is not None and risk >= threshold})
        rows.sort(key=lambda r: (not r["lead"], STATUS_ORDER[r["status"]], -r["games"], r["player"]))
        ce = e[e["comp"] == cid]
        docs.append({"size": len(rows), "banned": sum(r["status"] == "flagged" for r in rows),
                     "leads": sum(r["lead"] for r in rows), "games": int(ce["games"].sum()),
                     "speeds": sorted({str(s) for v in ce["speeds"] for s in v}),
                     "months": sorted({str(m) for v in ce["months"] for m in v}),
                     "members": rows,
                     "edges": [{"a": r["a"], "b": r["b"], "games": int(r["games"])} for r in ce.to_dict("records")]})
    docs.sort(key=lambda d: (-d["size"], -d["games"], d["members"][0]["player"]))
    for i, d in enumerate(docs, start=1):
        d["_id"] = f"C{i}"
    return docs


# ---------------------------------------------------------------- rating farming

def farming(pairs: pd.DataFrame, people: pd.DataFrame) -> list[dict]:
    """Series of games between two accounts that look like rating farming, each with its evidence.

    pairs: J8 pair rows (a, b, games, results, a_pts, short, first_ts, last_ts, a_elo, b_elo,
    a_elo_first, a_elo_last, b_elo_first, b_elo_last, speeds, game_ids); people: player, status,
    created_at. A series counts when FARM_MIN_GAMES+ games had a result, one side took FARM_MIN_SHARE+
    of the points, and the loser's account was banned or closed, was at most FARM_NEW_DAYS days old at
    the first game, or FARM_SHORT_SHARE+ of the games were decisive within SHORT_PLIES plies.
    Strongest evidence first.
    """
    status_of = dict(zip(people["player"], people["status"], strict=True))
    created_of = dict(zip(people["player"], people["created_at"], strict=True))
    out = []
    for r in pairs.to_dict("records"):
        results, a_pts = int(_num(r.get("results")) or 0), _num(r.get("a_pts")) or 0.0
        if results < FARM_MIN_GAMES:
            continue
        if a_pts >= FARM_MIN_SHARE * results:
            w, lo, w_pts, side, other = r["a"], r["b"], a_pts, "a", "b"
        elif a_pts <= (1 - FARM_MIN_SHARE) * results:
            w, lo, w_pts, side, other = r["b"], r["a"], results - a_pts, "b", "a"
        else:
            continue
        l_status = status_of.get(lo) if isinstance(status_of.get(lo), str) else "unknown"
        w_status = status_of.get(w) if isinstance(status_of.get(w), str) else "unknown"
        start, created = _utc(r.get("first_ts")), _utc(created_of.get(lo))
        age = (start - created).total_seconds() / 86400 if start is not None and created is not None else None
        short = int(_num(r.get("short")) or 0)
        evidence = []
        if l_status == "flagged":
            evidence.append("loser_banned")
        elif l_status == "closed":
            evidence.append("loser_closed")
        if age is not None and age <= FARM_NEW_DAYS:
            evidence.append("loser_new")
        if short >= FARM_SHORT_SHARE * results:
            evidence.append("short_games")
        if not evidence:
            continue
        w_elo, l_elo = _num(r.get(f"{side}_elo")), _num(r.get(f"{other}_elo"))
        first, last = _num(r.get(f"{side}_elo_first")), _num(r.get(f"{side}_elo_last"))
        out.append({"_id": f"{w}|{lo}", "winner": w, "loser": lo, "games": int(r["games"]), "results": results,
                    "winner_pts": w_pts, "short": short, "winner_status": w_status, "loser_status": l_status,
                    "loser_age_days": None if age is None else round(age, 1),
                    "rating_gap": None if w_elo is None or l_elo is None else w_elo - l_elo,
                    "winner_gain": None if first is None or last is None else last - first, "evidence": evidence,
                    "speeds": [str(x) for x in (r.get("speeds") if r.get("speeds") is not None else [])],
                    "game_ids": [str(x) for x in (r.get("game_ids") if r.get("game_ids") is not None else [])],
                    "first_ts": _iso(start), "last_ts": _iso(_utc(r.get("last_ts")))})
    out.sort(key=lambda d: (-len(d["evidence"]), -d["games"], d["_id"]))
    return out


def _utc(x) -> pd.Timestamp | None:
    if x is None:
        return None
    try:
        t = pd.Timestamp(x)
    except (TypeError, ValueError):
        return None
    if pd.isna(t):
        return None
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _iso(x) -> str | None:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return None
    return x.isoformat() if hasattr(x, "isoformat") else str(x)


# ---------------------------------------------------------------- one player's opponents (review app)

def opponents(player: str, pairs: list[dict], status_of: dict[str, str]) -> dict:
    """One player's opponents from J8's pair documents, seen from the player's side.

    pairs: opponent_pairs documents with the player as a or b; status_of: player -> status for the
    opponents that the label crawler has checked. Rows: most games first.
    """
    rows = []
    for p in pairs:
        mine = p["a"] == player
        opp = p["b"] if mine else p["a"]
        results, draws = int(p.get("results") or 0), int(p.get("draws") or 0)
        pts = float(p.get("a_pts") or 0.0) if mine else results - float(p.get("a_pts") or 0.0)
        wins = int(round(pts - 0.5 * draws))
        rows.append({"opponent": opp, "games": int(p["games"]), "wins": wins, "draws": draws,
                     "losses": results - wins - draws, "elo": p.get("a_elo" if mine else "b_elo"),
                     "opp_elo": p.get("b_elo" if mine else "a_elo"), "status": status_of.get(opp, "unknown"),
                     "risk": p.get("b_risk" if mine else "a_risk"), "speeds": p.get("speeds", []),
                     "first_ts": p.get("first_ts"), "last_ts": p.get("last_ts"), "game_ids": p.get("game_ids", [])})
    rows.sort(key=lambda r: (-r["games"], STATUS_ORDER.get(r["status"], 9), r["opponent"]))
    games = sum(r["games"] for r in rows)
    checked = [r for r in rows if r["status"] in CHECKED]
    by = {s: [r for r in rows if r["status"] == s] for s in STATUS_ORDER}
    return {"games": games, "opponents": len(rows), "checked_opponents": len(checked),
            "banned_opponents": len(by["flagged"]), "banned_games": sum(r["games"] for r in by["flagged"]),
            "closed_opponents": len(by["closed"]), "closed_games": sum(r["games"] for r in by["closed"]),
            "repeat_opponents": sum(r["games"] >= REPEAT_GAMES for r in rows),
            "top": rows[0] if rows else None, "rows": rows}
