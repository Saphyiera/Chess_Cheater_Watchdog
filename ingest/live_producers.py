"""Live producers: Lichess TV channels + watchlist players' games -> Kafka.

  * TV feeds (/api/tv/{channel}/feed): the featured game of each channel, move by move
  * watchlist (/api/stream/games-by-users): start/finish events of the players J6 put in MongoDB
  * move streams (/api/stream/game/{id}): up to MAX_GAME_STREAMS followed games at once
  * finished games: full PGN with clocks (/game/export/{id}) -> games.finished
  * follow requests: game ids a reviewer asked for in the review app (MongoDB follow_requests)

moves.live value: {type: start|move, game_id, source, speed, base_s, inc_s, white, black,
                   white_elo, black_elo, ply, side, uci, fen, clock_s, clock_w, clock_b, ts}
  clock_s = the mover's clock after the move; clock_w/clock_b = both clocks at that moment;
  ts = when the producer received the move (epoch seconds): the side to move's clock runs from then.

    python -m ingest.live_producers --channels blitz bullet rapid
"""
from __future__ import annotations

import argparse
import json
import logging
import threading
import time

import requests

from common import config, kafka_util, storage

log = logging.getLogger("live_producers")
START_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
MAX_GAME_STREAMS = 8
WATCHLIST_REFRESH_S = 300
FOLLOW_POLL_S = 2


