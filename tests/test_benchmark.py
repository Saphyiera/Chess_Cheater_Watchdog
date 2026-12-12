"""The scaling benchmark's planning, counters and report arithmetic (no Spark needed)."""
import argparse

from tools import bench_report as B
from tools import benchmark as BM


def test_plan_runs_the_sizes_then_the_cores_once_each():
    args = argparse.Namespace(plan="all", months=BM.MONTHS, cores=6, core_list=[1, 2, 4, 6, 8])
    got = [(len(m), c) for m, c in BM.plan(args)]
    assert got == [(1, 6), (2, 6), (3, 6), (3, 1), (3, 2), (3, 4), (3, 8)]
    args.plan = "cores"
    assert [(len(m), c) for m, c in BM.plan(args)] == [(3, 1), (3, 2), (3, 4), (3, 6), (3, 8)]


def test_counters_read_cgroup_and_meminfo_lines(tmp_path):
    stat = tmp_path / "memory.stat"
    stat.write_text("cache 10\nrss 7\ntotal_rss 123456\n")
    assert BM._read_kv(str(stat), "total_rss") == 123456
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:        7984308 kB\nMemFree:  1 kB\n")
    assert BM._read_kv(str(meminfo), "MemTotal:") == 7984308
    assert BM._read_kv(str(tmp_path / "missing"), "x") is None


def test_fit_line_splits_fixed_and_per_unit_cost():
    a, b = B.fit_line([(1, 80), (2, 140), (3, 200)])
    assert round(a) == 20 and round(b) == 60
    assert B.fit_line([(1, 5)]) is None


def test_karp_flatt_serial_share():
    assert B.karp_flatt(8, 8) == 0                       # ideal speed-up: nothing serial
    assert abs(B.karp_flatt(1, 8) - 1) < 1e-12           # no speed-up at all: all serial
    assert abs(B.karp_flatt(4, 8) - (1 / 4 - 1 / 8) / (1 - 1 / 8)) < 1e-12
    assert B.karp_flatt(1.0, 1) is None


def test_axis_maximum_is_round():
    assert B.nice_max(412) == (500, 100)
    assert B.nice_max(1234) == (1250, 250)
    assert B.nice_max(8) == (8, 2)


def test_end_labels_keep_their_order_a_gap_apart_and_inside():
    ys = B._spread([100, 102, 104, 300], 50, 320, gap=15)
    assert ys == [100, 115, 130, 300]
    ys = B._spread([310, 312, 100], 50, 320, gap=15)    # crowded at the bottom: pushed up, order kept
    assert ys[2] < ys[0] < ys[1] <= 320 and ys[1] - ys[0] >= 15


def test_parse_time_counts_rounds_of_tasks():
    month = [12.6, 12.6, 12.6, 12.6, 12.6, 1.6]      # five full chunks and a remainder
    assert round(B.parse_time([month], 1), 6) == 64.6
    assert round(B.parse_time([month], 4), 6) == 25.2          # two rounds
    assert round(B.parse_time([month], 6), 6) == 12.6          # one round
    assert round(B.parse_time([month, month], 8), 6) == 25.2   # the months run one after another
    assert B.full_chunks([[12.6] * 5, month, [12.6] * 5 + [0.0]]) == (5, True)
    assert B.full_chunks([[10.0, 10.0, 9.0]]) == (3, False)


def test_serial_share_reads_as_a_percentage_up_to_100():
    assert B.serial_text(0.204) == "20%" and B.serial_text(1.04) == "100%" and B.serial_text(None) == "–"


def test_fitted_costs_read_naturally():
    assert B.whole(-0.4) == "0" and B.whole(-12.6) == "−13" and B.whole(1234.4) == "1,234"
    assert B.fit_text((13.2, 72.8)) == "13 s + 73 s"
    assert B.fit_text((-1.2, 56.0)) == "−1 s + 56 s"
    assert B.fit_text((10.0, -2.4)) == "10 s − 2 s"
    assert B.fit_text((10.0, -0.3)) == "10 s + 0 s"
    assert B.fit_text(None) == "–"


