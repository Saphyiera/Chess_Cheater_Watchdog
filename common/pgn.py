"""Fast PGN handling for Lichess dumps.

python-chess is too slow to replay ~95M games a month, and the batch layer does not need board
state: Lichess already puts `[%eval]` and `[%clk]` in the comments. So headers and moves are
parsed with regular expressions here; python-chess is used only where positions are needed
(Stockfish gap-fill and the live eval workers).
"""
from __future__ import annotations

import io
import re
from collections.abc import Iterable, Iterator

from common import chessmath as cm

HEADER_RE = re.compile(r'^\[(\w+)\s+"(.*)"\]\s*$')
# A move token, optionally followed by one {comment}. Move numbers are stripped first.
TOKEN_RE = re.compile(r"([^\s{}]+)\s*(?:\{([^}]*)\})?")
MOVE_NUMBER_RE = re.compile(r"^\d+\.(?:\.\.)?")
EVAL_RE = re.compile(r"\[%eval\s+(#?)(-?[\d.]+)\]")
CLK_RE = re.compile(r"\[%clk\s+(\d+):(\d+):(\d+(?:\.\d+)?)\]")
RESULTS = {"1-0", "0-1", "1/2-1/2", "*"}


def iter_games(lines: Iterable[str]) -> Iterator[str]:
    """Split a stream of PGN lines into one string per game (headers + movetext)."""
    buf: list[str] = []
    in_moves = False
    for line in lines:
        if line.startswith("[Event ") and in_moves:
            yield "".join(buf)
            buf = []
            in_moves = False
        if not line.startswith("[") and line.strip():
            in_moves = True
        buf.append(line)
    if buf and any(s.strip() for s in buf):
        yield "".join(buf)


def split_headers(game_text: str) -> tuple[dict[str, str], str]:
    headers: dict[str, str] = {}
    moves: list[str] = []
    for line in game_text.splitlines():
        m = HEADER_RE.match(line)
        if m:
            headers[m.group(1)] = m.group(2)
        elif line.strip():
            moves.append(line)
    return headers, " ".join(moves)


def headers_only(game_text: str) -> dict[str, str]:
    """Headers without touching the movetext (fast path for counting every game)."""
    headers: dict[str, str] = {}
    for line in game_text.split("\n"):
        if not line.startswith("["):
            if line.strip():
                break
            continue
        m = HEADER_RE.match(line)
        if m:
            headers[m.group(1)] = m.group(2)
    return headers


def is_analysed(game_text: str) -> bool:
    return "[%eval" in game_text


def is_bot_game(headers: dict[str, str]) -> bool:
    return headers.get("WhiteTitle") == "BOT" or headers.get("BlackTitle") == "BOT"


def game_id_of(headers: dict[str, str]) -> str:
    site = headers.get("Site", "")
    return site.rsplit("/", 1)[-1] if site else ""


def _to_int(x: str | None) -> int | None:
    try:
        return int(x) if x not in (None, "", "?") else None
    except ValueError:
        return None


def header_summary(headers: dict[str, str]) -> dict:
    """The fields needed to count a game per cell, without touching its moves."""
    base_s, inc_s, speed = cm.parse_time_control(headers.get("TimeControl"))
    white_elo = _to_int(headers.get("WhiteElo"))
    black_elo = _to_int(headers.get("BlackElo"))
    avg = (white_elo + black_elo) / 2 if white_elo and black_elo else None
    return {"speed": speed, "base_s": base_s, "inc_s": inc_s, "white_elo": white_elo,
            "black_elo": black_elo, "band": cm.rating_band(avg)}


def parse_movetext(movetext: str) -> list[dict]:
    """SAN, raw eval (White POV) and clock for each ply."""
    plies: list[dict] = []
    for token, comment in TOKEN_RE.findall(movetext):
        token = MOVE_NUMBER_RE.sub("", token)   # '1.' / '1...' / '1.e4' -> '' / '' / 'e4'
        if not token:
            # a bare move number; a comment right after it (rare) belongs to the previous ply
            continue
        if token in RESULTS or token.startswith("$"):
            continue
        san = token.rstrip("?!")
        eval_cp = mate = clock = None
        if comment:
            e = EVAL_RE.search(comment)
            if e:
                if e.group(1) == "#":
                    mate = int(float(e.group(2)))
                else:
                    eval_cp = float(e.group(2)) * 100.0
            c = CLK_RE.search(comment)
            if c:
                clock = int(c.group(1)) * 3600 + int(c.group(2)) * 60 + float(c.group(3))
        plies.append({"san": san, "eval_cp": eval_cp, "mate": mate, "clock_s": clock})
    return plies


def annotate_plies(plies: list[dict], base_s: int | None, inc_s: int | None) -> list[dict]:
    """Add ply, side and the derived per-move values (shared formula in chessmath.annotate_move)."""
    prev_cp = float(cm.START_EVAL_CP)
    last_clock = {"w": float(base_s) if base_s is not None else None,
                  "b": float(base_s) if base_s is not None else None}
    out = []
    for i, p in enumerate(plies, start=1):
        side = "w" if i % 2 == 1 else "b"
        cp = cm.eval_to_cp(p["eval_cp"], p["mate"])
        derived = cm.annotate_move(side, i, prev_cp, cp, p["clock_s"], last_clock[side], inc_s)
        if i <= 2:  # the first move of each side is played before the clock starts
            derived["think_s"] = None
        out.append({"ply": i, "side": side, **p, **derived})
        prev_cp = cp  # None = unknown position value: the next move gets no accuracy
        if p["clock_s"] is not None:
            last_clock[side] = p["clock_s"]
    return out


def parse_game(game_text: str, eval_source: str = "lichess") -> tuple[dict, list[dict]] | None:
    """One game -> (games row, list of moves rows). None if the game cannot be used."""
    headers, movetext = split_headers(game_text)
    gid = game_id_of(headers)
    if not gid:
        return None
    summ = header_summary(headers)
    plies = annotate_plies(parse_movetext(movetext), summ["base_s"], summ["inc_s"])
    utc = cm.parse_utc(headers.get("UTCDate"), headers.get("UTCTime"))
    has_eval = any(p["eval_cp"] is not None or p["mate"] is not None for p in plies)
    game = {
        "game_id": gid,
        "utc_ts": utc,
        "speed": summ["speed"],
        "base_s": summ["base_s"],
        "inc_s": summ["inc_s"],
        "white": headers.get("White", "").lower(),
        "black": headers.get("Black", "").lower(),
        "white_elo": summ["white_elo"],
        "black_elo": summ["black_elo"],
        "result": headers.get("Result"),
        "termination": headers.get("Termination"),
        "eco": headers.get("ECO"),
        "plies": len(plies),
        "has_eval": has_eval,
        "eval_source": eval_source if has_eval else None,
    }
    moves = [{"game_id": gid, **m} for m in plies]
    return game, moves


def read_zst_lines(fileobj) -> Iterator[str]:
    """Decompress a .zst stream on the fly and yield text lines."""
    import zstandard

    dctx = zstandard.ZstdDecompressor(max_window_size=2**31)
    reader = dctx.stream_reader(fileobj, read_size=1 << 20)
    yield from io.TextIOWrapper(reader, encoding="utf-8", errors="replace", newline="")
