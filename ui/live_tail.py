"""In-memory view of the raw live feed (moves.live, games.finished) for the review app.

The eval workers and the streaming job add Stockfish evals and risk scores a few seconds later
(MongoDB live_games); this tail lets the boards move as soon as Lichess sends a move.
On start it rewinds LOOKBACK_S so games already in progress have their earlier moves.
Each game has a version number that goes up with every event, so the live stream can wait for a
change in the games it shows instead of polling.
"""
from __future__ import annotations

import copy
import json
import logging
import threading
import time

from common import config

log = logging.getLogger("ui.live_tail")
LOOKBACK_S = 3 * 3600
IDLE_DROP_S = 3 * 3600


class LiveTail:
    def __init__(self):
        self.games: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)   # notified on every event
        self.ok = False          # connected to Kafka
        self.error: str | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, name="live-tail", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------ reading
    def snapshot(self, game_id: str) -> dict | None:
        with self.lock:
            g = self.games.get(game_id)
            return copy.deepcopy(g) if g else None

    def summaries(self) -> list[dict]:
        with self.lock:
            out = []
            for gid, g in self.games.items():
                last = g["moves"][max(g["moves"])] if g["moves"] else None
                out.append({"game_id": gid, **g["meta"], "start_fen": g.get("start_fen"),
                            "ply": last["ply"] if last else 0, "fen": last["fen"] if last else g.get("start_fen"),
                            "last_uci": last.get("uci") if last else None, "finished": g.get("finished", False),
                            "last_ts": g["last_ts"]})
            return out

    def versions(self, ids: list[str]) -> tuple[int, ...]:
        with self.lock:
            return self._versions(ids)

    def _versions(self, ids: list[str]) -> tuple[int, ...]:
        return tuple(self.games.get(i, {}).get("ver", 0) for i in ids)

    def wait_change(self, ids: list[str], seen: tuple[int, ...] | None, timeout: float) -> tuple[int, ...]:
        """Block until one of these games changes (or timeout); returns their versions."""
        with self.changed:
            if seen is not None:
                self.changed.wait_for(lambda: self._versions(ids) != seen, timeout)
            return self._versions(ids)

    # ------------------------------------------------------------ consuming
    def _consumer(self):
        from confluent_kafka import OFFSET_END, Consumer, TopicPartition

        c = Consumer({"bootstrap.servers": config.KAFKA_BOOTSTRAP, "group.id": "review-ui",
                      "enable.auto.commit": False, "auto.offset.reset": "latest"})
        since = int((time.time() - LOOKBACK_S) * 1000)
        parts = []
        for topic in (config.T_MOVES_LIVE, config.T_GAMES_FINISHED):
            md = c.list_topics(topic, timeout=10).topics.get(topic)
            if md is None or md.error is not None:
                continue
            parts += [TopicPartition(topic, p, since) for p in md.partitions]
        offsets = c.offsets_for_times(parts, timeout=10) if parts else []
        for tp in offsets:
            if tp.offset < 0:
                tp.offset = OFFSET_END
        c.assign(offsets)
        return c

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                c = self._consumer()
                self.ok, self.error = True, None
                log.warning("live tail connected to %s", config.KAFKA_BOOTSTRAP)
                last_prune = time.time()
                while not self._stop.is_set():
                    # short timeout: consume() waits for a full batch until then, and moves should show at once
                    for msg in c.consume(num_messages=500, timeout=0.1):
                        if msg.error():
                            continue
                        self._apply(msg.topic(), json.loads(msg.value()))
                    if time.time() - last_prune > 60:
                        self._prune()
                        last_prune = time.time()
                c.close()
            except Exception as exc:  # noqa: BLE001 - Kafka down (batch-only mode): retry quietly
                self.ok, self.error = False, str(exc)[:200]
                log.warning("live tail unavailable: %s", self.error)
                self._stop.wait(15)

    def _apply(self, topic: str, m: dict) -> None:
        gid = m.get("game_id")
        if not gid:
            return
        with self.lock:
            g = self.games.get(gid)
            if topic == config.T_GAMES_FINISHED:
                if g:
                    g["finished"] = True
                    g["last_ts"] = m.get("ts") or time.time()
                    g["ver"] = g.get("ver", 0) + 1
                    self.changed.notify_all()
                return
            if g is None:
                g = self.games[gid] = {"meta": {}, "moves": {}, "start_fen": None, "last_ts": 0.0, "ver": 0}
            g["meta"] = {k: m.get(k) for k in ("source", "speed", "base_s", "inc_s", "white", "black",
                                                 "white_elo", "black_elo")}
            g["last_ts"] = m.get("ts") or time.time()
            if m.get("type") == "start":
                g["start_fen"] = m.get("fen")
            elif m.get("type") == "move" and m.get("ply"):
                g["moves"][m["ply"]] = {k: m.get(k) for k in ("ply", "side", "uci", "fen", "clock_s", "clock_w",
                                                               "clock_b", "ts")}
            g["ver"] = g.get("ver", 0) + 1
            self.changed.notify_all()

    def _prune(self) -> None:
        cutoff = time.time() - IDLE_DROP_S
        with self.lock:
            for gid in [g for g, v in self.games.items() if v["last_ts"] < cutoff]:
                self.games.pop(gid, None)
