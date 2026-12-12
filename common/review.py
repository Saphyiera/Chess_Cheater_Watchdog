"""What a reviewer sees for one game: replayed moves, per-move tags, and the game's features vs peers.

Shared by J7 (batch review export) and the review web app (live games), so a batch game and a
live game are explained the same way. Thresholds come from common.features, the same ones the
features and the model use.
"""
from __future__ import annotations

import math

import chess
import pandas as pd

from common import chessmath as cm
from common import features as F
from common.models import READABLE

# game-level features shown in the "why flagged" panel; direction +1 = higher is more engine-like
EXPLAIN = {k: d for k, d in F.SUSPICION_DIRECTION.items() if k in F.GAME_FEATURE_COLS}
INFO = ["acc_opening", "acc_middlegame", "acc_endgame", "think_mean", "instant_critical", "time_used_pct"]
LABELS = {**READABLE, "acc_opening": "accuracy, opening", "acc_middlegame": "accuracy, middlegame",
          "acc_endgame": "accuracy, endgame", "think_mean": "average think time (s)",
          "instant_critical": "instant replies in sharp positions", "time_used_pct": "share of clock used"}
PERCENT = {"pct_best", "pct_blunder", "instant_critical", "time_used_pct"}
Z_FLAG = 1.5   # a feature this many standard deviations towards "engine-like" is highlighted
# Think time vs difficulty chart: buckets of `swing`, how many points the opponent's last move moved
# the mover's win chance (the difficulty measure of think_diff_corr). Edges from the June data: about
# 30% of moves are under 0.5 and 10% over 10 (CRITICAL_SWING) in every time control.
DIFFICULTY_EDGES = [0.5, 2.0, 5.0, F.CRITICAL_SWING]


def _num(x):
    if x is None:
        return None
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(x) else x


def replay(moves: list[dict], start_fen: str | None = None) -> list[dict]:
    """Add san, uci and fen (position after the move) to each move, in ply order.

    A move may carry san (batch, from the PGN) or uci (live). Live moves also carry the position
    after the move: when our board disagrees with it (a feed joined mid-game, a missed move), the
    board jumps to that position.
    """
    board = chess.Board(start_fen or chess.STARTING_FEN)
    out = []
    for m in sorted(moves, key=lambda m: m["ply"]):
        mv = None
        try:
            if m.get("uci"):
                cand = chess.Move.from_uci(m["uci"])
                mv = cand if cand in board.legal_moves else None
            elif m.get("san"):
                mv = board.parse_san(m["san"])
        except ValueError:
            mv = None
        if mv is not None:
            san = board.san(mv)
            board.push(mv)
            if m.get("fen") and board.board_fen() != m["fen"].split()[0]:
                board = chess.Board(m["fen"])
                san = m.get("san") or mv.uci()
            out.append({**m, "san": san, "uci": mv.uci(), "fen": board.fen()})
        elif m.get("fen"):
            board = chess.Board(m["fen"])
            out.append({**m, "san": m.get("san") or m.get("uci") or "?", "fen": m["fen"]})
        else:
            break  # cannot follow the game any further
    return out


def tag_moves(moves: list[dict]) -> list[dict]:
    """Per-move context and tags, using the definitions of common.features.

    win_before: mover's win chance before the move; swing: how much the opponent's last move changed
    it (position difficulty). Tags: book, best, hard (balanced position), critical (big swing),
    instant, mistake, blunder; suspicious = a best move in a hard or critical spot after the book.
    """
    last_win = {"w": None, "b": None}
    out = []
    for m in moves:
        m = dict(m)
        side, ply = m.get("side"), m.get("ply") or 0
        acc, cpl, wdrop, win = (_num(m.get(k)) for k in ("accuracy", "cp_loss", "win_drop", "win_pct"))
        think = _num(m.get("think_s"))
        wb = win + wdrop if win is not None and wdrop is not None else None
        prev = last_win.get(side)
        swing = abs(wb - prev) if wb is not None and prev is not None else None
        if win is not None:
            last_win[side] = win
        tags = []
        if ply <= cm.BOOK_PLIES:
            tags.append("book")
        elif acc is not None:
            if cpl is not None and cpl <= F.BEST_CP:
                tags.append("best")
            if wb is not None and F.BALANCED[0] <= wb <= F.BALANCED[1]:
                tags.append("hard")
            if swing is not None and swing >= F.CRITICAL_SWING:
                tags.append("critical")
            if wdrop is not None and wdrop >= F.BLUNDER_DROP:
                tags.append("blunder")
            elif wdrop is not None and wdrop >= F.MISTAKE_DROP:
                tags.append("mistake")
        if think is not None and think < F.INSTANT_S and ply > 2:
            tags.append("instant")
        if m.get("engine_match") is True and ply > cm.BOOK_PLIES:
            tags.append("engine")
        m["win_before"] = wb
        m["swing"] = swing
        m["tags"] = tags
        m["suspicious"] = "best" in tags and ("hard" in tags or "critical" in tags)
        out.append(m)
    return out


