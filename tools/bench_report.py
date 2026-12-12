"""Writes docs/benchmark.md and its charts from bench/results.jsonl (see tools/benchmark.py).

The runs were made with the benchmark lake on two filesystems: the Windows folder mounted into
Docker (9p) and a Docker volume (ext4). The volume shows what Spark itself does; the comparison
shows what the Windows folder costs. Each chart comes in a light and a dark version (the page picks
one with prefers-color-scheme); the colours are the reference categorical palette, slots 1-4,
checked with the dataviz palette validator in both modes. The tables under each chart hold every
number the chart shows.

    python -m tools.benchmark --report
"""
from __future__ import annotations

import html
import math
import statistics

from common import config

DOCS = config.REPO_ROOT / "docs"
JOBS = ["j1", "j3", "j4", "j5"]
NAMES = {"j1": "J1 parse PGN", "j3": "J3 features", "j4": "J4 baselines", "j5": "J5 train"}
WHAT = {"j1": "zstd chunks → Parquet games and moves (Python regex parser in each task)",
        "j3": "moves → game and player features (pandas UDFs over hash buckets)",
        "j4": "peer baselines per time control × rating band",
        "j5": "LightGBM and scikit-learn models on the driver, plus Spark MLlib GBT"}
FS_LABEL = {"9p": "Windows folder", "ext4": "Docker volume"}
FS_LONG = {"9p": "the Windows folder `data/` mounted into Docker (9p file sharing)",
           "ext4": "a Docker volume (ext4 on the disk of Docker's VM)"}
CPU_NOTES = {"i5-12450H": "4 performance cores with two threads each and 4 efficiency cores, 12 threads in all: "
                          "Docker's VM sees 12 CPUs"}
THEMES = {
    "light": {"surface": "#ffffff", "text": "#191919", "muted": "#666666", "grid": "#ececea", "axis": "#c8c8c8",
              "series": ["#257de0", "#f47230", "#00b894", "#f2a600"]},
    "dark": {"surface": "#191919", "text": "#efefef", "muted": "#9c9c9c", "grid": "#2a2a2a", "axis": "#4a4a4a",
             "series": ["#338ced", "#e76624", "#00a888", "#d28e05"]},
}
SHAPES = ["circle", "square", "diamond", "triangle"]   # a second cue besides colour
FONT = 'font-family="system-ui, -apple-system, Segoe UI, Roboto, sans-serif"'


# ---------------------------------------------------------------- numbers

def summarize(rows: list[dict]) -> dict[tuple[str, int, int], dict]:
    """Median over successful runs per (job, months, cores)."""
    groups: dict[tuple[str, int, int], list[dict]] = {}
    for r in rows:
        if r.get("ok"):
            groups.setdefault((r["job"], r["n_months"], r["cores"]), []).append(r)
    out = {}
    for key, rs in groups.items():
        cpu = [r["cpu_s"] for r in rs if r.get("cpu_s") is not None]
        mem = [r["peak_mem_mb"] for r in rs if r.get("peak_mem_mb")]
        out[key] = {"wall_s": statistics.median(r["wall_s"] for r in rs),
                    "cpu_s": statistics.median(cpu) if cpu else None,
                    "peak_mem_mb": max(mem) if mem else None, "n": len(rs), "runs": [r["wall_s"] for r in rs],
                    "min_s": min(r["wall_s"] for r in rs), "max_s": max(r["wall_s"] for r in rs),
                    **{k: rs[-1].get(k) for k in ("games_scanned", "games_kept", "input_mb", "chunks",
                                                  "max_chunks_per_month", "months")},
                    "rows": next((r["rows"] for r in reversed(rs) if r.get("rows")), {})}
    return out


def fit_line(points: list[tuple[float, float]]) -> tuple[float, float] | None:
    """Least squares y = a + b x."""
    if len(points) < 2:
        return None
    mx = statistics.fmean(x for x, _ in points)
    my = statistics.fmean(y for _, y in points)
    sxx = sum((x - mx) ** 2 for x, _ in points)
    if sxx == 0:
        return None
    b = sum((x - mx) * (y - my) for x, y in points) / sxx
    return my - b * mx, b


def karp_flatt(speedup: float, p: int) -> float | None:
    """Experimentally determined serial fraction: (1/S - 1/p) / (1 - 1/p)."""
    if p <= 1 or speedup <= 0:
        return None
    return (1 / speedup - 1 / p) / (1 - 1 / p)


def serial_text(kf: float | None) -> str:
    """The Karp–Flatt share as a percentage; a job slower on more cores (above 100%) reads as 100%."""
    return "–" if kf is None else f"{min(max(kf, 0.0), 1.0):.0%}"


def chunk_sizes(months: list[str]) -> list[list[float]] | None:
    """The size in MB of each month's chunks, in file order (J1's input; None if they are not here)."""
    out = []
    for m in months:
        files = sorted((config.CHUNK_DIR / f"month={m}").glob("part-*.pgn.zst"))
        if not files:
            return None
        out.append([f.stat().st_size / 2**20 for f in files])
    return out


def full_chunks(sizes_by_month: list[list[float]]) -> tuple[int, bool]:
    """Full chunks in a month (the most of any month), and whether some month has a small remainder:
    a chunk under half its month's largest, which does not hold a core for long."""
    full = [sum(1 for s in m if s >= 0.5 * max(m)) for m in sizes_by_month]
    return max(full), any(len(m) > k for m, k in zip(sizes_by_month, full, strict=True))


def parse_time(sizes_by_month: list[list[float]], slots: int) -> float:
    """J1's parsing time on `slots` cores if a task takes time in proportion to its chunk's size: the
    months run one after another, and each month's chunks go in order to the first free slot."""
    total = 0.0
    for sizes in sizes_by_month:
        free = [0.0] * slots
        for s in sizes:
            i = free.index(min(free))
            free[i] += s
        total += max(free)
    return total


def secs(s: float | None) -> str:
    return "–" if s is None else f"{s:,.0f} s"


def whole(v: float) -> str:
    """A whole number with a true minus sign and no "-0"."""
    s = f"{v:,.0f}"
    return "0" if s == "-0" else s.replace("-", "−")


