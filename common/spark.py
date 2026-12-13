"""Spark session for every job. Connector jars come from spark-defaults.conf in the Docker image."""
from __future__ import annotations

import os


def get_spark(app_name: str, conf: dict[str, str] | None = None):
    from pyspark.sql import SparkSession

    builder = (SparkSession.builder.appName(app_name)
               .config("spark.sql.session.timeZone", "UTC")
               .config("spark.sql.parquet.compression.codec", "zstd")
               .config("spark.sql.execution.arrow.pyspark.enabled", "true")
               .config("spark.sql.shuffle.partitions", os.environ.get("SPARK_SHUFFLE_PARTITIONS", "24")))
    for k, v in (conf or {}).items():
        builder = builder.config(k, v)
    master = os.environ.get("SPARK_MASTER")
    if master:
        builder = builder.master(master)
    spark = builder.getOrCreate()
    spark.sparkContext.setLogLevel("WARN")
    return spark


def lake_path(table: str) -> str:
    from common import config

    return str(config.LAKE_DIR / table)