def game_baselines(gf: pd.DataFrame) -> pd.DataFrame:
    """Peer mean and std of every explained feature per time control x rating band, over games.

    gf: game_features rows (one per game side). Output long format: speed, band, feature, mean, std, n.
    """
    df = gf.copy()
    df["band"] = df["elo"].map(cm.rating_band)
    feats = list(EXPLAIN) + INFO
    long = df.melt(id_vars=["speed", "band"], value_vars=feats, var_name="feature").dropna(subset=["value"])
    out = long.groupby(["speed", "band", "feature"])["value"].agg(["mean", "std", "count"]).reset_index()
    return out.rename(columns={"count": "n"})


def explain_side(features: dict, peers: dict[str, dict]) -> list[dict]:
    """The game's features next to its peers' (same time control and rating band), most engine-like first.

    peers: feature -> {mean, std}. Each row: feature, label, value, peer_mean, z (signed so that
    positive = more engine-like, None for context-only rows), flag (z >= Z_FLAG), percent.
    """
    rows = []
    for feat in list(EXPLAIN) + INFO:
        val = _num(features.get(feat))
        if val is None:
            continue
        p = peers.get(feat) or {}
        mu, sd = _num(p.get("mean")), _num(p.get("std"))
        z = None
        if feat in EXPLAIN and mu is not None and sd and sd > 1e-9:
            z = (val - mu) / sd * EXPLAIN[feat]
        rows.append({"feature": feat, "label": LABELS.get(feat, feat), "value": val, "peer_mean": mu,
                     "z": z, "flag": z is not None and z >= Z_FLAG, "percent": feat in PERCENT,
                     "context": feat not in EXPLAIN})
    rows.sort(key=lambda r: (r["context"], -(r["z"] if r["z"] is not None else -99)))
    return rows


def _san(board: chess.Board, uci: str | None) -> str | None:
    try:
        return board.san(chess.Move.from_uci(uci)) if uci else None
    except (ValueError, AssertionError):
        return None


def engine_pass(moves: list[dict], start_fen: str | None = None, fill_evals: bool = False,
                progress=None) -> list[dict]:
    """Run Stockfish over replayed moves (with uci and fen): engine_best (best move before each move),
    engine_match, best_after; with fill_evals also eval_cp and mate. progress(i, n) is called per position."""
    from common import engine

    board = chess.Board(start_fen or chess.STARTING_FEN)
    best = engine.analyse(board)["best"]
    out = []
    for i, m in enumerate(moves, start=1):
        best_san = _san(board, best)
        board = chess.Board(m["fen"])
        an = engine.analyse(board)
        m = {**m, "engine_best": best, "engine_best_san": best_san,
             "engine_match": (m.get("uci") == best) if best and m.get("uci") else None, "best_after": an["best"]}
        if fill_evals:
            m["eval_cp"], m["mate"] = an["cp"], an["mate"]
        best = an["best"]
        out.append(m)
        if progress:
            progress(i, len(moves))
    return out


MOVE_FIELDS = ["ply", "side", "san", "uci", "fen", "eval_cp", "mate", "clock_s", "think_s", "win_pct",
               "win_drop", "accuracy", "cp_loss", "phase", "win_before", "swing", "tags", "suspicious",
               "engine_best", "engine_best_san", "engine_match", "best_after"]


def difficulty_bucket(swing) -> int | None:
    """Index of the DIFFICULTY_EDGES bucket of a swing (0 = calm ... len(edges) = sharp)."""
    s = _num(swing)
    if s is None:
        return None
    return next((i for i, edge in enumerate(DIFFICULTY_EDGES) if s < edge), len(DIFFICULTY_EDGES))