class Producers:
    def __init__(self, channels: list[str], max_streams: int):
        self.channels = channels
        self.prod = kafka_util.producer()
        self.session = requests.Session()
        self.slots = threading.Semaphore(max_streams)
        self.active: set[str] = set()
        self.lock = threading.Lock()
        self.stop = threading.Event()

    # ------------------------------------------------------------ helpers
    def _stream(self, method: str, path: str, **kw):
        """Yield parsed ndjson objects from a streaming endpoint."""
        url = f"{config.LICHESS_URL}{path}"
        with self.session.request(method, url, stream=True, timeout=(10, 90),
                                  headers=config.lichess_headers("application/x-ndjson"), **kw) as r:
            if r.status_code == 429:
                log.warning("429 on %s; waiting 65 s", path)
                time.sleep(65)
                return
            r.raise_for_status()
            for line in r.iter_lines():
                if self.stop.is_set():
                    return
                if line:
                    yield json.loads(line)

    def game_meta(self, game_id: str) -> dict:
        r = self.session.get(f"{config.LICHESS_URL}/game/export/{game_id}",
                             params={"moves": "false", "clocks": "false", "evals": "false"},
                             headers=config.lichess_headers("application/json"), timeout=20)
        r.raise_for_status()
        g = r.json()
        clock = g.get("clock") or {}
        pl = g.get("players", {})
        return {"game_id": game_id, "speed": g.get("speed"), "base_s": clock.get("initial"),
                "inc_s": clock.get("increment"),
                "white": (pl.get("white", {}).get("user") or {}).get("id"),
                "black": (pl.get("black", {}).get("user") or {}).get("id"),
                "white_elo": pl.get("white", {}).get("rating"), "black_elo": pl.get("black", {}).get("rating")}

    @staticmethod
    def ply_from_fen(fen: str) -> tuple[int, str]:
        """Ply number and side of the move that produced this position."""
        parts = fen.split()
        to_move, fullmove = parts[1], int(parts[5])
        return (2 * fullmove - 1, "w") if to_move == "b" else (2 * (fullmove - 1), "b")

    def emit_start(self, meta: dict, source: str, fen: str):
        kafka_util.send(self.prod, config.T_MOVES_LIVE, meta["game_id"],
                        {"type": "start", **meta, "source": source, "fen": fen, "ts": time.time()})

    def emit_move(self, meta: dict, source: str, d: dict):
        fen, lm = d.get("fen"), d.get("lm")
        if not fen or not lm:
            return
        ply, side = self.ply_from_fen(fen)
        clock = d.get("wc") if side == "w" else d.get("bc")
        kafka_util.send(self.prod, config.T_MOVES_LIVE, meta["game_id"],
                        {"type": "move", **meta, "source": source, "ply": ply, "side": side, "uci": lm,
                         "fen": fen, "clock_s": clock, "clock_w": d.get("wc"), "clock_b": d.get("bc"),
                         "ts": time.time()})

    def emit_finished(self, game_id: str, source: str):
        try:
            r = self.session.get(f"{config.LICHESS_URL}/game/export/{game_id}",
                                 params={"clocks": "true", "evals": "false"},
                                 headers=config.lichess_headers("application/x-chess-pgn"), timeout=20)
            r.raise_for_status()
            kafka_util.send(self.prod, config.T_GAMES_FINISHED, game_id,
                            {"game_id": game_id, "source": source, "pgn": r.text, "ts": time.time()})
        except requests.RequestException as exc:
            log.warning("could not export %s: %s", game_id, exc)

    # ------------------------------------------------------------ TV
    def tv_loop(self, channel: str):
        while not self.stop.is_set():
            meta = None
            try:
                for msg in self._stream("GET", f"/api/tv/{channel}/feed"):
                    if msg.get("t") == "featured":
                        if meta:
                            self.emit_finished(meta["game_id"], "tv")
                        gid = msg["d"]["id"]
                        meta = self.game_meta(gid)
                        log.info("TV %s: now featuring %s", channel, gid)
                        self.emit_start(meta, "tv", msg["d"]["fen"])
                    elif msg.get("t") == "fen" and meta:
                        self.emit_move(meta, "tv", msg["d"])
            except (requests.RequestException, ValueError) as exc:
                log.warning("TV %s stream error: %s", channel, exc)
            time.sleep(5)

    # ------------------------------------------------------------ watchlist
    def watchlist_ids(self) -> list[str]:
        db = storage.try_mongo_db()
        if db is None:
            return []
        return [d["_id"] for d in db[config.C_WATCHLIST].find({}, {"_id": 1}).sort("score", -1).limit(300)]

    def watchlist_loop(self):
        while not self.stop.is_set():
            ids = self.watchlist_ids()
            if not ids:
                log.info("watchlist empty; checking again in %d s", WATCHLIST_REFRESH_S)
                self.stop.wait(WATCHLIST_REFRESH_S)
                continue
            log.info("following %d watchlist players", len(ids))
            started = time.time()
            try:
                for ev in self._stream("POST", "/api/stream/games-by-users", data=",".join(ids),
                                       params={"withCurrentGames": "true"}):
                    gid = ev.get("id")
                    status = ev.get("statusName") or ev.get("status")
                    kafka_util.send(self.prod, config.T_GAME_EVENTS, gid or "none", ev)
                    if gid and status in ("started", "created", 20, 10):
                        self.start_game_stream(gid)
                    if time.time() - started > WATCHLIST_REFRESH_S:
                        break  # reconnect with a refreshed watchlist
            except (requests.RequestException, ValueError) as exc:
                log.warning("watchlist stream error: %s", exc)
                time.sleep(10)

    def start_game_stream(self, game_id: str, source: str = "watchlist") -> str:
        """Follow one game's moves; returns following, already or busy (no free slot)."""
        with self.lock:
            if game_id in self.active:
                return "already"
            if not self.slots.acquire(blocking=False):
                log.info("all %d move-stream slots busy; skipping %s", MAX_GAME_STREAMS, game_id)
                return "busy"
            self.active.add(game_id)
        threading.Thread(target=self.game_loop, args=(game_id, source), daemon=True).start()
        return "following"

    # ------------------------------------------------------------ requests from the review app
    def follow_loop(self):
        db = None
        while not self.stop.is_set():
            if db is None:
                db = storage.try_mongo_db()
            if db is not None:
                try:
                    for req in db.follow_requests.find({"status": "pending"}).limit(10):
                        status = self.start_game_stream(req["_id"], "request")
                        db.follow_requests.update_one({"_id": req["_id"]},
                                                      {"$set": {"status": status, "handled_at": time.time()}})
                        log.info("follow request %s: %s", req["_id"], status)
                except Exception as exc:  # noqa: BLE001 - keep polling
                    log.warning("follow requests: %s", str(exc)[:120])
                    db = None
            self.stop.wait(FOLLOW_POLL_S)

    def game_loop(self, game_id: str, source: str = "watchlist"):
        try:
            meta = self.game_meta(game_id)
            first = True
            for msg in self._stream("GET", f"/api/stream/game/{game_id}"):
                if first:
                    # the info message has no position; the stream then replays from the start
                    init = msg.get("initialFen")
                    self.emit_start(meta, source, START_FEN if init in (None, "", "startpos") else init)
                    first = False
                    continue
                self.emit_move(meta, source, msg)
            self.emit_finished(game_id, source)
        except (requests.RequestException, ValueError) as exc:
            log.warning("game %s stream error: %s", game_id, exc)
        finally:
            with self.lock:
                self.active.discard(game_id)
            self.slots.release()

    def run(self):
        kafka_util.ensure_topics()
        threads = [threading.Thread(target=self.tv_loop, args=(c,), daemon=True) for c in self.channels]
        threads.append(threading.Thread(target=self.watchlist_loop, daemon=True))
        threads.append(threading.Thread(target=self.follow_loop, daemon=True))
        for t in threads:
            t.start()
        try:
            while True:
                time.sleep(30)
                self.prod.flush(5)
                log.info("alive: %d followed games", len(self.active))
        except KeyboardInterrupt:
            self.stop.set()
            self.prod.flush(10)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--channels", nargs="*", default=["blitz", "bullet", "rapid"])
    ap.add_argument("--max-streams", type=int, default=MAX_GAME_STREAMS)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(threadName)s %(message)s")
    Producers(args.channels, args.max_streams).run()


if __name__ == "__main__":
    main()
