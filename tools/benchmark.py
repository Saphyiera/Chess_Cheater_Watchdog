"""Scaling benchmark for the batch layer: how long J1, J3, J4 and J5 take as the data grows and as
Spark gets more cores (local mode: one JVM with N task slots).

Data sizes are months of chunks. Each month holds what the stream filter kept from the first 1M
games of that month's dump (about 108k games), so 1, 2 and 3 months = 1M, 2M and 3M games
scanned. Every run reads the real chunks and labels but writes to its own lake and models
(--bench-dir, DATA_DIR/bench by default), never the real lake, and Elasticsearch is pointed
nowhere so J5 publishes nothing. Stop the stream and serve stacks first: the runs want the memory
(MongoDB stays up for the labels).

DATA_DIR is the Windows folder mounted into Docker (9p): slow for the many small reads, writes and
renames of Parquet files. A Docker volume (ext4 inside Docker's VM) shows what Spark does on a
normal disk; results record the filesystem, and the report compares the two.

    docker compose run --rm jobs python -m tools.benchmark            # sizes at 6 cores, then 1-8 cores at 3 months
    docker compose run --rm -v cheater-hunter-bench:/bench jobs python -m tools.benchmark --bench-dir /bench
    docker compose run --rm jobs python -m tools.benchmark --plan cores --core-list 6 8 --repeat 2
    docker compose run --rm jobs python -m tools.benchmark --report   # only rewrite docs/benchmark.md and the charts

Each job run appends one line to bench/results.jsonl: wall time, CPU time and peak memory of the
container (cgroup counters), input and output sizes. A configuration already measured is skipped,
so a stopped run resumes where it was; --repeat N measures each one N times (the report takes the
median) and --force measures again regardless.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from common import config

REPO = config.REPO_ROOT
RESULTS = REPO / "bench" / "results.jsonl"
HOST = REPO / "bench" / "host.json"
IO = REPO / "bench" / "io.json"
LOG_DIR = config.DATA_DIR / "bench" / "logs"
BENCH_DIR = config.DATA_DIR / "bench"   # where the runs' lake and models go: --bench-dir
MONTHS = ["2026-04", "2026-05", "2026-06"]
JOBS = ["j1", "j3", "j4", "j5"]
JOB_NAMES = {"j1": "J1 parse PGN", "j3": "J3 features", "j4": "J4 baselines", "j5": "J5 train"}


def job_args(job: str, months: list[str]) -> list[str]:
    return {"j1": ["jobs/j1_parse_pgn.py", "--months", *months],
            "j3": ["jobs/j3_features.py", "--months", *months],
            "j4": ["jobs/j4_baselines.py", "--months", *months],
            # one random 70/30 split of the players over all the months, so every size trains the same way
            "j5": ["jobs/j5_train.py", "--train-months", *months, "--split", "random"]}[job]


# ---------------------------------------------------------------- container counters

def _read_kv(path: str, key: str) -> int | None:
    try:
        with open(path) as fh:
            for line in fh:
                k, _, v = line.partition(" ")
                if k == key:
                    return int(v.split()[0])   # "total_rss 123" or "MemTotal:   8000 kB"
    except (OSError, ValueError):
        return None
    return None


def cpu_seconds() -> float | None:
    """CPU time used so far by every process in this container (cgroup v1, else v2)."""
    try:
        return int(Path("/sys/fs/cgroup/cpuacct/cpuacct.usage").read_text()) / 1e9
    except (OSError, ValueError):
        usec = _read_kv("/sys/fs/cgroup/cpu.stat", "usage_usec")
        return usec / 1e6 if usec is not None else None


def anon_bytes() -> int | None:
    """Memory the container's processes hold: heaps and stacks, not the file cache."""
    v = _read_kv("/sys/fs/cgroup/memory/memory.stat", "total_rss")
    return v if v is not None else _read_kv("/sys/fs/cgroup/memory.stat", "anon")


class PeakMemory(threading.Thread):
    """Samples the container's memory every half second while a job runs."""

    def __init__(self):
        super().__init__(daemon=True)
        self.peak = 0
        self.done = threading.Event()

    def run(self):
        while not self.done.is_set():
            self.peak = max(self.peak, anon_bytes() or 0)
            self.done.wait(0.5)


def fs_type(path: Path) -> str:
    """Filesystem of the mount holding `path`: 9p for the Windows bind mount (/data), ext4 for a Docker volume."""
    p, best, kind = str(path), "", "unknown"
    try:
        for line in Path("/proc/self/mounts").read_text().splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            mnt = parts[1]
            if (p == mnt or p.startswith(mnt.rstrip("/") + "/")) and len(mnt) > len(best):
                best, kind = mnt, parts[2]
    except OSError:
        pass
    return kind


