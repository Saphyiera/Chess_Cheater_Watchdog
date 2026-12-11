"""Load the crawler's JSONL label files into MongoDB `labels` (for labels crawled before MongoDB was up).

    python -m tools.load_labels
"""
from __future__ import annotations

from pymongo import UpdateOne

from common import storage


def main():
    db = storage.mongo_db()
    storage.ensure_mongo_indexes(db)
    ops, total = [], 0
    for rec in storage.iter_label_files():
        ops.append(UpdateOne({"_id": rec["_id"]}, {"$set": rec}, upsert=True))
        if len(ops) == 5000:
            db.labels.bulk_write(ops, ordered=False)
            total += len(ops)
            ops = []
    if ops:
        db.labels.bulk_write(ops, ordered=False)
        total += len(ops)
    print(f"upserted {total} label records; labels now holds {db.labels.estimated_document_count()}")


if __name__ == "__main__":
    main()
