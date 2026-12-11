"""Stockfish access: one engine process per Python worker, Threads=1, fixed node budget.

A fixed node limit (not a time limit) makes evaluations reproducible and independent of load.
"""
from __future__ import annotations

import atexit
import threading

import chess
import chess.engine

from common import config

_local = threading.local()
_all: list[chess.engine.SimpleEngine] = []
_lock = threading.Lock()


def get_engine() -> chess.engine.SimpleEngine:
    eng = getattr(_local, "engine", None)
    if eng is None:
        eng = chess.engine.SimpleEngine.popen_uci(config.STOCKFISH_PATH)
        eng.configure({"Threads": 1, "Hash": 32})
        _local.engine = eng
        with _lock:
            _all.append(eng)
    return eng


def close_all() -> None:
    """Quit every engine. Must run before interpreter shutdown: python-chess keeps a non-daemon
    thread per engine, and Python joins those threads *before* plain atexit handlers run."""
    with _lock:
        engines, _all[:] = list(_all), []
    for eng in engines:
        try:
            eng.quit()
        except Exception:  # noqa: BLE001
            pass


# threading._register_atexit hooks run before non-daemon threads are joined (Python 3.9+)
_register = getattr(threading, "_register_atexit", None)
if _register is not None:
    _register(close_all)
else:
    atexit.register(close_all)


def evaluate(board: chess.Board, nodes: int | None = None) -> tuple[float | None, int | None]:
    """(centipawns, mate) from White's point of view. Game-over positions get a fixed value:
    checkmate = mate in 1 for the side that delivered it, other endings (stalemate...) = 0.00."""
    if board.is_checkmate():
        return None, (1 if board.turn == chess.BLACK else -1)
    if board.is_game_over():
        return 0.0, None
    info = get_engine().analyse(board, chess.engine.Limit(nodes=nodes or config.STOCKFISH_NODES))
    score = info["score"].white()
    if score.is_mate():
        return None, score.mate()
    return float(score.score()), None