def _fake_runs():
    """Runs shaped like the real ones: sizes at 6 cores, then cores on 3 months, on both disks."""
    rows = []
    for fs, slower in (("9p", 1.7), ("ext4", 1.0)):
        for n in (1, 2, 3):
            for c in ([6] if n < 3 else [1, 2, 4, 6, 8]):
                for j, per in (("j1", 55), ("j3", 20), ("j4", 1), ("j5", 15)):
                    wall = slower * (8 + per * n * (6 / c) ** 0.6)
                    rows.append({
                        "ts": "2026-12-12T04:00:00+00:00", "job": j, "months": [f"2026-0{3 + k}" for k in range(1, n + 1)],
                        "n_months": n, "cores": c, "fs": fs, "ok": True, "wall_s": wall, "cpu_s": wall * min(c, 5),
                        "peak_mem_mb": 3000 + 300 * n, "games_scanned": n * 1_000_000, "games_kept": n * 108_000,
                        "input_mb": 63.0 * n, "chunks": 5 + 6 * (n - 1), "max_chunks_per_month": 5 if n == 1 else 6,
                        "rows": {"games": n * 108_000, "moves": n * 7_100_000} if j == "j1" else {},
                        "driver_memory": "3g", "shuffle_partitions": 24})
    rows += [{**r, "wall_s": r["wall_s"] * 1.05} for r in rows if r["n_months"] == 3 and r["cores"] in (6, 8)]
    return rows


def test_report_has_every_section_and_well_formed_charts(tmp_path, monkeypatch):
    import xml.etree.ElementTree as ET

    monkeypatch.setattr(B, "DOCS", tmp_path)
    host = {"cpu_model": "12th Gen Intel(R) Core(TM) i5-12450H", "mem_gb": 7.6, "spark": "Spark 3.5.10 (git x)"}
    probe = {"write_mb_s": 600, "read_mb_s": 8000, "small_file_ms": 0.03, "stat_ms": 0.001}
    io = {"ext4": {"fs": "ext4", **probe}, "9p": {"fs": "9p", **probe, "small_file_ms": 3.3, "stat_ms": 2.5}}
    B.write(_fake_runs(), host, io, size_cores=6)
    md = (tmp_path / "benchmark.md").read_text(encoding="utf-8")
    for heading in ("## 1. Where the lake lives", "## 2. Run time as the data grows (Docker volume, 6 cores)",
                    "## 3. Run time as Spark gets more cores (Docker volume, 3M games scanned)",
                    "## 4. The same runs on the Windows folder", "**Repeated runs**", "## Reproduce"):
        assert heading in md
    assert "Intel Core i5-12450H" in md and "Spark 3.5.10." in md and "| **Pipeline** |" in md
    assert "-0 s" not in md and "windows folder" not in md
    assert "differ by up to 5% on the Docker volume and by up to 5% on the Windows folder." in md
    for name in ("bench_disk", "bench_sizes", "bench_cores"):
        for suffix in ("", "_dark"):
            svg = ET.fromstring((tmp_path / f"{name}{suffix}.svg").read_text(encoding="utf-8"))
            assert svg.tag.endswith("svg") and svg.find("{http://www.w3.org/2000/svg}title") is not None


def test_summary_takes_the_median_of_successful_runs():
    base = {"job": "j1", "n_months": 3, "cores": 4, "cpu_s": 10.0, "peak_mem_mb": 100, "games_scanned": 3_000_000,
            "games_kept": 326_944, "input_mb": 190.0, "chunks": 17, "max_chunks_per_month": 6, "rows": {}}
    rows = [{**base, "wall_s": w, "ok": ok} for w, ok in ((100, True), (120, True), (500, False), (110, True))]
    s = B.summarize(rows)[("j1", 3, 4)]
    assert s["wall_s"] == 110 and s["n"] == 3 and (s["min_s"], s["max_s"]) == (100, 120)