def io_probe(root: Path) -> dict:
    """What the jobs' file access costs on this filesystem: large writes and reads, and the small-file and
    metadata operations a Parquet write and its commit are made of."""
    d = root / "io-probe"
    d.mkdir(parents=True, exist_ok=True)
    big, block = d / "big.bin", os.urandom(1 << 20)
    t = time.perf_counter()
    with open(big, "wb") as fh:
        for _ in range(256):
            fh.write(block)
        fh.flush()
        os.fsync(fh.fileno())
    write_s = time.perf_counter() - t
    t = time.perf_counter()
    with open(big, "rb") as fh:
        while fh.read(1 << 22):
            pass
    read_s = time.perf_counter() - t
    t = time.perf_counter()
    for k in range(200):
        (d / f"s{k}").write_bytes(b"x")
    for k in range(200):
        (d / f"s{k}").unlink()
    small_s = time.perf_counter() - t
    t = time.perf_counter()
    for _ in range(1000):
        os.stat(big)
    stat_s = time.perf_counter() - t
    big.unlink()
    d.rmdir()
    return {"fs": fs_type(root), "path": str(root), "write_mb_s": round(256 / write_s),
            "read_mb_s": round(256 / read_s), "small_file_ms": round(small_s / 200 * 1000, 2),
            "stat_ms": round(stat_s, 3), "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def _reap() -> None:
    """Collect exited orphans (Python workers outliving the JVM) when this script is PID 1."""
    try:
        while os.waitpid(-1, os.WNOHANG)[0] > 0:
            pass
    except ChildProcessError:
        pass


# ---------------------------------------------------------------- inputs and outputs

def input_stats(months: list[str]) -> dict:
    chunks, scanned, kept, per_month = [], 0, 0, []
    for m in months:
        d = config.CHUNK_DIR / f"month={m}"
        files = sorted(d.glob("part-*.pgn.zst"))
        stats = json.loads((d / "_STATS.json").read_text())
        chunks += files
        per_month.append(len(files))
        scanned += stats["games_scanned"]
        kept += stats["kept"]
    return {"chunks": len(chunks), "max_chunks_per_month": max(per_month), "games_scanned": scanned,
            "games_kept": kept, "input_mb": round(sum(p.stat().st_size for p in chunks) / 2**20, 1)}


def lake_rows(table: str, months: list[str]) -> int | None:
    try:
        import pyarrow.dataset as ds

        d = ds.dataset(str(BENCH_DIR / "lake" / table), format="parquet", partitioning="hive")
        return int(d.count_rows(filter=ds.field("month").isin(months)))
    except Exception:  # noqa: BLE001 - a count is nice to have
        return None


OUTPUTS = {"j1": ["games", "moves"], "j3": ["game_features", "player_features"]}


def warm_cache(months: list[str]) -> None:
    """Read the chunks once so every run finds them in the page cache: the runs then compare
    computation, not the first read through the Windows bind mount."""
    t0, n = time.time(), 0
    for m in months:
        for p in sorted((config.CHUNK_DIR / f"month={m}").glob("part-*.pgn.zst")):
            with open(p, "rb") as fh:
                while chunk := fh.read(1 << 22):
                    n += len(chunk)
    print(f"warm-up: read {n / 2**20:.0f} MB of chunks in {time.time() - t0:.1f} s", flush=True)


def prepare_lake() -> None:
    """J3 also reads our Stockfish gap-fill evals (J2, not benchmarked): give the bench lake a copy."""
    src, dst = config.DATA_DIR / "lake" / "moves_ours", BENCH_DIR / "lake" / "moves_ours"
    if src.exists() and not dst.exists():
        shutil.copytree(src, dst)
    (BENCH_DIR / "models").mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)


