"""Chess formulas shared by every layer.

Win chance and move accuracy follow Lichess's published formulas (https://lichess.org/page/accuracy).
All evaluations are centipawns from White's point of view unless a name says otherwise.
"""
from __future__ import annotations

import math
from datetime import datetime

CP_CAP = 1000            # Lichess caps evaluations at +-10 pawns for win chances
START_EVAL_CP = 15        # evaluation of the starting position, used before move 1
OPENING_PLIES = 20        # plies 1..20 count as opening
ENDGAME_PLY = 60          # plies past 60 count as endgame (a ply-based approximation)
BOOK_PLIES = 10           # first 5 moves each are mostly theory: left out of quality features

SPEEDS = ["ultraBullet", "bullet", "blitz", "rapid", "classical", "correspondence"]


def parse_time_control(tc: str | None) -> tuple[int | None, int | None, str]:
    """'180+2' -> (180, 2, 'blitz'). Lichess speed = base + 40 * increment."""
    if not tc or tc == "-":
        return None, None, "correspondence"
    try:
        base_s, inc_s = (int(x) for x in tc.split("+", 1))
    except ValueError:
        return None, None, "unknown"
    total = base_s + 40 * inc_s
    if total < 30:
        speed = "ultraBullet"
    elif total < 180:
        speed = "bullet"
    elif total < 480:
        speed = "blitz"
    elif total < 1500:
        speed = "rapid"
    else:
        speed = "classical"
    return base_s, inc_s, speed


def rating_band(elo: float | int | None, width: int = 200) -> int | None:
    """Lower edge of the 200-point band, clamped to 600..2800."""
    if elo is None or (isinstance(elo, float) and math.isnan(elo)):
        return None
    band = int(elo // width) * width
    return max(600, min(2800, band))


def eval_to_cp(eval_cp: float | None, mate: int | None) -> float | None:
    """One number per position: mates become +-CP_CAP, everything is clamped to +-CP_CAP."""
    if mate is not None:
        if mate == 0:
            return None
        return float(CP_CAP if mate > 0 else -CP_CAP)
    if eval_cp is None:
        return None
    return float(max(-CP_CAP, min(CP_CAP, eval_cp)))


def win_pct(cp_white: float) -> float:
    """Win chance (0..100) for White."""
    return 50.0 + 50.0 * (2.0 / (1.0 + math.exp(-0.00368208 * cp_white)) - 1.0)


def move_accuracy(win_before: float, win_after: float) -> float:
    """Accuracy (0..100) of one move from the mover's win chance before and after it."""
    diff = max(0.0, win_before - win_after)
    raw = 103.1668100711649 * math.exp(-0.04354415386753951 * diff) - 3.166924740191411
    return max(0.0, min(100.0, raw + 1.0))


def phase_of(ply: int) -> str:
    if ply <= OPENING_PLIES:
        return "opening"
    if ply > ENDGAME_PLY:
        return "endgame"
    return "middlegame"


def expected_score(elo: float, opp_elo: float) -> float:
    return 1.0 / (1.0 + 10 ** ((opp_elo - elo) / 400.0))


def result_score(result: str | None, side: str) -> float | None:
    if result == "1-0":
        return 1.0 if side == "w" else 0.0
    if result == "0-1":
        return 0.0 if side == "w" else 1.0
    if result == "1/2-1/2":
        return 0.5
    return None


def annotate_move(
    side: str,
    ply: int,
    prev_cp_white: float | None,
    cp_white: float | None,
    clock_s: float | None,
    prev_own_clock_s: float | None,
    inc_s: int | None,
) -> dict:
    """Derived per-move values: think time, mover's win chance, accuracy, centipawn loss, phase.

    prev_cp_white is the evaluation before the move (after the opponent's last move).
    Used by J1 (Lichess evals), J2 and the eval workers (our evals) so both give identical numbers.
    """
    out = {"think_s": None, "win_pct": None, "win_drop": None, "accuracy": None, "cp_loss": None,
           "phase": phase_of(ply)}
    if clock_s is not None and prev_own_clock_s is not None:
        out["think_s"] = max(0.0, prev_own_clock_s - clock_s + (inc_s or 0))
    if cp_white is not None and prev_cp_white is not None:
        sign = 1.0 if side == "w" else -1.0
        before = win_pct(sign * prev_cp_white)
        after = win_pct(sign * cp_white)
        out["win_pct"] = after
        out["win_drop"] = max(0.0, before - after)
        out["accuracy"] = move_accuracy(before, after)
        out["cp_loss"] = max(0.0, sign * (prev_cp_white - cp_white))
    return out


def parse_utc(date: str | None, time: str | None) -> datetime | None:
    if not date or "?" in date:
        return None
    try:
        return datetime.strptime(f"{date} {time or '00:00:00'}", "%Y.%m.%d %H:%M:%S")
    except ValueError:
        return None
