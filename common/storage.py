"""Small helpers for MongoDB, Elasticsearch, label files and player hashing."""
from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterable
from pathlib import Path

from common import config

log = logging.getLogger(__name__)


def player_hash(name: str) -> str:
    """Public dashboards show a salted hash, never the username."""
    return hashlib.sha256((config.HASH_SALT + name.lower()).encode()).hexdigest()[:16]


# ---------------------------------------------------------------- MongoDB

def mongo_db(timeout_ms: int = 3000):
    from pymongo import MongoClient

    client = MongoClient(config.MONGO_URI, serverSelectionTimeoutMS=timeout_ms, tz_aware=True)
    client.admin.command("ping")
    return client[config.MONGO_DB]


def try_mongo_db():
    try:
        return mongo_db()
    except Exception as exc:  # noqa: BLE001 - any connection failure means "not available"
        log.warning("MongoDB not reachable at %s (%s)", config.MONGO_URI, str(exc)[:80])
        return None


def ensure_mongo_indexes(db) -> None:
    db.labels.create_index("checked_at")
    db[config.C_WATCHLIST].create_index("score")
    db.player_profiles.create_index([("player", 1), ("speed", 1)], unique=True)
    db[config.C_LIVE_GAMES].create_index("updated_at", expireAfterSeconds=6 * 3600)
    db[config.C_LIVE_PLAYERS].create_index("updated_at", expireAfterSeconds=24 * 3600)
    db[config.C_LIVE_PLAYERS].create_index([("player", 1), ("last_ts", -1)])


# ---------------------------------------------------------------- labels

def iter_label_files() -> Iterable[dict]:
    """Labels the crawler appended to data/labels/*.jsonl (always written, even with MongoDB up)."""
    for path in sorted(Path(config.LABELS_JSONL_DIR).glob("*.jsonl")):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    yield json.loads(line)


def load_labels_pandas():
    """One row per player: player, tos_violation, disabled, created_at, label.

    label = 1 for tosViolation, 0 for a clean open account, None for disabled-only accounts
    (closed for unknown reasons: left out of training). tosViolation covers any ToS breach,
    not only engine use, so labels are noisy.
    """
    import pandas as pd

    db = try_mongo_db()
    if db is not None and db.labels.estimated_document_count() > 0:
        rows = list(db.labels.find({}, {"_id": 1, "tos_violation": 1, "disabled": 1, "created_at": 1}))
        df = pd.DataFrame(rows).rename(columns={"_id": "player"})
    else:
        latest: dict[str, dict] = {}
        for rec in iter_label_files():
            latest[rec["_id"]] = rec
        df = pd.DataFrame(list(latest.values())).rename(columns={"_id": "player"})
    if df.empty:
        return pd.DataFrame({"player": pd.Series(dtype=str), "tos_violation": pd.Series(dtype=bool),
                             "disabled": pd.Series(dtype=bool), "created_at": pd.Series(dtype="datetime64[ns, UTC]"),
                             "label": pd.Series(dtype=float)})
    for col in ("tos_violation", "disabled"):
        df[col] = df.get(col, False).fillna(False).astype(bool)
    df["label"] = float("nan")                      # float: 1.0 flagged, 0.0 clean, NaN left out
    df.loc[df["tos_violation"], "label"] = 1.0
    df.loc[~df["tos_violation"] & ~df["disabled"], "label"] = 0.0
    df["created_at"] = pd.to_datetime(df.get("created_at"), errors="coerce", utc=True)
    return df[["player", "tos_violation", "disabled", "created_at", "label"]]


# ---------------------------------------------------------------- Elasticsearch

def es_client():
    from elasticsearch import Elasticsearch

    return Elasticsearch(config.ES_URL, request_timeout=30)


INDEX_MAPPINGS = {
    config.IX_PLAYER_SCORES: {
        "player_hash": "keyword", "speed": "keyword", "band": "integer", "month": "keyword",
        "risk_score": "float", "zscore": "float", "label": "integer", "flagged": "boolean",
        "reasons": "keyword", "model_version": "keyword", "acc_mean": "float", "think_cv": "float",
        "n_games": "integer", "scored_at": "date",
    },
    config.IX_GAME_SCORES_LIVE: {
        "game_id": "keyword", "player_hash": "keyword", "side": "keyword", "speed": "keyword",
        "ply": "integer", "risk_score": "float", "acc_mean": "float", "reasons": "keyword",
        "model_version": "keyword", "ts": "date", "url": "keyword", "latency_s": "float",
        "source": "keyword", "ended": "boolean",
    },
    config.IX_PLAYER_SESSIONS_LIVE: {
        "player_hash": "keyword", "speed": "keyword", "n_games": "integer", "n_eval_moves": "integer",
        "risk_score": "float", "reasons": "keyword", "ts": "date", "closed": "boolean", "alerted": "boolean",
        "model_version": "keyword",
    },
    config.IX_ALERTS: {
        "kind": "keyword", "game_id": "keyword", "player_hash": "keyword", "speed": "keyword", "risk_score": "float",
        "reasons": "keyword", "ts": "date", "url": "keyword", "n_games": "integer", "n_eval_moves": "integer",
    },
    config.IX_STATS_DAILY: {
        "kind": "keyword", "speed": "keyword", "band": "integer", "hour": "integer",
        "weekday": "integer", "ply_bucket": "integer", "group": "keyword", "players": "integer",
        "flagged": "integer", "flag_rate": "float", "acc_mean": "float", "games": "integer",
        "month": "keyword", "date": "date",
    },
    config.IX_MODEL_METRICS: {
        "run_id": "keyword", "model": "keyword", "kind": "keyword", "pr_auc": "float",
        "precision_at_100": "float", "recall_at_1pct_fpr": "float", "precision": "float",
        "recall": "float", "feature": "keyword", "importance": "float", "is_current": "boolean",
        "is_latest_run": "boolean",
        "ts": "date",
    },
}


def ensure_es_indices(es=None) -> None:
    es = es or es_client()
    for index, fields in INDEX_MAPPINGS.items():
        props = {k: {"type": v} for k, v in fields.items()}
        if not es.indices.exists(index=index):
            es.indices.create(index=index, mappings={"properties": props},
                              settings={"number_of_shards": 1, "number_of_replicas": 0})
            continue
        try:   # an index from an older version: add the fields it lacks (existing ones cannot change)
            have = es.indices.get_mapping(index=index)[index]["mappings"].get("properties", {})
            new = {k: v for k, v in props.items() if k not in have}
            if new:
                es.indices.put_mapping(index=index, properties=new)
        except Exception as exc:  # noqa: BLE001 - keep going: dynamic mapping still takes the documents
            log.warning("%s: could not add fields to the mapping: %s", index, str(exc)[:200])


def es_bulk(index: str, docs: Iterable[dict], id_field: str | None = None, es=None) -> int:
    from elasticsearch.helpers import bulk

    es = es or es_client()

    def action(d: dict) -> dict:
        if not id_field:
            return {"_index": index, "_source": d}
        # metadata fields such as _id may not appear inside the document body
        src = {k: v for k, v in d.items() if not (k == id_field and k.startswith("_"))}
        return {"_index": index, "_id": d[id_field], "_source": src}

    ok, errors = bulk(es, (action(d) for d in docs), raise_on_error=False)
    if errors:
        log.error("%s: %d documents rejected, first: %s", index, len(errors), str(errors[0])[:300])
    return ok