def fit_text(f: tuple[float, float] | None) -> str:
    """'a s + b s' for a fitted line, with the sign of b as the operator."""
    if not f:
        return "–"
    a, b = f
    return f"{whole(a)} s {'−' if round(b) < 0 else '+'} {whole(abs(b))} s"


def millions(n: int | None) -> str:
    return "–" if n is None else f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k"


def nice_max(v: float, ticks: int = 5) -> tuple[float, float]:
    """A round axis maximum at or above v, and its tick step (1, 2, 2.5 or 5 times a power of ten)."""
    if v <= 0:
        return 1.0, 0.25
    raw = v / ticks
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    return math.ceil(v / step) * step, step


# ---------------------------------------------------------------- charts

def _marker(shape: str, x: float, y: float, color: str, ring: str, tip: str) -> str:
    t = f"<title>{html.escape(tip)}</title>"
    common = f'fill="{color}" stroke="{ring}" stroke-width="2"'
    if shape == "square":
        return f'<rect x="{x - 4.5:.1f}" y="{y - 4.5:.1f}" width="9" height="9" {common}>{t}</rect>'
    if shape == "diamond":
        d = f"M{x:.1f} {y - 6:.1f} L{x + 6:.1f} {y:.1f} L{x:.1f} {y + 6:.1f} L{x - 6:.1f} {y:.1f} Z"
        return f'<path d="{d}" {common}>{t}</path>'
    if shape == "triangle":
        d = f"M{x:.1f} {y - 6:.1f} L{x + 6:.1f} {y + 4.5:.1f} L{x - 6:.1f} {y + 4.5:.1f} Z"
        return f'<path d="{d}" {common}>{t}</path>'
    return f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" {common}>{t}</circle>'


def _legend_marker(shape: str, x: float, y: float, color: str) -> str:
    if shape == "square":
        return f'<rect x="{x - 4}" y="{y - 4}" width="8" height="8" fill="{color}"/>'
    if shape == "diamond":
        return f'<path d="M{x} {y - 5} L{x + 5} {y} L{x} {y + 5} L{x - 5} {y} Z" fill="{color}"/>'
    if shape == "triangle":
        return f'<path d="M{x} {y - 5} L{x + 5} {y + 4} L{x - 5} {y + 4} Z" fill="{color}"/>'
    return f'<circle cx="{x}" cy="{y}" r="4.5" fill="{color}"/>'


def _text(x: float, y: float, s: str, fill: str, size: float = 12, anchor: str | None = None) -> str:
    """An SVG text; s is already escaped."""
    a = f' text-anchor="{anchor}"' if anchor else ""
    return f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}"{a}>{s}</text>'


def _line(x1: float, y1: float, x2: float, y2: float, stroke: str, width: float = 1) -> str:
    return f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="{stroke}" stroke-width="{width}"/>'


def _spread(ys: list[float], lo: float, hi: float, gap: float = 15) -> list[float]:
    """Move label positions apart (at least `gap`) while keeping their order, inside [lo, hi]."""
    order = sorted(range(len(ys)), key=lambda i: ys[i])
    out = list(ys)
    for k in range(1, len(order)):
        a, b = order[k - 1], order[k]
        out[b] = max(out[b], out[a] + gap)
    over = out[order[-1]] - hi if order else 0
    if over > 0:
        for i in order:
            out[i] -= over
    for k in range(len(order) - 2, -1, -1):
        a, b = order[k], order[k + 1]
        out[a] = min(out[a], out[b] - gap)
    return [max(lo, v) for v in out]


def _head(width: int, height: int, title: str, desc: str, T: dict) -> list[str]:
    return [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" '
            f'height="{height}" role="img" aria-labelledby="t d" {FONT}>',
            f'<title id="t">{html.escape(title)}</title><desc id="d">{html.escape(desc)}</desc>',
            f'<rect width="{width}" height="{height}" rx="8" fill="{T["surface"]}"/>']


def line_chart(series: list[dict], *, theme: str, title: str, desc: str, x_label: str, y_label: str,
               x_ticks: list[float], x_max: float, y_max: float, y_ticks: list[float], x_fmt, y_fmt,
               ref: dict | None = None, width: int = 720, height: int = 410) -> str:
    """series: [{job, name, points: [(x, y, tooltip)], end, sub?}]: one line per job, labelled at its end
    (`end` in bold, an optional second line `sub`); ref: a dashed reference line {points, label, legend}."""
    T = THEMES[theme]
    two = any(s.get("sub") for s in series)
    ml, mr, mt, mb = 60, 190, 64, 52
    pw, ph = width - ml - mr, height - mt - mb

    def X(x):
        return ml + x / x_max * pw

    def Y(y):
        return mt + ph - y / y_max * ph

    o = _head(width, height, title, desc, T)
    lx = ml
    for s in series:
        k = JOBS.index(s["job"])
        o.append(_legend_marker(SHAPES[k], lx + 5, 22, T["series"][k]))
        o.append(f'<text x="{lx + 15}" y="26" font-size="12.5" fill="{T["text"]}">{html.escape(s["name"])}</text>')
        lx += 30 + 7.2 * len(s["name"])
    if ref:
        o.append(f'<line x1="{lx}" y1="22" x2="{lx + 22}" y2="22" stroke="{T["muted"]}" stroke-width="1.5" '
                 f'stroke-dasharray="6 4"/><text x="{lx + 28}" y="26" font-size="12.5" fill="{T["text"]}">'
                 f'{html.escape(ref["legend"])}</text>')
    o.append(f'<text x="{ml - 52}" y="{mt - 14}" font-size="12" fill="{T["muted"]}">{html.escape(y_label)}</text>')
    for v in y_ticks:   # recessive grid and axes
        o.append(_line(ml, Y(v), ml + pw, Y(v), T["grid"]))
        o.append(_text(ml - 8, Y(v) + 4, y_fmt(v), T["muted"], anchor="end"))
    o.append(_line(ml, Y(0), ml + pw, Y(0), T["axis"]))
    for v in x_ticks:
        o.append(_line(X(v), Y(0), X(v), Y(0) + 4, T["axis"]))
        o.append(_text(X(v), Y(0) + 19, x_fmt(v), T["muted"], anchor="middle"))
    o.append(_text(ml + pw / 2, height - 10, html.escape(x_label), T["muted"], anchor="middle"))
    if ref:
        pts = " ".join(f"{X(x):.1f},{Y(y):.1f}" for x, y in ref["points"])
        o.append(f'<polyline points="{pts}" fill="none" stroke="{T["muted"]}" stroke-width="1.5" '
                 'stroke-dasharray="6 4"/>')
        ex, ey = ref["points"][-1]
        o.append(_text(X(ex) - 6, Y(ey) - 8, html.escape(ref["label"]), T["muted"], anchor="end"))
    ends = []
    for s in series:   # lines first, markers on top, then the end labels
        c = T["series"][JOBS.index(s["job"])]
        pts = " ".join(f"{X(x):.1f},{Y(y):.1f}" for x, y, _ in s["points"])
        o.append(f'<polyline points="{pts}" fill="none" stroke="{c}" stroke-width="2" stroke-linejoin="round"/>')
        lx_, ly_, _ = s["points"][-1]
        ends.append((X(lx_), Y(ly_), s))
    for s in series:
        k = JOBS.index(s["job"])
        for x, y, tip in s["points"]:
            o.append(_marker(SHAPES[k], X(x), Y(y), T["series"][k], T["surface"], tip))
    gap = 31 if two else 15
    ys = _spread([e[1] + 4 for e in ends], mt + 4, mt + ph + 4 - (14 if two else 0), gap)
    for (ex, ey, s), ty in zip(ends, ys, strict=True):
        tx = ex + 12
        if abs(ty - 4 - ey) > 3:
            o.append(_line(ex + 6, ey, tx - 2, ty - 4, T["muted"]))
        o.append(_text(tx, ty, f'{html.escape(s["name"])} <tspan font-weight="600">{html.escape(s["end"])}</tspan>',
                       T["text"], size=12.5))
        if s.get("sub"):
            o.append(_text(tx, ty + 14, html.escape(s["sub"]), T["muted"], size=11.5))
    o.append("</svg>")
    return "\n".join(o)


