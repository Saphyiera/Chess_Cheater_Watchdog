"""Settings from environment variables (see .env.example). Defaults suit a local run outside Docker."""
from __future__ import annotations

import json
import os
from pathlib import Path


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


REPO_ROOT = Path(__file__).resolve().parent.parent

DATA_DIR = Path(_env("DATA_DIR", str(REPO_ROOT / "data")))
RAW_DIR = DATA_DIR / "raw"
CHUNK_DIR = DATA_DIR / "staging" / "chunks"
PLAYERS_DIR = DATA_DIR / "staging" / "players"
# the scaling benchmark (tools/benchmark.py) points these elsewhere so its runs never touch the real lake
LAKE_DIR = Path(_env("LAKE_DIR", str(DATA_DIR / "lake")))
MODELS_DIR = Path(_env("MODELS_DIR", str(DATA_DIR / "models")))
LABELS_JSONL_DIR = DATA_DIR / "labels"

MONGO_URI = _env("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB = _env("MONGO_DB", "cheater_hunter")
KAFKA_BOOTSTRAP = _env("KAFKA_BOOTSTRAP", "localhost:9094")
ES_URL = _env("ES_URL", "http://localhost:9200")

LICHESS_TOKEN = _env("LICHESS_TOKEN", "")
LICHESS_URL = _env("LICHESS_URL", "https://lichess.org")
DUMP_URL = _env("DUMP_URL", "https://database.lichess.org/standard/lichess_db_standard_rated_{month}.pgn.zst")

HASH_SALT = _env("HASH_SALT", "change-me")
STOCKFISH_PATH = _env("STOCKFISH_PATH", "stockfish")
STOCKFISH_NODES = int(_env("STOCKFISH_NODES", "10000"))
EVAL_WORKERS = int(_env("EVAL_WORKERS", "4"))

# Alert threshold: by default the one J5 stores with the model (the score of the top ALERT_RATE of
# players in the test month); setting ALERT_THRESHOLD in .env overrides it with a fixed value.
ALERT_RATE = float(_env("ALERT_RATE", "0.01"))
_ALERT_OVERRIDE = os.environ.get("ALERT_THRESHOLD") or None
DEFAULT_ALERT_THRESHOLD = 0.8


def alert_threshold() -> float:
    if _ALERT_OVERRIDE:
        return float(_ALERT_OVERRIDE)
    try:
        cur = json.loads((MODELS_DIR / "current.json").read_text())
        return float(cur["alert_threshold"])
    except (OSError, KeyError, TypeError, ValueError):
        return DEFAULT_ALERT_THRESHOLD


WATCHLIST_SIZE = int(_env("WATCHLIST_SIZE", "300"))

# Kafka topics
T_GAME_EVENTS = "games.events"
T_MOVES_LIVE = "moves.live"
T_GAMES_FINISHED = "games.finished"
T_MOVES_EVALUATED = "moves.evaluated"
T_ALERTS = "alerts"
ALL_TOPICS = [T_GAME_EVENTS, T_MOVES_LIVE, T_GAMES_FINISHED, T_MOVES_EVALUATED, T_ALERTS]

# Elasticsearch indices
IX_PLAYER_SCORES = "player-scores"
IX_GAME_SCORES_LIVE = "game-scores-live"
IX_PLAYER_SESSIONS_LIVE = "player-sessions-live"
IX_ALERTS = "alerts"
IX_STATS_DAILY = "stats-daily"
IX_MODEL_METRICS = "model-metrics"


def user_agent() -> str:
    return "chess-cheater-watchdog/0.1 (student big-data project)"


def lichess_headers(accept: str = "application/json") -> dict[str, str]:
    headers = {"User-Agent": user_agent(), "Accept": accept}
    if LICHESS_TOKEN:
        headers["Authorization"] = f"Bearer {LICHESS_TOKEN}"
    return headers
