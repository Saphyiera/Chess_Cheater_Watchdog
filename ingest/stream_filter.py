"""Stream filter + chunker.

Streams one monthly dump (a local .pgn.zst or straight from database.lichess.org, so a small run
never downloads the whole 29 GB file) and:
  * counts every game per time control x rating band  -> lake/coverage/month=YYYY-MM/
  * keeps analysed, non-bot games plus a small random calibration sample of unanalysed ones
  * writes them in zstd chunks cut at game boundaries  -> staging/chunks/month=YYYY-MM/part-NNNNN.pgn.zst
  * lists the players of kept games per chunk          -> staging/players/month=YYYY-MM/part-NNNNN.txt

    python -m ingest.stream_filter --month 2026-04 --max-games 2000000
"""
from __future__ import annotations

import argparse
import json
import logging
import random
import time
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

import zstandard

from common import config
from common import pgn as P

log = logging.getLogger("stream_filter")
ANALYSED_TARGET = 2000   # analysed games we want per cell; the gap drives J2 gap-fill


class ChunkWriter:
    def __init__(self, month: str, chunk_bytes: int):
        self.dir = config.CHUNK_DIR / f"month={month}"
        self.pdir = config.PLAYERS_DIR / f"month={month}"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.pdir.mkdir(parents=True, exist_ok=True)
        self.chunk_bytes = chunk_bytes
        self.part = 0
        self.size = 0
        self.fh = self.zw = None
        self.players: set[str] = set()
        self.cctx = zstandard.ZstdCompressor(level=6)

    def _open(self):
        path = self.dir / f"part-{self.part:05d}.pgn.zst.tmp"
        self.fh = open(path, "wb")
        self.zw = self.cctx.stream_writer(self.fh)
        self.size = 0

    def _close(self):
        if not self.zw:
            return
        self.zw.close()  # also closes fh
        tmp = self.dir / f"part-{self.part:05d}.pgn.zst.tmp"
        tmp.replace(self.dir / f"part-{self.part:05d}.pgn.zst")
        (self.pdir / f"part-{self.part:05d}.txt").write_text("\n".join(sorted(self.players)), encoding="utf-8")
        self.players = set()
        self.zw = self.fh = None
        self.part += 1

    def write(self, game_text: str, white: str, black: str):
        if not self.zw:
            self._open()
        data = (game_text.rstrip("\n") + "\n\n").encode("utf-8")
        self.zw.write(data)
        self.size += len(data)
        self.players.update(p for p in (white.lower(), black.lower()) if p)
        if self.size >= self.chunk_bytes:
            self._close()

    def close(self):
        self._close()


@contextmanager
def open_source(month: str, source: str | None):
    """Yields a binary stream of the .zst dump: a local file if present, otherwise HTTP."""
    local = Path(source) if source and not source.startswith("http") else config.RAW_DIR / Path(
        config.DUMP_URL.format(month=month)).name
    if local.exists():
        log.info("reading %s", local)
        with open(local, "rb") as fh:
            yield fh
        return
    import requests

    url = source if source and source.startswith("http") else config.DUMP_URL.format(month=month)
    log.info("streaming %s", url)
    with requests.get(url, stream=True, timeout=60, headers={"User-Agent": config.user_agent()}) as r:
        r.raise_for_status()
        r.raw.decode_content = False
        yield r.raw


def run(month: str, source: str | None, max_games: int | None, chunk_mb: int, calib_rate: float,
        seed: int = 42) -> dict:
    rng = random.Random(seed)
    cells: dict[tuple, dict] = defaultdict(lambda: {"games": 0, "analysed": 0, "kept": 0})
    cell_players: dict[tuple, set] = defaultdict(set)
    writer = ChunkWriter(month, chunk_mb * 1024 * 1024)
    seen = kept = analysed_n = calib_n = 0
    t0 = time.time()
    with open_source(month, source) as stream:
        for game_text in P.iter_games(P.read_zst_lines(stream)):
            seen += 1
            headers = P.headers_only(game_text)
            s = P.header_summary(headers)
            cell = (s["speed"], s["band"])
            c = cells[cell]
            c["games"] += 1
            for name, elo in ((headers.get("White", ""), s["white_elo"]), (headers.get("Black", ""), s["black_elo"])):
                if name:
                    cell_players[(s["speed"], P.cm.rating_band(elo))].add(name.lower())
            analysed = P.is_analysed(game_text)
            if analysed:
                c["analysed"] += 1
            if P.is_bot_game(headers) or s["speed"] in ("correspondence", "unknown"):
                pass
            elif analysed or rng.random() < calib_rate:
                writer.write(game_text, headers.get("White", ""), headers.get("Black", ""))
                c["kept"] += 1
                kept += 1
                analysed_n += analysed
                calib_n += not analysed
            if seen % 200_000 == 0:
                log.info("%s: %d games scanned, %d kept (%.0f games/s)", month, seen, kept, seen / (time.time() - t0))
            if max_games and seen >= max_games:
                break
    writer.close()
    write_coverage(month, cells, cell_players)
    stats = {"month": month, "games_scanned": seen, "kept": kept, "kept_analysed": analysed_n,
             "kept_calibration": calib_n, "chunks": writer.part, "seconds": round(time.time() - t0, 1),
             "complete_month": not (max_games and seen >= max_games)}
    (config.CHUNK_DIR / f"month={month}" / "_STATS.json").write_text(json.dumps(stats, indent=2))
    log.info("done: %s", stats)
    return stats


def write_coverage(month: str, cells: dict, cell_players: dict) -> None:
    import pandas as pd

    rows = []
    for (speed, band), c in cells.items():
        rows.append({"month": month, "speed": speed, "band": band, "games": c["games"],
                     "analysed": c["analysed"], "kept": c["kept"],
                     "players": len(cell_players.get((speed, band), ())),
                     "gap_to_target": max(0, ANALYSED_TARGET - c["analysed"])})
    out = config.LAKE_DIR / "coverage" / f"month={month}"
    out.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(rows).drop(columns=["month"]).sort_values(["speed", "band"])
    df.to_parquet(out / "coverage.parquet", index=False, compression="zstd")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--month", required=True, help="YYYY-MM, e.g. 2026-04")
    ap.add_argument("--source", help="local .pgn.zst path or URL (default: data/raw file, else Lichess URL)")
    ap.add_argument("--max-games", type=int, default=None, help="stop after this many games (small runs)")
    ap.add_argument("--chunk-mb", type=int, default=200, help="uncompressed MB per chunk")
    ap.add_argument("--calib-rate", type=float, default=0.002, help="share of unanalysed games kept for calibration")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    run(args.month, args.source, args.max_games, args.chunk_mb, args.calib_rate)


if __name__ == "__main__":
    main()