def dumbbell_chart(rows: list[dict], *, theme: str, title: str, desc: str, slow: str, fast: str,
                   x_label: str, width: int = 720) -> str:
    """One row per job: its run time on the fast disk (filled dot) and the slow one (hollow dot).
    rows: [{name, job (None for the total), fast, slow}]."""
    T = THEMES[theme]
    row_h, ml, mr, mt, mb = 40, 130, 120, 60, 48
    height = mt + row_h * len(rows) + mb
    pw = width - ml - mr
    top, step = nice_max(max(max(r["slow"], r["fast"]) for r in rows))

    def X(v):
        return ml + v / top * pw

    o = _head(width, height, title, desc, T)
    o.append(f'<circle cx="{ml + 5}" cy="22" r="5.5" fill="{T["text"]}"/>'
             f'<text x="{ml + 16}" y="26" font-size="12.5" fill="{T["text"]}">{html.escape(fast)}</text>')
    lx = ml + 32 + 7.2 * len(fast)
    o.append(f'<circle cx="{lx + 5}" cy="22" r="5" fill="{T["surface"]}" stroke="{T["text"]}" stroke-width="2"/>'
             f'<text x="{lx + 16}" y="26" font-size="12.5" fill="{T["text"]}">{html.escape(slow)}</text>')
    bottom = mt + row_h * len(rows)
    k = 0.0
    while k <= top + 1e-9:
        o.append(_line(X(k), mt - 6, X(k), bottom, T["grid"]))
        o.append(_text(X(k), bottom + 18, f"{k:,.0f}", T["muted"], anchor="middle"))
        k += step
    o.append(_text(ml + pw / 2, height - 10, html.escape(x_label), T["muted"], anchor="middle"))
    for i, r in enumerate(rows):
        y = mt + row_h * i + row_h / 2
        c = T["series"][JOBS.index(r["job"])] if r.get("job") else T["text"]
        weight = "" if r.get("job") else ' font-weight="600"'
        o.append(f'<text x="{ml - 12}" y="{y + 4:.1f}" font-size="12.5" text-anchor="end" fill="{T["text"]}"{weight}>'
                 f'{html.escape(r["name"])}</text>')
        o.append(f'<line x1="{X(r["fast"]):.1f}" y1="{y:.1f}" x2="{X(r["slow"]):.1f}" y2="{y:.1f}" '
                 f'stroke="{T["axis"]}" stroke-width="2"/>')
        tip_fast = f'<title>{html.escape(r["name"])}: {r["fast"]:,.0f} s on the {html.escape(fast)}</title>'
        tip_slow = f'<title>{html.escape(r["name"])}: {r["slow"]:,.0f} s on the {html.escape(slow)}</title>'
        o.append(f'<circle cx="{X(r["fast"]):.1f}" cy="{y:.1f}" r="6" fill="{c}" stroke="{T["surface"]}" '
                 f'stroke-width="2">{tip_fast}</circle>')
        o.append(f'<circle cx="{X(r["slow"]):.1f}" cy="{y:.1f}" r="5.5" fill="{T["surface"]}" stroke="{c}" '
                 f'stroke-width="2.5">{tip_slow}</circle>')
        ratio = r["slow"] / r["fast"]
        say = (f"{ratio:.1f}× slower" if ratio >= 1.05 else f"{1 / ratio:.1f}× faster" if ratio <= 0.95
               else "about the same")
        o.append(_text(X(max(r["slow"], r["fast"])) + 12, y + 4, say, T["text"], size=12.5))
    o.append("</svg>")
    return "\n".join(o)


def picture(name: str, alt: str) -> str:
    return (f'<picture>\n  <source media="(prefers-color-scheme: dark)" srcset="{name}_dark.svg">\n'
            f'  <img src="{name}.svg" alt="{html.escape(alt)}" width="720">\n</picture>')


def save(name: str, render) -> None:
    for theme in THEMES:
        (DOCS / f"{name}{'' if theme == 'light' else '_dark'}.svg").write_text(render(theme), encoding="utf-8")


# ---------------------------------------------------------------- tables

