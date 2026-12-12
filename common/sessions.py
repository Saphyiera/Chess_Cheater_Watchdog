"""Player sessions for the speed layer: one player's live games in one time control, scored together.

One live game is weak evidence, while the batch model learnt from a player's games over a month (in
this small version, the handful of games each player has in the first hours of a month). So the
streaming job keeps, per player and time control, the evaluated moves of the live games it watched
(Spark state, applyInPandasWithState in streaming/s1_live_scoring.py) until the player has been idle
for SESSION_GAP_S, and scores the session with the same feature definitions and model as a batch
player. A run of engine-like games raises a player alert that a single game cannot.

Pure Python and pandas: the Spark wrapper only moves the session in and out of the state store.
"""
from __future__ import annotations

import json
import math

import pandas as pd

from common import features as F

SESSION_GAP_S = 30 * 60      # a player idle this long has left: the session closes
MAX_GAMES = 10               # the most recent games kept per session
MIN_GAMES_FOR_ALERT = 2      # a single game is what the per-game score is for
MIN_MOVES_FOR_ALERT = 30     # evaluated moves after the book, over the session's games
MOVE_KEYS = ["accuracy", "cp_loss", "win_pct", "win_drop", "think_s", "clock_s", "phase"]
GAME_KEYS = ["elo", "opp_elo", "base_s"]
# the features kept with each session for the review app (the full vector is recomputed each update)
SHOWN = ["acc_mean", "acpl", "pct_best", "pct_blunder", "acc_balanced", "think_mean", "think_cv",
         "think_diff_corr", "instant_critical", "score_mean", "perf_minus_exp", "elo_mean"]


def _val(x):
    """A JSON-safe scalar: strings stay, numbers become float, NaN and junk become None."""
    if x is None or isinstance(x, str):
        return x
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


def new_session(player: str, speed: str) -> dict:
    return {"id": None, "player": player, "speed": speed, "games": {}, "first_ts": None, "last_ts": None}


def add_events(session: dict, events: pd.DataFrame, max_games: int = MAX_GAMES) -> dict:
    """Fold one player's new events into the session (in place) and return it.

    events: moves.evaluated rows for this player with type ("move" or "end"), game_id, pside (the
    player's colour), ply, ts, result, GAME_KEYS and MOVE_KEYS. A "move" row is one of the player's
    own moves; an "end" row only carries the result. Replayed events overwrite the same ply.
    """
    games = session["games"]
    for r in events.sort_values("ts", kind="stable").to_dict("records"):
        gid, ts = r.get("game_id"), _val(r.get("ts"))
        if not gid or ts is None:
            continue
        g = games.get(gid)
        if g is None:
            g = games[gid] = {"side": r.get("pside"), "elo": None, "opp_elo": None, "base_s": None,
                              "result": None, "start_ts": ts, "last_ts": ts, "moves": {}}
        for k in GAME_KEYS:
            if _val(r.get(k)) is not None:
                g[k] = _val(r[k])
        if r.get("type") == "end":
            g["result"] = r.get("result") or g["result"]
        elif _val(r.get("ply")) is not None:
            g["moves"][str(int(r["ply"]))] = [_val(r.get(k)) for k in MOVE_KEYS]
        g["start_ts"], g["last_ts"] = min(g["start_ts"], ts), max(g["last_ts"], ts)
        session["last_ts"] = ts if session["last_ts"] is None else max(session["last_ts"], ts)
    if len(games) > max_games:
        for gid in sorted(games, key=lambda k: games[k]["start_ts"])[: len(games) - max_games]:
            del games[gid]
    if games:
        session["first_ts"] = min(g["start_ts"] for g in games.values())
        if session["id"] is None:   # fixed for the session's life, even when old games are dropped
            session["id"] = f"{session['player']}|{session['speed']}|{int(session['first_ts'])}"
    return session


def session_moves(session: dict) -> pd.DataFrame:
    """The session as moves rows for features.game_features_frame: one row per move of the player."""
    month = pd.Timestamp(session["last_ts"], unit="s", tz="UTC").strftime("%Y-%m") if session["last_ts"] else None
    rows = []
    for gid, g in session["games"].items():
        utc = pd.Timestamp(g["start_ts"], unit="s", tz="UTC")
        for ply, vals in g["moves"].items():
            rows.append({"game_id": gid, "side": g["side"], "ply": int(ply), **dict(zip(MOVE_KEYS, vals, strict=True)),
                         "player": session["player"], "speed": session["speed"], "utc_ts": utc, "month": month,
                         "elo": g["elo"], "opp_elo": g["opp_elo"], "result": g["result"], "base_s": g["base_s"]})
    return pd.DataFrame(rows)


def session_features(session: dict) -> tuple[dict | None, list[dict]]:
    """Player-level features of the whole session (as a batch player-month) and a summary per game."""
    moves = session_moves(session)
    if moves.empty:
        return None, []
    gf = F.game_features_frame(moves)
    row = F.player_features_frame(gf).iloc[0].to_dict()
    feats = {k: (v if k in F.PLAYER_KEY_COLS else _val(v)) for k, v in row.items()}
    feats["band"] = int(feats["band"]) if feats.get("band") is not None else None
    games = sorted(({"game_id": r["game_id"], "side": r["side"], "n_eval_moves": int(r["n_eval_moves"]),
                     "acc_mean": _val(r["acc_mean"]), "pct_best": _val(r["pct_best"]), "score": _val(r["score"]),
                     "result": session["games"][r["game_id"]]["result"],
                     "start_ts": session["games"][r["game_id"]]["start_ts"]} for r in gf.to_dict("records")),
                   key=lambda x: x["start_ts"])
    return feats, games


def summary_row(session: dict, closed: bool) -> dict:
    """What the stateful step emits for a session: one row of the Spark output schema (OUTPUT_DDL)."""
    feats, games = session_features(session)
    return {"session_id": session["id"], "player": session["player"], "speed": session["speed"],
            "n_games": len(games), "n_eval_moves": sum(g["n_eval_moves"] for g in games),
            "first_ts": session["first_ts"], "last_ts": session["last_ts"], "closed": closed,
            "features": json.dumps(feats) if feats else None, "games": json.dumps(games)}


OUTPUT_DDL = ("session_id string, player string, speed string, n_games int, n_eval_moves int, "
              "first_ts double, last_ts double, closed boolean, features string, games string")
STATE_DDL = "session string"


def should_alert(risk: float | None, threshold: float, n_games: int, n_eval_moves: int, already: bool) -> bool:
    """A player alert: the session scores above the model's threshold over at least two games."""
    return (not already and risk is not None and risk >= threshold and n_games >= MIN_GAMES_FOR_ALERT
            and n_eval_moves >= MIN_MOVES_FOR_ALERT)
