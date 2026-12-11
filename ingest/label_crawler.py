"""Label crawler: checks players against the Lichess users API (300 IDs per call).

Players come from the stream filter's per-chunk player lists (and lake/games once J1 has run).
Each result is appended to data/labels/labels-YYYYMMDD.jsonl and, when MongoDB is reachable,
upserted into `labels`. The JSONL files are the resume point: already-checked players are skipped,
so the crawler can be stopped and restarted at any time, and can run before Docker is up.

    python -m ingest.label_crawler                  # run until the queue is empty, then poll for new players
    python -m ingest.label_crawler --max-calls 3    # quick test
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

from common import config, storage

log = logging.getLogger("label_crawler")
BATCH = 300


def checked_players() -> set[str]:
    return {rec["_id"] for rec in storage.iter_label_files()}


def candidate_players() -> list[str]:
    """Players from staging player lists and the games table, most frequent first."""
    counts: dict[str, int] = {}
    for path in sorted(Path(config.PLAYERS_DIR).glob("month=*/part-*.txt")):
        for name in path.read_text(encoding="utf-8").split():
            counts[name] = counts.get(name, 0) + 1
    games_dir = config.LAKE_DIR / "games"
    if games_dir.exists():
        try:
            import pyarrow.dataset as ds

            tbl = ds.dataset(games_dir, format="parquet", partitioning="hive").to_table(columns=["white", "black"])
            for col in ("white", "black"):
                for name in tbl.column(col).to_pylist():
                    if name:
                        counts[name] = counts.get(name, 0) + 1
        except Exception as exc:  # noqa: BLE001
            log.warning("could not read lake/games: %s", exc)
    return sorted(counts, key=lambda n: -counts[n])


def parse_users(ids: list[str], users: list[dict]) -> list[dict]:
    now = datetime.now(timezone.utc).isoformat()
    by_id = {u["id"]: u for u in users if "id" in u}
    out = []
    for pid in ids:
        u = by_id.get(pid)
        if u is None:
            out.append({"_id": pid, "found": False, "tos_violation": False, "disabled": True,
                        "created_at": None, "checked_at": now})
            continue
        created = u.get("createdAt")
        out.append({
            "_id": pid, "found": True,
            "tos_violation": bool(u.get("tosViolation", False)),
            "disabled": bool(u.get("disabled", False)),
            "created_at": datetime.fromtimestamp(created / 1000, timezone.utc).isoformat() if created else None,
            "checked_at": now,
        })
    return out


def fetch_users(session: requests.Session, ids: list[str]) -> list[dict] | None:
    """POST /api/users. Returns None on 429 (caller waits a minute, as Lichess asks)."""
    r = session.post(f"{config.LICHESS_URL}/api/users", data=",".join(ids),
                     headers={**config.lichess_headers(), "Content-Type": "text/plain"}, timeout=60)
    if r.status_code == 429:
        return None
    r.raise_for_status()
    return r.json()


def save(records: list[dict], db) -> None:
    config.LABELS_JSONL_DIR.mkdir(parents=True, exist_ok=True)
    path = config.LABELS_JSONL_DIR / f"labels-{datetime.now(timezone.utc):%Y%m%d}.jsonl"
    with open(path, "a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")
    if db is not None:
        from pymongo import UpdateOne

        db.labels.bulk_write([UpdateOne({"_id": r["_id"]}, {"$set": r}, upsert=True) for r in records])
        db.crawl_state.update_one({"_id": "label_crawler"},
                                  {"$set": {"last_batch_at": records[-1]["checked_at"]},
                                   "$inc": {"checked": len(records)}}, upsert=True)


def run(per_day: int, max_calls: int | None, poll_s: int) -> None:
    interval = 86400.0 / max(1, per_day / BATCH)
    log.info("budget %d players/day -> one call every %.1f s", per_day, interval)
    db = storage.try_mongo_db()
    session = requests.Session()
    done = checked_players()
    log.info("%d players already checked", len(done))
    calls = 0
    while True:
        queue = [p for p in candidate_players() if p not in done]
        if not queue:
            if max_calls is not None:
                log.info("queue empty")
                return
            log.info("queue empty; checking again in %d s", poll_s)
            time.sleep(poll_s)
            if db is None:
                db = storage.try_mongo_db()
            continue
        log.info("%d players queued", len(queue))
        for i in range(0, len(queue), BATCH):
            ids = queue[i:i + BATCH]
            t0 = time.time()
            try:
                users = fetch_users(session, ids)
            except requests.RequestException as exc:
                log.warning("request failed (%s); retrying in 60 s", exc)
                time.sleep(60)
                continue
            if users is None:
                log.warning("429 rate limited; waiting 65 s")
                time.sleep(65)
                continue
            records = parse_users(ids, users)
            save(records, db)
            done.update(ids)
            calls += 1
            flagged = sum(r["tos_violation"] for r in records)
            log.info("call %d: %d players, %d flagged, %d checked in total", calls, len(ids), flagged, len(done))
            if max_calls is not None and calls >= max_calls:
                return
            time.sleep(max(0.0, interval - (time.time() - t0)))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--per-day", type=int, default=120_000, help="players checked per day (rate budget)")
    ap.add_argument("--max-calls", type=int, default=None, help="stop after this many API calls")
    ap.add_argument("--poll-s", type=int, default=600, help="wait when the queue is empty")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    run(args.per_day, args.max_calls, args.poll_s)


if __name__ == "__main__":
    main()