def size_table(S, sizes, c, jobs, info) -> list[str]:
    big = f"{info[sizes[-1]]['games_scanned'] / 1e6:.0f}M"
    small = f"{info[sizes[0]]['games_scanned'] / 1e6:.0f}M"
    hdr = " | ".join(f"{info[n]['games_scanned'] / 1e6:.0f}M" for n in sizes)
    md = [f"| Job | {hdr} | {big} ÷ {small} | Fixed + per 1M scanned | Games kept per s at {big} | "
          f"Peak memory at {big} |",
          "|---|" + "---:|" * (len(sizes) + 4)]
    for j in jobs:
        cells = [secs(S.get((j, n, c), {}).get("wall_s")) for n in sizes]
        a, b = S.get((j, sizes[0], c)), S.get((j, sizes[-1], c))
        f = fit_line([(info[n]["games_scanned"] / 1e6, S[(j, n, c)]["wall_s"]) for n in sizes if (j, n, c) in S])
        ratio = f"{b['wall_s'] / a['wall_s']:.2f}×" if a and b else "–"
        rate = f"{b['games_kept'] / b['wall_s']:,.0f}" if b else "–"
        mem = f"{b['peak_mem_mb'] / 1024:.1f} GB" if b and b.get("peak_mem_mb") else "–"
        md.append(f"| {NAMES[j]} | {' | '.join(cells)} | {ratio} | {fit_text(f)} | {rate} | {mem} |")
    tot = {n: sum(S[(j, n, c)]["wall_s"] for j in jobs) if all((j, n, c) in S for j in jobs) else None for n in sizes}
    if all(tot.values()):
        ft = fit_line([(info[n]["games_scanned"] / 1e6, tot[n]) for n in sizes])
        md.append(f"| **Pipeline** | {' | '.join(f'**{secs(tot[n])}**' for n in sizes)} | "
                  f"**{tot[sizes[-1]] / tot[sizes[0]]:.2f}×** | {fit_text(ft)} | "
                  f"{info[sizes[-1]]['games_kept'] / tot[sizes[-1]]:,.0f} | |")
    return md


def core_table(S, cores, n, jobs) -> list[str]:
    c0, c1 = cores[0], cores[-1]
    md = [f"| Job | {' | '.join(f'{c} core' + ('s' if c > 1 else '') for c in cores)} | Speed-up at {c1} | "
          f"Cores busy at {c1} | Serial share | Peak memory at {c1} |",
          "|---|" + "---:|" * (len(cores) + 4)]
    for j in jobs:
        cells = [secs(S.get((j, n, c), {}).get("wall_s")) for c in cores]
        a, b = S.get((j, n, c0)), S.get((j, n, c1))
        sp = a["wall_s"] / b["wall_s"] * c0 if a and b else None
        kf = karp_flatt(sp, c1) if sp else None
        busy = f"{b['cpu_s'] / b['wall_s']:.1f}" if b and b.get("cpu_s") else "–"
        mem = f"{b['peak_mem_mb'] / 1024:.1f} GB" if b and b.get("peak_mem_mb") else "–"
        md.append(f"| {NAMES[j]} | {' | '.join(cells)} | {'–' if sp is None else f'{sp:.1f}×'} | {busy} | "
                  f"{serial_text(kf)} | {mem} |")
    tot = {c: sum(S[(j, n, c)]["wall_s"] for j in jobs) if all((j, n, c) in S for j in jobs) else None for c in cores}
    if all(tot.values()):
        sp = tot[c0] / tot[c1] * c0
        kf = karp_flatt(sp, c1)
        md.append(f"| **Pipeline** | {' | '.join(f'**{secs(tot[c])}**' for c in cores)} | **{sp:.1f}×** | | "
                  f"{serial_text(kf)} | |")
    return md


# ---------------------------------------------------------------- the page

