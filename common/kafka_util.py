"""Kafka helpers (confluent-kafka). Every topic is keyed by game_id so a game's events stay in order."""
from __future__ import annotations

import json
import logging

from common import config

log = logging.getLogger(__name__)


def producer():
    from confluent_kafka import Producer

    return Producer({"bootstrap.servers": config.KAFKA_BOOTSTRAP, "linger.ms": 20,
                     "enable.idempotence": True, "compression.type": "zstd"})


def consumer(group: str, topics: list[str], offset_reset: str = "latest"):
    from confluent_kafka import Consumer

    c = Consumer({"bootstrap.servers": config.KAFKA_BOOTSTRAP, "group.id": group,
                  "auto.offset.reset": offset_reset, "enable.auto.commit": False})
    c.subscribe(topics)
    return c


def send(prod, topic: str, key: str, value: dict) -> None:
    prod.produce(topic, key=key.encode(), value=json.dumps(value, default=str).encode())
    prod.poll(0)


def ensure_topics(partitions: int = 6, retention_days: int = 7) -> None:
    from confluent_kafka.admin import AdminClient, NewTopic

    admin = AdminClient({"bootstrap.servers": config.KAFKA_BOOTSTRAP})
    existing = set(admin.list_topics(timeout=10).topics)
    new = [NewTopic(t, num_partitions=partitions, replication_factor=1,
                    config={"retention.ms": str(retention_days * 86400 * 1000)})
           for t in config.ALL_TOPICS if t not in existing]
    if new:
        for t, fut in admin.create_topics(new).items():
            fut.result()
            log.info("created topic %s", t)