def think_curve_for(curves: pd.DataFrame | None, speed: str | None, elo) -> list[dict] | None:
    """Similar players' think time per difficulty bucket (J7's quartiles) for one time control and
    rating band. A band missing a bucket borrows the nearest band that has them all."""
    band = cm.rating_band(_num(elo))
    if curves is None or curves.empty or speed is None or band is None:
        return None
    sp = curves[curves["speed"] == speed]
    for b in sorted(sp["band"].unique(), key=lambda x: (abs(int(x) - band), int(x))):
        rows = sp[sp["band"] == b].sort_values("bucket")
        if len(rows) == len(DIFFICULTY_EDGES) + 1:
            return [{"bucket": int(r["bucket"]), "q25": float(r["q25"]), "q50": float(r["q50"]),
                     "q75": float(r["q75"]), "n": int(r["n"]), "band": int(b)} for r in rows.to_dict("records")]
    return None


def peers_for(baselines: pd.DataFrame | None, speed: str | None, elo) -> dict[str, dict]:
    """feature -> {mean, std} for one time control and rating band (from game_baselines output)."""
    if baselines is None or baselines.empty or speed is None:
        return {}
    band = cm.rating_band(_num(elo))
    rows = baselines[(baselines["speed"] == speed) & (baselines["band"] == band)]
    return {r["feature"]: {"mean": r["mean"], "std": r["std"]} for r in rows.to_dict("records")}


def game_view(meta: dict, moves: list[dict], features: dict[str, dict], peers: dict[str, dict],
              start_fen: str | None = None) -> dict:
    """Everything the game page shows: replayed, tagged moves and, per side, features vs peers.

    meta: white, black, white_elo, black_elo, speed, result, ...; features: side -> game features;
    peers: side -> feature -> {mean, std}.
    """
    played = tag_moves(replay(moves, start_fen))
    text = ("side", "san", "uci", "fen", "phase", "tags", "engine_best", "engine_best_san", "best_after")
    clean = [{k: m.get(k) if k in text else _num(m.get(k)) for k in MOVE_FIELDS} | {
        "ply": int(m["ply"]), "suspicious": bool(m["suspicious"]),
        "engine_match": None if m.get("engine_match") is None or _num(m.get("engine_match")) is None
        else bool(m["engine_match"]),
        "mate": int(m["mate"]) if _num(m.get("mate")) is not None else None} for m in played]
    sides = {}
    for side, name, elo in (("w", meta.get("white"), meta.get("white_elo")),
                            ("b", meta.get("black"), meta.get("black_elo"))):
        feats = features.get(side) or {}
        sides[side] = {"player": name, "elo": _num(elo),
                       "features": {k: _num(feats.get(k)) for k in list(EXPLAIN) + INFO + ["n_eval_moves"]},
                       "explain": explain_side(feats, peers.get(side) or {}),
                       "summary": summary(played, side)}
    return {"meta": meta, "start_fen": start_fen or chess.STARTING_FEN, "moves": clean, "sides": sides}


def summary(moves: list[dict], side: str) -> dict:
    """Counts a reviewer reads first: moves after the book, best moves, best in hard spots, blunders."""
    own = [m for m in moves if m.get("side") == side and "book" not in m.get("tags", [])
           and _num(m.get("accuracy")) is not None]
    hard = [m for m in own if "hard" in m["tags"] or "critical" in m["tags"]]
    known = [m for m in moves if m.get("side") == side and m.get("ply", 0) > cm.BOOK_PLIES
             and m.get("engine_match") is not None and _num(m.get("engine_match")) is not None]
    streak = longest = 0
    for m in known:
        streak = streak + 1 if m["engine_match"] else 0
        longest = max(longest, streak)
    return {"moves": len(own), "best": sum("best" in m["tags"] for m in own),
            "engine_known": len(known), "engine": sum(bool(m["engine_match"]) for m in known),
            "engine_streak": longest,
            "hard": len(hard), "hard_best": sum("best" in m["tags"] for m in hard),
            "mistakes": sum("mistake" in m["tags"] for m in own),
            "blunders": sum("blunder" in m["tags"] for m in own),
            "instant": sum("instant" in m["tags"] for m in own)}
