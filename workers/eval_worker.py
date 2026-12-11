"""Stockfish eval workers: moves.live + games.finished -> moves.evaluated.

A pool of EVAL_WORKERS threads, each with its own Stockfish process (Threads=1, fixed node budget).
Messages of one game are always handled in order by one thread; offsets are committed only after
a whole poll batch is evaluated and produced.

Per move we add the eval and the same derived values the batch layer computes
(common.chessmath.annotate_move): win chance, accuracy, centipawn loss, think time.
When a game ends we emit {type: end}; a finished game we never saw live is evaluated from its PGN.

    python -m workers.eval_worker
"""
from __future__ import annotations

import json
import logging
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import chess

from common import chessmath as cm
from common import config, engine, kafka_util
from common import pgn as P

log = logging.getLogger("eval_worker")
STATE_TTL_S = 3 * 3600
META_KEYS = ("game_id", "source", "speed", "base_s", "inc_s", "white", "black", "white_elo", "black_elo")


class GameState:
    def __init__(self, meta: dict):
        self.meta = {k: meta.get(k) for k in META_KEYS}
        self.prev_cp: float | None = None
        base = meta.get("base_s")
        self.last_clock = {"w": base, "b": base}
        self.last_ply = 0
        self.seen = time.time()


def evaluate_fen(fen: str) -> tuple[float | None, int | None]:
    return engine.evaluate(chess.Board(fen))


def move_event(st: GameState, ply: int, side: str, uci: str | None, cp_raw, mate, clock, ts,
               fen: str | None = None) -> dict:
    cp = cm.eval_to_cp(cp_raw, mate)
    d = cm.annotate_move(side, ply, st.prev_cp, cp, clock, st.last_clock[side], st.meta.get("inc_s"))
    if ply <= 2:
        d["think_s"] = None
    st.prev_cp = cp
    if clock is not None:
        st.last_clock[side] = clock
    st.last_ply = ply
    st.seen = time.time()
    return {"type": "move", **st.meta, "ply": ply, "side": side, "uci": uci, "fen": fen, "eval_cp": cp_raw,
            "mate": mate, "clock_s": clock, **d, "ts": ts}


class Worker:
    def __init__(self, n_threads: int):
        self.states: OrderedDict[str, GameState] = OrderedDict()
        self.pool = ThreadPoolExecutor(max_workers=n_threads, thread_name_prefix="sf")
        self.prod = kafka_util.producer()
        self.cons = kafka_util.consumer("eval-workers", [config.T_MOVES_LIVE, config.T_GAMES_FINISHED])

    def handle_game(self, game_id: str, msgs: list[tuple[str, dict]]) -> list[dict]:
        out = []
        for topic, m in msgs:
            if topic == config.T_GAMES_FINISHED:
                out += self.finish(game_id, m)
                continue
            st = self.states.get(game_id)
            if m.get("type") == "start":
                st = GameState(m)
                cp_raw, mate = evaluate_fen(m["fen"])
                st.prev_cp = cm.eval_to_cp(cp_raw, mate)
                st.last_ply, _ = _ply_from_fen(m["fen"])   # 0 for the starting position
                self.states[game_id] = st
                continue
            if st is None:  # joined mid-stream without a start event
                st = GameState(m)
                self.states[game_id] = st
            if m["ply"] <= st.last_ply:
                continue  # replayed or duplicate position
            cp_raw, mate = evaluate_fen(m["fen"])
            out.append(move_event(st, m["ply"], m["side"], m.get("uci"), cp_raw, mate, m.get("clock_s"), m["ts"],
                                  m["fen"]))
        return out

    def finish(self, game_id: str, m: dict) -> list[dict]:
        headers, movetext = P.split_headers(m["pgn"])
        result = headers.get("Result")
        st = self.states.pop(game_id, None)
        out = []
        if st is None:  # never seen live: evaluate the whole game from its PGN
            summ = P.header_summary(headers)
            st = GameState({"game_id": game_id, "source": m.get("source"), **summ,
                            "white": headers.get("White", "").lower(), "black": headers.get("Black", "").lower()})
            st.prev_cp = float(cm.START_EVAL_CP)
            board = chess.Board()
            for i, p in enumerate(P.parse_movetext(movetext), start=1):
                try:
                    mv = board.push_san(p["san"])
                except ValueError:
                    break
                cp_raw, mate = engine.evaluate(board)
                out.append(move_event(st, i, "w" if i % 2 else "b", mv.uci(), cp_raw, mate, p["clock_s"], m["ts"],
                                      board.fen()))
        out.append({"type": "end", **st.meta, "ply": st.last_ply, "result": result, "ts": m["ts"]})
        return out

    def run(self):
        kafka_util.ensure_topics()
        log.info("eval workers up: %d Stockfish threads, %d nodes per move", self.pool._max_workers,
                 config.STOCKFISH_NODES)
        while True:
            batch = self.cons.consume(num_messages=200, timeout=1.0)
            if not batch:
                self.expire()
                continue
            by_game: OrderedDict[str, list] = OrderedDict()
            for msg in batch:
                if msg.error():
                    log.warning("kafka error: %s", msg.error())
                    continue
                gid = msg.key().decode() if msg.key() else "none"
                by_game.setdefault(gid, []).append((msg.topic(), json.loads(msg.value())))
            futures = {gid: self.pool.submit(self.handle_game, gid, msgs) for gid, msgs in by_game.items()}
            n = 0
            for gid, fut in futures.items():
                try:
                    for ev in fut.result():
                        kafka_util.send(self.prod, config.T_MOVES_EVALUATED, gid, ev)
                        n += 1
                except Exception:  # noqa: BLE001 - one bad game must not stop the worker
                    log.exception("game %s failed", gid)
            self.prod.flush(10)
            self.cons.commit(asynchronous=False)
            if n:
                oldest = min(m.get("ts") or time.time() for msgs in by_game.values() for _, m in msgs)
                lag = time.time() - oldest
                log.info("%d games, %d events evaluated (oldest input %.1f s ago)", len(by_game), n, lag)

    def expire(self):
        now = time.time()
        for gid in [g for g, s in self.states.items() if now - s.seen > STATE_TTL_S]:
            self.states.pop(gid, None)


def _ply_from_fen(fen: str) -> tuple[int, str]:
    parts = fen.split()
    to_move, fullmove = parts[1], int(parts[5])
    return (2 * fullmove - 1, "w") if to_move == "b" else (2 * (fullmove - 1), "b")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(threadName)s %(message)s")
    Worker(config.EVAL_WORKERS).run()


if __name__ == "__main__":
    main()