def host_info() -> dict:
    mem_kb = _read_kv("/proc/meminfo", "MemTotal:")
    spark = Path("/opt/spark/RELEASE").read_text().splitlines()[0] if Path("/opt/spark/RELEASE").exists() else None
    model = next((ln.split(":", 1)[1].strip() for ln in Path("/proc/cpuinfo").read_text().splitlines()
                  if ln.startswith("model name")), None) if Path("/proc/cpuinfo").exists() else None
    return {"cpu_model": model, "cpus": os.cpu_count(), "mem_gb": round(mem_kb / 2**20, 1) if mem_kb else None,
            "spark": spark,
            "python": platform.python_version(), "kernel": platform.release(),
            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


# ---------------------------------------------------------------- running

def run_job(job: str, months: list[str], cores: int, args) -> dict:
    env = {**os.environ, "LAKE_DIR": str(BENCH_DIR / "lake"), "MODELS_DIR": str(BENCH_DIR / "models"),
           "ES_URL": "http://127.0.0.1:9", "SPARK_SHUFFLE_PARTITIONS": str(args.shuffle_partitions)}
    cmd = ["spark-submit", "--master", f"local[{cores}]", "--driver-memory", args.driver_memory,
           "--conf", "spark.ui.enabled=false", *job_args(job, months)]
    log = LOG_DIR / f"{job}-{len(months)}m-{cores}c-{fs_type(BENCH_DIR)}-{datetime.now():%Y%m%d-%H%M%S}.log"
    mem = PeakMemory()
    mem.start()
    cpu0, t0 = cpu_seconds(), time.perf_counter()
    with open(log, "w") as fh:
        try:
            rc = subprocess.run(cmd, cwd=REPO, env=env, stdout=fh, stderr=subprocess.STDOUT,
                                timeout=args.timeout).returncode
        except subprocess.TimeoutExpired:
            rc = -999
    wall = time.perf_counter() - t0
    cpu1 = cpu_seconds()
    mem.done.set()
    mem.join()
    _reap()
    return {"wall_s": round(wall, 2), "cpu_s": round(cpu1 - cpu0, 1) if cpu0 is not None and cpu1 is not None else None,
            "peak_mem_mb": round(mem.peak / 2**20) if mem.peak else None, "rc": rc, "ok": rc == 0,
            "log": str(log.relative_to(config.DATA_DIR))}


def load_results() -> list[dict]:
    if not RESULTS.exists():
        return []
    return [json.loads(line) for line in RESULTS.read_text(encoding="utf-8").splitlines() if line.strip()]


def plan(args) -> list[tuple[list[str], int]]:
    configs: list[tuple[list[str], int]] = []
    if args.plan in ("all", "sizes"):
        configs += [(args.months[:k], args.cores) for k in range(1, len(args.months) + 1)]
    if args.plan in ("all", "cores"):
        configs += [(args.months, c) for c in args.core_list if (args.months, c) not in configs]
    return configs


def main():
    global BENCH_DIR
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--plan", choices=["all", "sizes", "cores"], default="all")
    ap.add_argument("--months", nargs="+", default=MONTHS, help="in order: sizes are the first 1, 2, ... months")
    ap.add_argument("--cores", type=int, default=6, help="cores for the size runs")
    ap.add_argument("--core-list", type=int, nargs="+", default=[1, 2, 4, 6, 8], help="cores for the core runs")
    ap.add_argument("--jobs", nargs="+", default=JOBS, choices=JOBS)
    ap.add_argument("--repeat", type=int, default=1, help="measurements per configuration")
    ap.add_argument("--driver-memory", default="3g")
    ap.add_argument("--shuffle-partitions", type=int, default=24)
    ap.add_argument("--timeout", type=int, default=3 * 3600, help="seconds per job run")
    ap.add_argument("--force", action="store_true", help="measure again even if already measured")
    ap.add_argument("--bench-dir", type=Path, default=BENCH_DIR,
                    help="where the runs' lake and models go; a Docker volume (ext4) instead of the Windows "
                         "bind mount (9p): docker compose run --rm -v cheater-hunter-bench:/bench jobs ... "
                         "--bench-dir /bench")
    ap.add_argument("--report", action="store_true", help="only rewrite the report from bench/results.jsonl")
    args = ap.parse_args()

    BENCH_DIR = args.bench_dir
    fs = fs_type(BENCH_DIR)
    if not args.report:
        RESULTS.parent.mkdir(parents=True, exist_ok=True)
        HOST.write_text(json.dumps(host_info(), indent=2) + "\n", encoding="utf-8")
        prepare_lake()
        probes = json.loads(IO.read_text()) if IO.exists() else {}
        for d in dict.fromkeys([BENCH_DIR, config.DATA_DIR / "bench"]):   # this run's disk and the bind mount
            p = io_probe(d)
            probes[p["fs"]] = p
            print(f"disk probe {d} ({p['fs']}): {p}", flush=True)
        IO.write_text(json.dumps(probes, indent=2) + "\n", encoding="utf-8")
        warm_cache(args.months)
        for months, cores in plan(args):
            have = [r for r in load_results() if r["ok"] and r["months"] == months and r["cores"] == cores
                    and r.get("fs") == fs]
            runs = args.repeat if args.force else args.repeat - min(sum(r["job"] == j for r in have) for j in args.jobs)
            inp = input_stats(months)
            for rep in range(max(0, runs)):
                for job in args.jobs:
                    print(f"{datetime.now():%H:%M:%S} {JOB_NAMES[job]}: {len(months)} month(s), {cores} cores "
                          f"(run {rep + 1}/{runs})", flush=True)
                    r = run_job(job, months, cores, args)
                    rows = {t: lake_rows(t, months) for t in OUTPUTS.get(job, [])} if r["ok"] else {}
                    line = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "job": job,
                            "months": months, "n_months": len(months), "cores": cores, "fs": fs,
                            "bench_dir": str(BENCH_DIR), **inp, **r, "rows": rows,
                            "driver_memory": args.driver_memory, "shuffle_partitions": args.shuffle_partitions}
                    with RESULTS.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(line) + "\n")
                    print(f"    {r['wall_s']:.0f} s wall, {r['cpu_s']} s CPU, peak {r['peak_mem_mb']} MB, rc {r['rc']}"
                          + (f", rows {rows}" if rows else ""), flush=True)
                    if not r["ok"]:
                        print(f"    failed: see {config.DATA_DIR / r['log']}; skipping the rest of this run",
                              flush=True)
                        break
    from tools import bench_report

    bench_report.write(load_results(), json.loads(HOST.read_text()) if HOST.exists() else {},
                       json.loads(IO.read_text()) if IO.exists() else {}, size_cores=args.cores)


if __name__ == "__main__":
    main()