def write(rows: list[dict], host: dict, io: dict | None = None, size_cores: int = 6) -> None:
    io = io or {}
    DOCS.mkdir(exist_ok=True)
    by_fs: dict[str, list[dict]] = {}
    for r in rows:
        by_fs.setdefault(r.get("fs") or "unknown", []).append(r)
    sums = {fs: s for fs, s in ((fs, summarize(rs)) for fs, rs in by_fs.items()) if s}
    if not sums:
        print("no successful runs in bench/results.jsonl yet")
        return
    primary = "ext4" if "ext4" in sums else next(iter(sums))
    slow = next((f for f in sums if f != primary), None)
    S = sums[primary]
    n_max = max(n for _, n, _ in S)
    sizes = sorted({n for j, n, c in S if c == size_cores})
    cores = sorted({c for j, n, c in S if n == n_max})
    jobs_sz = [j for j in JOBS if any((j, n, size_cores) in S for n in sizes)]
    jobs_c = [j for j in JOBS if any((j, n_max, c) in S for c in cores)]
    info = {n: next(v for (j, nn, c), v in S.items() if nn == n) for n in {n for _, n, _ in S}}
    dates = sorted({r["ts"][:10] for r in rows if r.get("ts")})
    cpu = (host.get("cpu_model") or "").replace("(R)", "").replace("(TM)", "")
    note = next((v for k, v in CPU_NOTES.items() if k in cpu), None)
    spark = (host.get("spark") or "Spark").split(" (")[0]
    ok_rows = [r for r in rows if r.get("ok")]
    md = [
        "# Batch layer scaling benchmark", "",
        "<!-- generated by tools/benchmark.py (tools/bench_report.py) from bench/results.jsonl: "
        "edit those, not this file -->",
        "",
        "How the batch jobs' run time changes with the amount of data, with the number of cores Spark gets, and with "
        "the disk the data lake is on.", "",
        f"**Machine.** The project laptop{f' ({cpu}: {note})' if note else f' ({cpu})' if cpu else ''}, "
        f"{host.get('mem_gb', '?')} GB of memory for Docker Desktop's VM (Windows 11), {spark}. "
        f"Spark runs in local mode (`local[N]`: one JVM with N task slots), driver memory "
        f"{ok_rows[-1].get('driver_memory', '3g')}, {ok_rows[-1].get('shuffle_partitions', 24)} shuffle partitions. "
        f"Measured {' and '.join(dates)}.", "",
        "**Data.** Each month is what the stream filter kept from the first 1M games of that month's Lichess dump: "
        "the games Lichess analysed plus a small calibration sample, in 5–6 zstd chunks. Sizes are the first 1, 2 "
        "and 3 months (April to June 2026):", "",
        "| Months | Games scanned | Games kept | Moves | Chunks | Compressed input |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for n in sorted(info):
        v = info[n]
        moves = next((s["rows"].get("moves") for (j, nn, c), s in S.items() if nn == n and j == "j1"
                      and s["rows"].get("moves")), None)
        md.append(f"| {n} | {millions(v['games_scanned'])} | {v['games_kept']:,} | "
                  f"{'–' if moves is None else f'{moves:,}'} | {v['chunks']} | {v['input_mb']:.0f} MB |")
    repeated = sorted({(fs, k) for fs, s in sums.items() for k, v in s.items() if v["n"] > 1},
                      key=lambda t: (t[0] != primary, t))   # the primary disk first
    rep_cores = sorted({k[2] for _, k in repeated})
    rep_txt = (" and ".join(f"{c}-core" for c in rep_cores) if len(rep_cores) <= 2
               else ", ".join(f"{c}-core" for c in rep_cores))
    md += ["",
           "**Method.** Each job runs as its own `spark-submit`, in pipeline order J1 → J3 → J4 → J5 (J2, the "
           "Stockfish gap-fill, is left out: its cost is set by its node budget, not by Spark), and writes to its own "
           "lake and models folder, never the real ones. The chunks are read once before the runs, so they come from "
           "the page cache. Times are wall-clock for the whole `spark-submit`, JVM start included. CPU time and peak "
           "memory come from the container's cgroup counters (memory = process memory, without the file cache). "
           "Each configuration ran once" + (f", except the {rep_txt} runs, measured more than once to see the spread "
                                            "(the tables show the median; with two runs, their mean)"
                                            if repeated else "") + ".", ""]
    md += ["| Job | What it does |", "|---|---|"] + [f"| {NAMES[j]} | {WHAT[j]} |" for j in JOBS] + [""]
    sec = 0

    # ---- the disk
    if slow:
        F = sums[slow]
        c = size_cores
        both = [j for j in JOBS if (j, n_max, c) in S and (j, n_max, c) in F]
        if both:
            sec += 1
            gb = f"{info[n_max]['games_scanned'] / 1e6:.0f}M"
            md += [f"## {sec}. Where the lake lives: Windows folder or Docker volume", "",
                   f"The first runs kept the benchmark lake in {FS_LONG.get(slow, slow)}, like the real "
                   f"pipeline's `data/lake`. The same jobs on {FS_LONG.get(primary, primary)}, {gb} games scanned, "
                   f"{c} cores:", ""]
            rws = [{"name": NAMES[j], "job": j, "fast": S[(j, n_max, c)]["wall_s"], "slow": F[(j, n_max, c)]["wall_s"]}
                   for j in both]
            worst = max(rws, key=lambda r: r["slow"] / r["fast"])
            alt = (f"Run time of each job with the lake on the {FS_LABEL.get(slow, slow)} and on a "
                   f"{FS_LABEL.get(primary, primary)}. {worst['name']} is {worst['slow'] / worst['fast']:.1f} "
                   "times slower on the Windows folder.")
            # the chart shows the jobs only: the pipeline's total would squeeze the short jobs into one dot
            save("bench_disk", lambda t: dumbbell_chart(
                rws, theme=t, title=f"Run time by disk, {gb} games scanned, {c} cores", desc=alt,
                slow=FS_LABEL.get(slow, slow), fast=FS_LABEL.get(primary, primary), x_label="run time (s)"))
            if len(both) == len(JOBS):
                rws = rws + [{"name": "Pipeline", "job": None, "fast": sum(r["fast"] for r in rws),
                              "slow": sum(r["slow"] for r in rws)}]
            md += [picture("bench_disk", alt), ""]
            md += [f"| Job | {FS_LABEL.get(slow, slow)} | {FS_LABEL.get(primary, primary)} | Slower by | "
                   f"Cores busy ({FS_LABEL.get(slow, slow)}) | Cores busy ({FS_LABEL.get(primary, primary)}) |",
                   "|---|---:|---:|---:|---:|---:|"]
            for r in rws:
                j = r["job"]
                busy = ["–", "–"]
                if j:
                    busy = [f"{sm[(j, n_max, c)]['cpu_s'] / sm[(j, n_max, c)]['wall_s']:.1f}"
                            if sm[(j, n_max, c)].get("cpu_s") else "–" for sm in (F, S)]
                b = "**" if not j else ""
                md.append(f"| {b}{r['name']}{b} | {secs(r['slow'])} | {secs(r['fast'])} | "
                          f"{r['slow'] / r['fast']:.1f}× | {busy[0]} | {busy[1]} |")
            md += [""]
            if slow in io and primary in io:
                a, b = io[slow], io[primary]
                md += ["What a file operation costs on each (`tools/benchmark.py` probes it before the runs):", "",
                       f"| | {FS_LABEL.get(slow, slow)} | {FS_LABEL.get(primary, primary)} |", "|---|---:|---:|",
                       f"| Write 256 MB | {a['write_mb_s']:,} MB/s | {b['write_mb_s']:,} MB/s |",
                       f"| Read it back | {a['read_mb_s']:,} MB/s | {b['read_mb_s']:,} MB/s |",
                       f"| Create and delete a small file | {a['small_file_ms']:.2f} ms | "
                       f"{b['small_file_ms']:.2f} ms |",
                       f"| `stat` a file | {a['stat_ms']:.3f} ms | {b['stat_ms']:.3f} ms |", ""]
            md += _disk_findings(rws, F, S, n_max, c, io.get(slow), io.get(primary))

    # ---- data size
    if len(sizes) >= 2 and jobs_sz:
        sec += 1
        md += [f"## {sec}. Run time as the data grows ({FS_LABEL.get(primary, primary)}, {size_cores} cores)", ""]
        months_txt = ", ".join(str(n) for n in sizes[:-1]) + f" and {sizes[-1]}"
        md += [f"Data scaling: the same {size_cores} cores on the first {months_txt} months. A job whose work only "
               "grows with the data draws a line that points back to zero; where a line points higher, the "
               "difference is a fixed cost.", ""]
        series, ymax_v = [], 0.0
        for j in jobs_sz:
            pts = [(info[n]["games_scanned"] / 1e6, S[(j, n, size_cores)]["wall_s"]) for n in sizes
                   if (j, n, size_cores) in S]
            last = S[(j, sizes[-1], size_cores)] if (j, sizes[-1], size_cores) in S else None
            ymax_v = max([ymax_v] + [y for _, y in pts])
            series.append({"job": j, "name": NAMES[j], "end": secs(pts[-1][1]),
                           "sub": f"{last['games_kept'] / last['wall_s']:,.0f} games kept per s" if last else "",
                           "points": [(x, y, f"{NAMES[j]}: {x:.0f}M games scanned, {y:,.0f} s") for x, y in pts]})
        top, step = nice_max(ymax_v)
        x_max = max(info[n]["games_scanned"] for n in sizes) / 1e6
        biggest = max(jobs_sz, key=lambda j: S.get((j, sizes[-1], size_cores), {}).get("wall_s", 0))
        alt = (f"Run time of each batch job for 1M to {x_max:.0f}M games scanned at {size_cores} cores, lake on a "
               f"{FS_LABEL.get(primary, primary)}. {NAMES[biggest]} takes longest.")
        save("bench_sizes", lambda t: line_chart(
            series, theme=t, title=f"Run time vs data size, {size_cores} cores", desc=alt,
            x_label="games scanned (millions)", y_label="run time (s)",
            x_ticks=[info[n]["games_scanned"] / 1e6 for n in sizes], x_max=x_max * 1.04, y_max=top,
            y_ticks=[step * k for k in range(0, int(round(top / step)) + 1)],
            x_fmt=lambda v: f"{v:.0f}M", y_fmt=lambda v: f"{v:,.0f}"))
        md += [picture("bench_sizes", alt), ""]
        md += size_table(S, sizes, size_cores, jobs_sz, info)
        md += ["", "*Fixed + per 1M scanned* is a straight-line fit through the points: the first number is the cost "
               "that does not grow with the data (JVM and Spark start-up, reading small tables, writing outputs), the "
               f"second what each extra million games scanned adds. With {len(sizes)} points a line, a first number "
               "near zero (or just below it) means a fixed cost too small to measure.", ""]
        md += _size_findings(S, sizes, size_cores, jobs_sz, info)

    # ---- cores
    if len(cores) >= 2 and jobs_c:
        sec += 1
        n = n_max
        gb = f"{info[n]['games_scanned'] / 1e6:.0f}M"
        md += [f"## {sec}. Run time as Spark gets more cores ({FS_LABEL.get(primary, primary)}, "
               f"{gb} games scanned)", ""]
        base_c, c_max = cores[0], cores[-1]
        md += [f"Strong scaling: the same {gb} games scanned on {', '.join(str(c) for c in cores[:-1])} and {c_max} "
               "cores. " + ("The speed-up is the 1-core run time divided by the N-core one; the dashed line is the "
                            "ideal, N times faster on N cores." if base_c == 1 else
                            f"The speed-up counts the {base_c}-core run as {base_c}× (ideal) and compares the "
                            "others with it; the dashed line is the ideal, N times faster on N cores."), ""]
        series = []
        for j in jobs_c:
            if (j, n, base_c) not in S:
                continue
            t1 = S[(j, n, base_c)]["wall_s"]
            pts = [(c, t1 / S[(j, n, c)]["wall_s"] * base_c) for c in cores if (j, n, c) in S]
            series.append({"job": j, "name": NAMES[j], "end": f"{pts[-1][1]:.1f}×",
                           "points": [(c, sp, f"{NAMES[j]}: {c} cores, {S[(j, n, c)]['wall_s']:,.0f} s, "
                                               f"{sp:.2f}× the speed of {base_c} core{'s' if base_c > 1 else ''}")
                                      for c, sp in pts]})
        alt = (f"Speed-up of each batch job from {base_c} to {c_max} cores on {gb} games scanned, against the ideal "
               "straight line.")
        save("bench_cores", lambda t: line_chart(
            series, theme=t, title=f"Speed-up vs cores, {gb} games scanned", desc=alt,
            x_label="cores (Spark local[N])", y_label=f"speed-up vs {base_c} core",
            x_ticks=cores, x_max=c_max * 1.04, y_max=c_max, y_ticks=list(range(0, c_max + 1, 2)),
            x_fmt=lambda v: f"{v:g}", y_fmt=lambda v: f"{v:g}×",
            ref={"points": [(0, 0), (c_max, c_max)], "label": f"ideal: {c_max}× on {c_max} cores", "legend": "ideal"}))
        md += [picture("bench_cores", alt), ""]
        md += core_table(S, cores, n, jobs_c)
        md += ["", "*Cores busy* is CPU time ÷ wall time (all processes in the container: the JVM and its Python "
               "workers). *Serial share* is the Karp–Flatt metric, (1/S − 1/p) / (1 − 1/p) for speed-up S on p cores: "
               "the share of the work that behaves as if it could not run in parallel (start-up, driver-side code, "
               "waiting for the slowest task of each stage).", ""]
        md += _core_findings(S, cores, n, jobs_c, info, note)

    # ---- the slow disk's own numbers
    if slow:
        F = sums[slow]
        fsz = sorted({n for j, n, c in F if c == size_cores})
        fco = sorted({c for j, n, c in F if n == n_max})
        finfo = {n: next(v for (j, nn, c), v in F.items() if nn == n) for n in {n for _, n, _ in F}}
        if len(fsz) >= 2 or len(fco) >= 2:
            sec += 1
            md += [f"## {sec}. The same runs on the {FS_LABEL.get(slow, slow)}", ""]
            if len(fsz) >= 2:
                md += [f"Data size, {size_cores} cores:", ""]
                md += size_table(F, fsz, size_cores, [j for j in JOBS if any((j, k, size_cores) in F for k in fsz)],
                                 finfo) + [""]
            if len(fco) >= 2:
                md += [f"Cores, {finfo[n_max]['games_scanned'] / 1e6:.0f}M games scanned:", ""]
                md += core_table(F, fco, n_max, [j for j in JOBS if any((j, n_max, k) in F for k in fco)]) + [""]

    if repeated:
        md += ["**Repeated runs** (wall time of each run):", "", "| Job | Disk | Cores | Runs |", "|---|---|---:|---|"]
        for fs, (j, n, c) in repeated:
            md.append(f"| {NAMES[j]} | {FS_LABEL.get(fs, fs)} | {c} | "
                      f"{', '.join(secs(x) for x in sums[fs][(j, n, c)]['runs'])} |")
        parts = []
        for fs in sorted({fs for fs, _ in repeated}, key=lambda f: f != primary):
            reps = [(k, sums[fs][k]) for f, k in repeated if f == fs]
            k, v = max(reps, key=lambda kv: kv[1]["max_s"] / kv[1]["min_s"])
            gap = v["max_s"] / v["min_s"] - 1
            parts.append(f"by up to {gap:.0%} on the {FS_LABEL.get(fs, fs)}"
                         + (f" ({NAMES[k[0]]} on {plural(k[2], 'core')}: {', '.join(secs(x) for x in v['runs'])})"
                            if gap >= 0.15 else ""))
        three = any(sums[fs][k]["n"] >= 3 for fs, k in repeated)
        md += ["", f"Runs of the same configuration differ {and_list(parts)}."
               + (" The tables use the median, so with three runs a single slow one does not move them." if three
                  else ""), ""]

    md += ["## Reproduce", "",
           "Stop the live and search services first (the runs want the memory; MongoDB stays up for the labels):", "",
           "```bash",
           "docker compose stop streaming eval-workers producers kafka kibana elasticsearch",
           "# lake on a Docker volume (make bench), then 6 and 8 cores a second time",
           "docker compose run --rm -v cheater-hunter-bench:/bench jobs python -m tools.benchmark --bench-dir /bench",
           "docker compose run --rm -v cheater-hunter-bench:/bench jobs python -m tools.benchmark "
           "--bench-dir /bench --plan cores --core-list 6 8 --repeat 2",
           "# lake in data/bench, the Windows folder",
           "docker compose run --rm jobs python -m tools.benchmark",
           "docker compose run --rm jobs python -m tools.benchmark --plan cores --core-list 6 8 --repeat 2",
           "docker compose run --rm jobs python -m tools.benchmark --plan cores --core-list 8 --repeat 3",
           "# only rewrite this page (make bench-report)",
           "docker compose run --rm --no-deps jobs python -m tools.benchmark --report",
           "```", "",
           "Each job run appends a line to `bench/results.jsonl` (the raw numbers behind this page, with the "
           "filesystem it ran on); `bench/io.json` holds the disk probes and `bench/host.json` the machine. A stopped "
           "benchmark resumes where it was. Logs of each run are in `data/bench/logs/`.", ""]
    (DOCS / "benchmark.md").write_text("\n".join(md), encoding="utf-8")
    print(f"wrote {DOCS / 'benchmark.md'} and its charts")


# ---------------------------------------------------------------- findings (computed from the numbers)

def _disk_findings(rws, F, S, n, c, io_slow, io_fast) -> list[str]:
    out = ["**What it shows**", ""]
    jobs = [r for r in rws if r["job"]]
    worst = max(jobs, key=lambda r: r["slow"] / r["fast"])
    total = next((r for r in rws if not r["job"]), None)
    if total:
        out.append(f"- The whole pipeline takes {secs(total['slow'])} with the lake on the Windows folder and "
                   f"{secs(total['fast'])} on the Docker volume: {total['slow'] / total['fast']:.1f}× slower, "
                   "with the same code, data and cores.")
    j = worst["job"]
    busy_s = F[(j, n, c)]["cpu_s"] / F[(j, n, c)]["wall_s"] if F[(j, n, c)].get("cpu_s") else None
    busy_f = S[(j, n, c)]["cpu_s"] / S[(j, n, c)]["wall_s"] if S[(j, n, c)].get("cpu_s") else None
    line = f"- {worst['name']} suffers most ({worst['slow'] / worst['fast']:.1f}×)"
    if busy_s and busy_f:
        line += (f": on the Windows folder only {busy_s:.1f} cores are busy on average against {busy_f:.1f} on the "
                 "volume, so its tasks spend most of their time waiting for files, not computing")
    out.append(line + ".")
    if io_slow and io_fast:
        out.append(f"- The Windows folder reaches Docker's VM through the 9p file-sharing protocol, mounted with "
                   f"`dirsync`: every open, `stat`, create and rename is a round trip to Windows. A `stat` costs "
                   f"{io_slow['stat_ms']:.3f} ms there against {io_fast['stat_ms']:.3f} ms on the volume, a small file "
                   f"{io_slow['small_file_ms']:.2f} ms against {io_fast['small_file_ms']:.2f} ms. Reading and writing "
                   "Parquet is made of such operations: every task reads its row groups with many small range reads, "
                   "writes its own file under `_temporary`, and the job commit renames every file into place (dynamic "
                   "partition overwrite moves whole partition folders once more).")
    out.append("- So on this laptop the lake belongs on a Docker volume (or the WSL file system) rather than in a "
               "Windows folder; the trade-off is that the files are then inside Docker's VM disk, out of reach of "
               "Windows tools. The remaining sections use the volume, to show Spark itself.")
    out.append("")
    return out


def _size_findings(S, sizes, c, jobs, info) -> list[str]:
    out = ["**What it shows**", ""]
    n0, n1 = sizes[0], sizes[-1]
    grow = info[n1]["games_scanned"] / info[n0]["games_scanned"]
    for j in jobs:
        a, b = S.get((j, n0, c)), S.get((j, n1, c))
        if not (a and b):
            continue
        r = b["wall_s"] / a["wall_s"]
        f = fit_line([(info[n]["games_scanned"] / 1e6, S[(j, n, c)]["wall_s"]) for n in sizes if (j, n, c) in S])
        fixed = f[0] if f else None
        share = fixed / b["wall_s"] if fixed and fixed > 0 else None
        if share and share >= 0.75:
            how = (f"hardly grows ({r:.1f}× for {grow:.0f}× the games): most of its {secs(b['wall_s'])} is a fixed "
                   "cost, JVM and Spark start-up and reading small tables")
        elif r < grow * 0.8:
            how = (f"grows slower than the data ({r:.1f}× for {grow:.0f}× the games)"
                   + (f": about {fixed:,.0f} s of it is a fixed cost, {share:.0%} of the {n1}-month run"
                      if share else ""))
        elif r > grow * 1.15:
            how = f"grows faster than the data ({r:.1f}× for {grow:.0f}× the games)"
        else:
            how = f"grows in step with the data ({r:.1f}× for {grow:.0f}× the games)"
        out.append(f"- **{NAMES[j]}** {how}.")
    if "j1" in jobs:
        per = chunk_sizes(info[n1]["months"]) if info[n1].get("months") else None
        if per:
            full, rem = full_chunks(per)
            what = f"{full} full chunks" + (" (and a small remainder in some months)" if rem else "")
        else:
            what = f"{info[n1].get('max_chunks_per_month') or 6} chunks at most"
        out.append(f"- J1 parses one month at a time, and a month is {what}: one Spark task per chunk, because a zstd "
                   "file cannot be split. So each extra month adds about the same time, whatever the number of cores.")
    out.append("")
    return out


def plural(k: int, word: str) -> str:
    return f"{k} {word}{'' if k == 1 else 's'}"


def and_list(items) -> str:
    items = [str(x) for x in items]
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _core_findings(S, cores, n, jobs, info, cpu_note) -> list[str]:
    out = ["**What it shows**", ""]
    c0, c1 = cores[0], cores[-1]
    sizes = chunk_sizes(info[n]["months"]) if info[n].get("months") else None
    chunks, remainder = full_chunks(sizes) if sizes else (info[n].get("max_chunks_per_month") or 6, False)
    for j in jobs:
        have = [c for c in cores if (j, n, c) in S]
        a, b = S.get((j, n, c0)), S.get((j, n, c1))
        if not (a and b) or len(have) < 2:
            continue
        walls = {c: S[(j, n, c)]["wall_s"] for c in have}
        cpu = {c: S[(j, n, c)]["cpu_s"] for c in have if S[(j, n, c)].get("cpu_s")}
        sp = a["wall_s"] / b["wall_s"] * c0
        same = max(walls.values()) < 1.15 * min(walls.values())
        if same:
            line = (f"- **{NAMES[j]}** takes about the same time on any number of cores "
                    f"({min(walls.values()):,.0f}–{max(walls.values()):,.0f} s)")
        else:
            line = f"- **{NAMES[j]}**: {sp:.1f}× faster on {c1} cores than on {c0}"
            if c1 in cpu:
                line += f", with {cpu[c1] / walls[c1]:.1f} cores busy on average"
            best_c = min(have, key=walls.get)
            if best_c != c1 and walls[c1] > 1.05 * walls[best_c]:
                line += f"; it is fastest at {plural(best_c, 'core')} ({walls[best_c]:,.0f} s)"
        if j == "j1":
            line += (". A zstd file cannot be split, so J1 gives Spark one task per chunk, and it parses the months "
                     f"one after another. A month is {chunks} full chunks"
                     + (" (and a small remainder in some months)" if remainder else "")
                     + f", so at most {chunks} parsing tasks run at once")
            if sizes and c0 == 1 and len(have) >= 3:
                rest, t1 = have[1:], parse_time(sizes, 1)
                bound = and_list(f"{t1 / parse_time(sizes, c):.1f}×" for c in rest)
                got = and_list(f"{walls[c0] / walls[c]:.1f}×" for c in rest)
                two = max((c for c in rest if math.ceil(chunks / c) == 2), default=None)
                line += (f". If a task takes time in proportion to its chunk's size, parsing could at best run {bound} "
                         f"faster on {and_list(rest)} cores than on 1"
                         + (f" ({two} cores need two rounds of tasks for a month, {chunks} cores one)" if two else "")
                         + f"; the whole job measured {got}: the same steps, lower where the extra cores are slower "
                         "ones and where the rest of the job gains less")
            line += (". More, smaller chunks (the stream filter's `--chunk-mb`) or parsing all months in one stage "
                     "would let it use more cores")
        elif not same and j != "j5":
            flat = min(c for c in have if walls[c] <= 1.1 * walls[c1])
            if flat < c1 and flat in cpu and c1 in cpu and cpu[c1] > 1.15 * cpu[flat]:
                line += (f"; from {flat} cores on it hardly gains ({walls[flat]:,.0f} s → {walls[c1]:,.0f} s) though "
                         f"more cores are busy: the same work takes more CPU time ({cpu[flat]:,.0f} CPU-seconds on "
                         f"{flat} cores, {cpu[c1]:,.0f} on {c1})")
        if j == "j5":
            line += (". Most of J5 runs on the driver, outside Spark: LightGBM (the GBT and the swarm's members) "
                     "picks its own thread count, all the machine's CPUs whatever `local[N]` says, and the Isolation "
                     "Forest uses one core. Only reading the features and the MLlib GBT follow Spark's cores: even the "
                     "1-core run gives LightGBM every CPU, so this line shows what the Spark parts gain, not the job")
        elif j == "j4":
            line += ". J4 is small: JVM and Spark start-up are most of its run"
        elif j == "j3":
            line += (". J3 cuts each month into 96 hash buckets of games, so it never runs short of tasks; start-up, "
                     "reading and writing do not shrink with more cores")
        out.append(line + ".")
    if cpu_note:
        line = (f"- The CPU has {cpu_note}. Up to 4 busy cores run on performance cores; beyond that, tasks land on "
                "efficiency cores (slower) or share a performance core's two threads, so each extra core is worth "
                "less, and a stage waits for its slowest task.")
        lo = [S[(j, n, c0)].get("cpu_s") for j in jobs if (j, n, c0) in S]
        hi = [S[(j, n, c1)].get("cpu_s") for j in jobs if (j, n, c1) in S]
        if len(lo) == len(hi) == len(jobs) and all(lo) and all(hi) and sum(hi) > 1.15 * sum(lo):
            line += (f" The CPU time agrees: the same work took {sum(lo):,.0f} CPU-seconds over the {len(jobs)} jobs "
                     f"on {plural(c0, 'core')} and {sum(hi):,.0f} on {c1}.")
        out.append(line)
    out.append("")
    return out
