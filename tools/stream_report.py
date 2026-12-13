"""Writes docs/stream_benchmark.md and its charts from bench/stream_results.jsonl (see tools/stream_bench.py).

The load runs are labelled by the code and setup under test (baseline: the streaming job as it was;
optimized: after the changes in section 3; volume: the same with Spark's checkpoints and the archive
on a Docker volume; partial: with the game query's changes only, and es-spark: with every change but the
last, both quoted in the text). The report takes
the latest run of each label. Charts come in a light and a dark
version (the page picks one with prefers-color-scheme): the versions use slots 1-3 of the reference
categorical palette, the stages slots 4-8, so no colour means two things on the page; both sets were
checked with the dataviz palette validator in both modes. The tables under each chart hold every
number the chart shows.

    python -m tools.stream_bench report
"""
from __future__ import annotations

import html
import math
from datetime import datetime, timezone

from common import features as F
from tools.bench_report import (
    DOCS,
    SHAPES,
    THEMES,
    _head,
    _legend_marker,
    _line,
    _marker,
    _spread,
    _text,
    fit_line,
    nice_max,
    picture,
    save,
)

LABELS = {"baseline": "Before", "optimized": "After", "volume": "After, state on a volume",
          "partial": "After the game query's changes only",
          "es-spark": "After, but Elasticsearch still written through Spark"}
ORDER = ["baseline", "optimized", "volume"]   # the versions in the charts and tables
SLOTS = {"light": ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"],
         "dark": ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"]}
# a micro-batch of the game query, in five parts (the stage names are the ones the streaming job records)
GROUPS = [("archive", "Parquet archive", ["archive"]),
          ("spark", "Spark: read the batch, checkpoint", ["empty", "collect", "model", "_checkpoint"]),
          ("mongo", "MongoDB reads and writes", ["state", "score_read", "score_write"]),
          ("score", "Features and model", ["score_compute"]),
          ("out", "Elasticsearch and Kafka", ["es", "kafka"])]


def latest(rows: list[dict], mode: str) -> dict[str, dict]:
    """The latest run of each known label (other labels, such as a smoke test, are left out)."""
    out = {}
    for r in rows:
        if r.get("mode") == mode and r.get("label") in LABELS:
            out[r["label"]] = r
    return out


def secs(v: float | None, digits: int = 1) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "–"
    return f"{v:,.{digits}f} s"


def num(v: float | None, digits: int = 0) -> str:
    return "–" if v is None else f"{v:,.{digits}f}"


def whole(v: float) -> str:
    """Whole seconds, halves rounded up (f"{8.5:.0f}" gives "8": Python rounds halves to even)."""
    return f"{math.floor(v + 0.5):,} s"


def within(v: float) -> str:
    """An upper bound in whole seconds: 95% of moves within 8.5 s is said as within 9 s."""
    return f"{math.ceil(v):,} s"


def batch_time(q: dict) -> float | None:
    """Mean seconds per micro-batch of one query, as the stage charts add it up: Spark's whole trigger (our
    function, plus writing the offset and commit logs, planning and scheduling). The two means come from
    slightly different sets of micro-batches, so the larger is taken."""
    vals = [v for v in (q.get("batch_s"), q.get("trigger_s")) if v is not None]
    return max(vals) if vals else None


def stage_parts(step: dict) -> dict[str, float]:
    """Seconds per game micro-batch in each group; the checkpoint part is Spark's trigger time beyond our
    own function (writing the offset and commit logs, planning, scheduling)."""
    g = step["games"]
    st = dict(g.get("stages") or {})
    if g.get("trigger_s") is not None and g.get("batch_s") is not None:
        st["_checkpoint"] = max(0.0, g["trigger_s"] - g["batch_s"])
    return {key: sum(st.get(k) or 0.0 for k in keys) for key, _, keys in GROUPS}


# ---------------------------------------------------------------- charts

def latency_chart(runs: dict[str, dict], theme: str, stat: str = "p95") -> str:
    """Latency (p95) against the number of games at once, one line per version; log scale on both axes."""
    T, C = THEMES[theme], SLOTS[theme]
    longest = max(len(LABELS[lab]) for lab in ORDER if lab in runs) + 6   # "<label> 126 s" at the line's end
    width, height, ml, mr, mt, mb = 720, 420, 64, max(150, int(24 + 6.6 * longest)), 64, 52
    pw, ph = width - ml - mr, height - mt - mb
    series = []
    for k, label in ((ORDER.index(lab), lab) for lab in ORDER if lab in runs):   # a version keeps its colour
        pts = [(s["n"], s["games"]["latency"][stat]) for s in runs[label]["steps"] if s["games"]["latency"]]
        series.append((k, label, pts))
    xs = sorted({n for _, _, pts in series for n, _ in pts})
    ys = [y for _, _, pts in series for _, y in pts]
    steps = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000)
    lo_y = max([v for v in steps if v <= min(ys) / 1.05] or [1])
    hi_y = min([v for v in steps if v >= max(ys) * 1.05] or [steps[-1]])
    x0, x1 = math.log(xs[0]), math.log(xs[-1])

    def X(n):
        return ml + (math.log(n) - x0) / (x1 - x0) * pw if x1 > x0 else ml + pw / 2

    def Y(v):
        return mt + ph - (math.log10(max(v, lo_y)) - math.log10(lo_y)) / (math.log10(hi_y) - math.log10(lo_y)) * ph

    title = "Latency from a move to its game's new score, by number of live games"
    desc = "; ".join(f"{LABELS[lab]}: " + ", ".join(f"{n} games {y:.1f} s" for n, y in pts) for _, lab, pts in series)
    o = _head(width, height, title, desc, T)
    lx = ml
    for k, lab, _ in series:
        o.append(_legend_marker(SHAPES[k], lx + 5, 22, C[k]))
        o.append(f'<text x="{lx + 15}" y="26" font-size="12.5" fill="{T["text"]}">{html.escape(LABELS[lab])}</text>')
        lx += 34 + 7.0 * len(LABELS[lab])
    o.append(_text(ml - 56, mt - 16, f"latency, {stat} (log scale)", T["muted"]))
    ticks = [v for v in steps if lo_y <= v <= hi_y]
    for v in ticks:
        o.append(_line(ml, Y(v), ml + pw, Y(v), T["grid"]))
        o.append(_text(ml - 8, Y(v) + 4, f"{v:g} s", T["muted"], anchor="end"))
    o.append(_line(ml, mt + ph, ml + pw, mt + ph, T["axis"]))
    for n in xs:
        o.append(_line(X(n), mt + ph, X(n), mt + ph + 4, T["axis"]))
        o.append(_text(X(n), mt + ph + 19, f"{n:,}", T["muted"], anchor="middle"))
    o.append(_text(ml + pw / 2, height - 10, "games played at once, at real speed (log scale)", T["muted"],
                   anchor="middle"))
    # the trigger interval: no move waits less than this for its micro-batch to start
    o.append(f'<line x1="{ml}" y1="{Y(5):.1f}" x2="{ml + pw}" y2="{Y(5):.1f}" stroke="{T["muted"]}" '
             'stroke-width="1.5" stroke-dasharray="6 4"/>')
    label_w = 180   # about the label's width: put it at the end where the lines stay highest above it

    def lowest(x_from: float, x_to: float) -> float:
        vals = [y for _, _, pts in series for n, y in pts if x_from - 8 <= X(n) <= x_to + 8]
        return min(vals, default=float("inf"))

    if lowest(ml, ml + label_w) > lowest(ml + pw - label_w, ml + pw):
        o.append(_text(ml + 4, Y(5) - 6, "a micro-batch starts every 5 s", T["muted"]))
    else:
        o.append(_text(ml + pw - 4, Y(5) - 6, "a micro-batch starts every 5 s", T["muted"], anchor="end"))
    ends = []
    for k, lab, pts in series:
        line = " ".join(f"{X(n):.1f},{Y(v):.1f}" for n, v in pts)
        o.append(f'<polyline points="{line}" fill="none" stroke="{C[k]}" stroke-width="2" stroke-linejoin="round"/>')
        ends.append((X(pts[-1][0]), Y(pts[-1][1]), k, lab, pts[-1]))
    for k, lab, pts in series:
        for n, v in pts:
            o.append(_marker(SHAPES[k], X(n), Y(v), C[k], T["surface"], f"{LABELS[lab]}: {n} games, {stat} {v:.1f} s"))
    label_y = _spread([e[1] + 4 for e in ends], mt + 4, mt + ph, 16)
    for (ex, ey, _k, lab, (_n, v)), ty in zip(ends, label_y, strict=True):
        tx = ml + pw + 14
        o.append(_line(ex + 7, ey, tx - 3, ty - 4, T["muted"]))
        o.append(_text(tx, ty, f'{html.escape(LABELS[lab])} <tspan font-weight="600">{whole(v)}</tspan>', T["text"],
                       size=12.5))
    o.append("</svg>")
    return "\n".join(o)


def stage_rows(runs: dict[str, dict], cases: list[tuple[str, str, int]]) -> list[tuple[str, dict]]:
    """(row label, seconds per stage group) for each (label, version, games at once) that was measured."""
    return [(name, stage_parts(step)) for name, lab, n in cases if (step := _step(runs.get(lab), n))]


def stage_chart(rows: list[tuple[str, dict]], theme: str, title: str) -> str:
    """One horizontal bar per row: the mean time of a game micro-batch, split into stage groups."""
    T, C = THEMES[theme], SLOTS[theme][3:8]
    ml = max(120, int(22 + 6.9 * max(len(name) for name, _ in rows)))
    width, row_h, mr, mt, mb = 720, 46, 70, 84, 46
    height = mt + row_h * len(rows) + mb
    pw = width - ml - mr
    top, step_s = nice_max(max(sum(p.values()) for _, p in rows))

    def X(v):
        return ml + v / top * pw

    desc = "; ".join(f"{row}: " + ", ".join(f"{name} {p[key]:.2f} s" for key, name, _ in GROUPS)
                     for row, p in rows)
    o = _head(width, height, title, desc, T)
    left = min(ml, 64)   # where the latency chart's legend starts
    lx, ly = left, 22
    for i, (_, name, _) in enumerate(GROUPS):   # legend in two lines
        w = 26 + 6.9 * len(name)
        if lx + w > width - 10:
            lx, ly = left, ly + 20
        o.append(f'<rect x="{lx}" y="{ly - 6}" width="11" height="11" rx="2" fill="{C[i]}"/>')
        o.append(f'<text x="{lx + 16}" y="{ly + 4}" font-size="12.5" fill="{T["text"]}">{html.escape(name)}</text>')
        lx += w
    bottom = mt + row_h * len(rows)
    v = 0.0
    while v <= top + 1e-9:
        o.append(_line(X(v), mt - 8, X(v), bottom, T["grid"]))
        o.append(_text(X(v), bottom + 18, f"{v:g} s", T["muted"], anchor="middle"))
        v += step_s
    o.append(_text(ml + pw / 2, height - 10, "seconds per micro-batch (mean)", T["muted"], anchor="middle"))
    for r, (row, parts) in enumerate(rows):
        y = mt + row_h * r + 10
        h = row_h - 20
        o.append(_text(ml - 12, y + h / 2 + 4, html.escape(row), T["text"], size=12.5, anchor="end"))
        x = ml
        for i, (key, name, _) in enumerate(GROUPS):
            w = X(parts[key]) - ml
            if w <= 0.4:
                continue
            o.append(f'<rect x="{x:.1f}" y="{y}" width="{max(w - 2, 0.8):.1f}" height="{h}" rx="2" fill="{C[i]}">'
                     f'<title>{html.escape(row)}: {html.escape(name)} {parts[key]:.2f} s</title></rect>')
            x += w
        o.append(_text(x + 8, y + h / 2 + 4, f'<tspan font-weight="600">{sum(parts.values()):.1f} s</tspan>',
                       T["text"], size=12.5))
    o.append("</svg>")
    return "\n".join(o)


# ---------------------------------------------------------------- the page

def load_table(runs: dict[str, dict]) -> list[str]:
    out = ["| Version | Games at once | Events per s | Games per micro-batch | Micro-batch time | Latency p50 | "
           "p95 | max | Session micro-batch time |",
           "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for lab in ORDER:
        for s in runs.get(lab, {}).get("steps", []):
            g, ss, lat = s["games"], s["sessions"], s["games"]["latency"]
            out.append(f"| {LABELS[lab]} | {s['n']:,} | {num(s['events_per_s'], 1)} | {num(g['games'], 0)} | "
                       f"{secs(batch_time(g))} | {secs(lat.get('p50'))} | {secs(lat.get('p95'))} | "
                       f"{secs(lat.get('max'))} | {secs(batch_time(ss))} |")
    return out


def stage_table(rows: list[tuple[str, dict]], head: str = "Version") -> list[str]:
    out = [f"| {head} | " + " | ".join(name for _, name, _ in GROUPS) + " | Total |",
           "|---|" + "---:|" * (len(GROUPS) + 1)]
    for row, p in rows:
        out.append(f"| {row} | " + " | ".join(f"{p[k]:.2f} s" for k, _, _ in GROUPS) + f" | {sum(p.values()):.2f} s |")
    return out


def write(rows: list[dict]) -> None:
    runs = latest(rows, "load")
    faithful = latest(rows, "faithful")
    if not runs:
        raise SystemExit("no load runs in bench/stream_results.jsonl yet")
    any_run = next(iter(runs.values()))
    host, spark = any_run["host"], any_run["spark"]
    common_n = sorted(set.intersection(*[{s["n"] for s in r["steps"]} for r in runs.values()]))
    stage_n = common_n[-1] if common_n else any_run["steps"][-1]["n"]
    save("stream_latency", lambda t: latency_chart(runs, t))
    rows_a = stage_rows(runs, [(LABELS[lab], lab, stage_n) for lab in ORDER])
    save("stream_stages", lambda t: stage_chart(
        rows_a, t, f"Where a micro-batch of the game query spends its time, {stage_n} games at once"))
    top_n = max(s["n"] for s in runs.get("optimized", any_run)["steps"])
    rows_b = stage_rows(runs, [(f"{short}, {n:,} games", lab, n) for n in sorted({stage_n, top_n})
                               for lab, short in (("optimized", "After"), ("volume", "On a volume"))])
    zoom = top_n > stage_n and len(rows_b) >= 2
    if zoom:
        save("stream_stages_after", lambda t: stage_chart(
            rows_b, t, f"After the changes: a micro-batch of the game query at {stage_n} and {top_n:,} games"))
    dates = sorted({r["date"][:10] for r in [*runs.values(), *faithful.values()]})
    date = dates[0] if len(dates) == 1 else f"{dates[0]} to {dates[-1]}"

    lines = ["# Speed layer benchmark", "",
             "<!-- generated by tools/stream_bench.py (tools/stream_report.py) from bench/stream_results.jsonl: "
             "edit those, not this file -->", "",
             "How the streaming job (S1, `streaming/s1_live_scoring.py`) copes as the number of live games grows, "
             "where its time goes, and whether its numbers agree with the batch layer's.", "",
             f"**Machine.** The project laptop ({host['cpu_model']}, {host['cpus']} CPUs seen by Docker's VM, "
             f"{host['mem_gb']} GB of memory for it), {host['spark']}. The streaming job runs as the live service "
             f"does: Spark local mode with {spark['master'][6:-1]} cores (`{spark['master']}`), driver memory "
             f"{spark['driver_memory']}; Kafka (6 partitions), MongoDB and Elasticsearch in Docker beside it. "
             f"Measured {date}.", "",
             *intro(any_run), "",
             "## 1. Latency as the number of live games grows", "",
             picture("stream_latency", "Latency of the streaming job against the number of games played at once, "
                     "before and after the changes."), "",
             *load_table(runs), "",
             *load_findings(runs), "",
             "## 2. Where a micro-batch's time goes", "",
             picture("stream_stages", f"Mean time of a micro-batch of the game query at {stage_n} games at once, "
                     "split into stages, before and after the changes."), "",
             *stage_table(rows_a), "",
             *stage_notes(runs, stage_n), "",
             *([picture("stream_stages_after", f"Mean time of a micro-batch of the game query after the changes, "
                        f"at {stage_n} and {top_n:,} games at once, split into stages."), "",
                *stage_table(rows_b, "Version and load"), "",
                *limit_notes(runs, stage_n), ""] if zoom else []),
             "## 3. What changed", "",
             *changes(runs), "",
             "## 4. Does the stream agree with the batch layer?", "",
             *faithful_section(faithful, runs), "",
             "## Reproduce", "",
             *reproduce()]
    (DOCS / "stream_benchmark.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {DOCS / 'stream_benchmark.md'} and its charts")


def intro(run: dict) -> list[str]:
    return [
        "**Replay.** `tools/stream_bench.py` runs a second copy of the streaming job in a namespace of its own "
        "(`STREAM_NS=replay`: its own Kafka topics, checkpoints, archive, MongoDB collections and Elasticsearch "
        "indices, so the live system never sees it) and feeds it games from the June lake. The lake already holds "
        "every move's evaluation, so the replay sends `moves.evaluated` events itself: the live producers and the "
        "Stockfish workers take no part, and what is measured is the streaming job alone, from Kafka to MongoDB and "
        "Elasticsearch. A move is sent when it was played: its time from the game's start is rebuilt from the "
        "players' think times.", "",
        f"**Load test.** N games at once at real speed, drawn at random from June's games (whatever their time "
        f"control: about 44% blitz, 30% rapid, 23% bullet, 2% classical); a slot whose game ends starts the next "
        f"one. N goes up every {run['step_s']:.0f} s, until the median latency of a step passes "
        f"{run.get('max_lat', 60):.0f} s, and each step's numbers leave out its first "
        f"{run['warmup_s']:.0f} s. Games start at their first move, so a step's games are shorter on average than "
        "live ones would be. The game query runs a micro-batch every 5 seconds, the session query every 10. "
        "*Latency* is the time from sending a move to the end of the micro-batch that wrote its game's new score "
        "to MongoDB and Elasticsearch: the wait for the next micro-batch plus the micro-batch itself."]


GOOD_P95_S = 15.0   # "keeps up": 95% of moves scored within three micro-batch intervals


def per_game(run: dict) -> tuple[float, float] | None:
    """Fixed seconds + seconds per game of a game micro-batch: a line through (games per batch, batch time)."""
    pts = [(s["games"]["games"], batch_time(s["games"])) for s in run["steps"]
           if s["games"]["games"] is not None and batch_time(s["games"]) is not None]
    return fit_line(pts)


def load_findings(runs: dict[str, dict]) -> list[str]:
    out = ["**What it shows**", ""]
    for lab in ORDER:
        r = runs.get(lab)
        if not r:
            continue
        ok = _ok_steps(r)
        best, last = (ok[-1] if ok else None), r["steps"][-1]
        text = f"- **{LABELS[lab]}**: "
        if best:
            text += (f"up to {best['n']:,} games at once, 95% of moves are scored within {within(last_ok_p95(r))} "
                     f"({best['events_per_s']:.0f} events per second, {best['games']['games']:.0f} games in each "
                     "micro-batch)")
        else:
            text += f"no step keeps 95% of moves within {GOOD_P95_S:.0f} s"
        lat = last["games"]["latency"]
        if last is not best and lat:
            text += (f"; at {last['n']:,} games a micro-batch takes {batch_time(last['games']):.1f} s and the "
                     f"p95 latency is {whole(lat['p95'])}")
        fit = per_game(r)
        if fit:
            text += (f". A micro-batch costs about {max(fit[0], 0):.1f} s plus {fit[1] * 1000:.0f} ms for each game "
                     "it touches")
        out.append(text + ".")
    base, opt = runs.get("baseline"), runs.get("optimized")
    if base and opt:
        both = sorted({s["n"] for s in base["steps"]} & {s["n"] for s in opt["steps"]})
        pairs = []
        for n in both:
            b = next(s for s in base["steps"] if s["n"] == n)["games"]["latency"]
            o = next(s for s in opt["steps"] if s["n"] == n)["games"]["latency"]
            if b and o:
                pairs.append(f"{n:,} games {whole(b['p95'])} → {whole(o['p95'])}")
        if pairs:
            out.append("- p95 latency before → after, at the same load: " + "; ".join(pairs) + ".")
    out.append(f"- *Keeps up* here means 95% of moves scored within {GOOD_P95_S:.0f} s, three micro-batch intervals. "
               "A micro-batch takes whatever has arrived since the last one, so when one runs longer than the "
               "5-second trigger, the next starts at once and holds more moves. Its cost grows with the number of "
               "games it touches, hardly with the number of their new moves, so the job never falls further and "
               "further behind: its latency grows with the number of games instead.")
    return out


def ms_per_game(seconds: float, games: float) -> str:
    ms = seconds / games * 1000
    return f"{ms:.1f} ms" if ms < 10 else f"{ms:.0f} ms"


def held_s(step: dict) -> float:
    """About how many seconds of moves a game micro-batch holds: the 5-second trigger, or longer when the
    previous micro-batch ran longer than that."""
    g = step["games"]
    return max(5.0, batch_time(g) or 0.0)


def stage_notes(runs: dict[str, dict], n: int) -> list[str]:
    out = ["*Spark: read the batch, checkpoint* is reading the micro-batch from Kafka into pandas, plus the part of "
           "Spark's trigger outside our function: writing the offset and commit logs to the checkpoint folder, "
           "planning and scheduling. *MongoDB* is the per-game state (new moves), reading the games, the players' "
           "profiles and account dates, and writing the scores. *Features and model* is the pandas game features, "
           "the blend with the player's history, z-scores and the model.", ""]
    for lab in ORDER:
        step = _step(runs.get(lab), n)
        if not step:
            continue
        p = stage_parts(step)
        total = sum(p.values())
        key, name, _ = max(GROUPS, key=lambda g: p[g[0]])
        games = step["games"]["games"] or 0
        per = f", {ms_per_game(p['score'], games)} per game scored" if games else ""
        out.append(f"- **{LABELS[lab]}**: {total:.1f} s per micro-batch of {games:.0f} games; the largest part is "
                   f"*{name}* ({p[key]:.1f} s, {p[key] / total:.0%}). Features and model: "
                   f"{p['score']:.2f} s{per}.")
    before, after = _step(runs.get("baseline"), n), _step(runs.get("optimized"), n)
    if before and after:
        out += ["", f"The micro-batches after the changes hold fewer games because they keep to the trigger: each "
                    f"holds about {held_s(after):.0f} s of moves ({after['games']['games']:.0f} games), where each "
                    f"one before held the moves that arrived while the previous one ran, about "
                    f"{held_s(before):.0f} s of them ({before['games']['games']:.0f} games). The session query's "
                    f"micro-batch is now mostly Spark's own work: reading its micro-batch from Kafka, the shuffle "
                    f"by player and the state step with its state store, {after['sessions']['stages']['collect']:.1f} "
                    f"s of {batch_time(after['sessions']):.1f} s."]
    return out


def limit_notes(runs: dict[str, dict], n: int) -> list[str]:
    """Under the zoomed chart: what the volume changes, and what limits the job at the top of the ramp."""
    out: list[str] = []
    opt, vol = runs.get("optimized"), runs.get("volume")
    o_n, v_n = _step(opt, n), _step(vol, n)
    if o_n and v_n:
        po, pv = stage_parts(o_n), stage_parts(v_n)
        common = [(a, b) for a in opt["steps"] for b in vol["steps"] if a["n"] == b["n"]
                  and a["games"]["latency"] and b["games"]["latency"]]
        drops = [a["games"]["latency"]["p50"] - b["games"]["latency"]["p50"] for a, b in common[:-1]]
        last_o, last_v = common[-1] if common else (None, None)
        text = (f"On a Docker volume, each micro-batch writes its archive file and Spark's checkpoint logs to the "
                f"VM's own disk instead of through the mount to the Windows folder: at {n:,} games at once the "
                f"archive takes {pv['archive']:.2f} s instead of {po['archive']:.2f} s and Spark's part "
                f"{pv['spark']:.2f} s instead of {po['spark']:.2f} s.")
        if drops:
            text += (f" The median latency is {min(drops):.2f}–{max(drops):.2f} s lower up to "
                     f"{common[-2][0]['n']:,} games at once")
            if last_o:
                text += (f", and at {last_o['n']:,} games the p95 is {whole(last_v['games']['latency']['p95'])} "
                         f"instead of {whole(last_o['games']['latency']['p95'])}")
            text += "."
        out += [text, ""]
    top = opt["steps"][-1] if opt else None
    if top and top["n"] > n:
        p, g = stage_parts(top), top["games"]
        parts = ", ".join(f"*{name}* {p[key]:.1f} s" for key, name, _ in
                          sorted(GROUPS, key=lambda x: -p[x[0]])[:3])
        text = (f"At {top['n']:,} games at once, the most the ramp reached, a micro-batch of the game query takes "
                f"{sum(p.values()):.1f} s for {g['games']:,.0f} games; the largest parts are {parts}.")
        share = (g.get("es_overlap") or {}).get("state_step_share")
        if share is not None:
            text += (f" What is left is the two queries sharing the job's two task slots: the session query's state "
                     f"step was running {share:.0%} of the time, and meanwhile the game query's own Spark jobs "
                     "(reading its micro-batch from Kafka, writing the archive) wait for a slot. That only matters "
                     f"far above the live demo's load: up to {last_ok(opt)} games at once, 95% of moves are scored "
                     f"within {within(last_ok_p95(opt))}.")
        out.append(text)
    return out


def _ok_steps(run: dict) -> list[dict]:
    """The steps that keep up, from the first one up to the first that does not."""
    out = []
    for s in run["steps"]:
        if not (s["games"]["latency"] and s["games"]["latency"]["p95"] <= GOOD_P95_S):
            break
        out.append(s)
    return out


def last_ok(run: dict) -> str:
    ok = _ok_steps(run)
    return f"{ok[-1]['n']:,}" if ok else "0"


def last_ok_p95(run: dict) -> float:
    ok = _ok_steps(run)
    return max(s["games"]["latency"]["p95"] for s in ok) if ok else float("nan")


def _step(run: dict | None, n: int) -> dict | None:
    return next((s for s in (run or {}).get("steps", []) if s["n"] == n), None)


def session_change(runs: dict[str, dict]) -> str:
    """The session query's state step and the game query's Elasticsearch write, before and after the session
    features moved out of the state step (from the partial run and the optimized one)."""
    text = ("- **Session features after the state step.** Spark calls the session query's state function once "
            "per player (`applyInPandasWithState`). That function also computed the player's session features, "
            "running the vectorized pandas functions of J3 and J4 on a few dozen moves at a time, where pandas' "
            "fixed costs are nearly all of the work. It now only folds the new events into the session and emits "
            "it; the driver computes the features of all of the micro-batch's sessions in one pass "
            "(`sessions_features`; `tests/test_sessions.py` checks it gives each session's own features).")
    part, opt = runs.get("partial"), runs.get("optimized")
    if not part:
        return text
    n = max(s["n"] for s in part["steps"])
    before, after = _step(part, n), _step(opt, n)
    if before and after:
        took, takes = whole(batch_time(before["sessions"])), whole(batch_time(after["sessions"]))
        text += (f" At {n:,} games at once, the session query's micro-batch took {took} with only the game query's "
                 f"changes, and takes {takes} now.")
    es = part.get("es_overlap")
    share = ((before or {}).get("games", {}).get("es_overlap") or {}).get("state_step_share")
    if es and es["during_state_step"]["batches"] and share is not None:
        a, d = es["alone"], es["during_state_step"]
        text += (" The long state step also held up the game query. Its Elasticsearch write was then a small Spark "
                 f"job that needed one of the two task slots, and at {n:,} games the state step was running "
                 f"{share:.0%} of the time. Over the whole ramp the write took {a['p50']:.2f} s (median) alone, "
                 f"but {d['p50']:.1f} s (median), {whole(d['p95'])} (p95) and up to {whole(d['max'])} while the "
                 "state step ran.")
        oes = (runs.get("es-spark") or opt or {}).get("es_overlap")
        if oes and oes["during_state_step"]["batches"]:
            text += f" After this change the longest was still {oes['during_state_step']['max']:.1f} s."
    return text


def es_change(runs: dict[str, dict]) -> str:
    """Elasticsearch written from the driver: the es-spark run against the optimized one."""
    text = ("- **Elasticsearch from the driver.** The scores are computed on the driver, so they are now written "
            "from there, one bulk request per micro-batch with the Python client, instead of going back into Spark "
            "for an es-hadoop write. That write was a small Spark job: it needed a task slot, and waited for one "
            "while the session query's state step held both.")
    old, new = runs.get("es-spark"), runs.get("optimized")
    if old and new:
        n = max(set(s["n"] for s in old["steps"]) & set(s["n"] for s in new["steps"]))
        a, b = _step(old, n)["games"], _step(new, n)["games"]
        text += (f" At {n:,} games at once it took {a['stages'].get('es', 0):.1f} s of each game micro-batch; the "
                 f"bulk request takes {b['stages'].get('es', 0):.2f} s, and the longest write over the whole ramp "
                 f"is {new['es_overlap']['during_state_step']['max'] or 0:.1f} s. The wait itself moved, though: at "
                 f"that load the archive, the game query's next Spark job, now waits for the slot instead "
                 f"({b['stages'].get('archive', 0):.1f} s instead of {a['stages'].get('archive', 0):.1f} s), so the "
                 f"p95 latency improved only from {whole(a['latency']['p95'])} to {whole(b['latency']['p95'])}. Below "
                 "that, the change makes little difference.")
    return text


def changes(runs: dict[str, dict]) -> list[str]:
    return [
        "- **Read each micro-batch once.** The game query read its micro-batch from Kafka three times (`isEmpty`, "
        "the archive and `toPandas`): it now keeps it in memory (`persist`) for the archive and the scoring. The "
        "session query ran its state update twice (`isEmpty`, then `toPandas`): it now runs it once.",
        "- **Score a micro-batch in one pass.** The game query computed each side of each game on its own: a pandas "
        "frame, the game features, the z-score join and a model call per side, then two MongoDB round trips. It now "
        "computes the features of every game in the micro-batch in one call of the same vectorized function J3 "
        "uses, joins the z-scores once and calls the model once, and writes MongoDB with one bulk request "
        "(`score_frame`; `tests/test_live_scoring.py` checks it gives the same numbers as one side at a time). The "
        "session query joins the z-scores and calls the model once for all its sessions too.",
        session_change(runs),
        es_change(runs),
        "- **One archive file per micro-batch.** The archive was written with one Parquet file per Kafka partition "
        "that had data; on the mounted Windows folder each file costs several round trips. It is now one file.",
        "- **FAIR scheduling.** The two queries share two cores; with Spark's default FIFO scheduler a long session "
        "micro-batch held back the game query's small jobs. Each query now runs in its own FAIR pool. A pool "
        "cannot take a slot back from a running task, though: the game query still waited for the state step's "
        "tasks until they became short (above).",
        "- **State on a Docker volume** (the third run, a setup change rather than code): Spark's checkpoints "
        "(offset log, commit log and the session state store) and the archive on a Docker volume instead of the "
        "Windows folder `data/`, as the batch benchmark recommends for the lake."]


def faithful_section(runs: dict[str, dict], load: dict[str, dict]) -> list[str]:
    r = runs.get("optimized") or (next(iter(runs.values())) if runs else None)
    if not r:
        return ["Not run yet: `python -m tools.stream_bench faithful`."]
    g, s = r["check"]["games"], r["check"]["sessions"]
    start = datetime.fromtimestamp(r["first_ts"], tz=timezone.utc).strftime("%H:%M")
    n_feats = len([c for c in F.GAME_FEATURE_COLS if c not in ("elo", "opp_elo")])
    span_min = (r["last_ts"] - r["first_ts"]) / 60
    out = [f"The faithful replay sends every game that started in the first {r['minutes']:.0f} minutes of June 1 "
           f"({r['games']:,} games, {r['events']:,} events, {r['players']:,} players), in the order the moves were "
           f"played and with their original timestamps, {r['speed']:.0f} times faster than real time (the first "
           f"move at {start} UTC, the last {span_min:.0f} minutes later). The session query's watermark and "
           "timeouts follow those timestamps, as they would live. At the end, one event far in the future moves the "
           "watermark past every session, so the job closes them all. Then the stream's results are compared with "
           "what the batch layer computes from the same games. *Equal* means equal to within one part in a billion "
           "(floating-point rounding).", "",
           "| Check | Compared | Equal | Differences |",
           "|---|---:|---:|---|",
           f"| Game features of each side: the stream's `live_games` against J3's `game_features` "
           f"({n_feats} features) | {g['rows']:,} | {g['rows_equal']:,} | {diff_text(g)} |"]
    if s.get("scored"):
        n_diff = s["stream"] - s["same_games"] + len(s.get("offline_only") or [])
        out.append(f"| Sessions: the stream's against the same session rule applied to all the events at once "
                   f"(the same id and the same games) | {s['offline']:,} | {s['same_games']:,} | "
                   f"{'none' if not n_diff else f'{n_diff:,} sessions'} |")
        out.append(f"| Session risk against the batch path over the same games (J3's game features, J4's player "
                   f"features, z-scores, account age at the session's last event, the model) | {s['risk']['rows']:,} | "
                   f"{s['risk']['rows_equal']:,} | {diff_text(s['risk'])} |")
        out.append(f"| Session features shown in the review app, the same way | {s['features']['rows']:,} | "
                   f"{s['features']['rows_equal']:,} | {diff_text(s['features'])} |")
    w = r["window"]
    rate = r["events"] / r["send_s"] if r.get("send_s") else None
    lat = w["games"]["latency"]
    out += ["", f"Games the batch layer has but the stream does not: {g['batch_only']:,}; the other way round: "
                f"{g['stream_only']:,}. Sessions with two or more games: {s.get('multi_game', 0):,}. Sessions that "
                f"hold all of the player's June games in that time control, and so are the batch layer's "
                f"player-month: {s.get('whole_month', 0):,}. Events the session query dropped as too late for the "
                f"watermark: {w['sessions']['dropped_late']:,}.",
            "", f"The replay took {r['seconds']:.0f} s for {span_min:.0f} minutes of games."]
    top = (load.get("optimized") or {}).get("steps", [{}])[-1].get("events_per_s")
    if rate and lat:
        than = f", {rate / top:.1f} times the load test's top step" if top else ""
        out[-1] += (f" At {r['speed']:.0f} times real speed it sends {rate:.0f} events per second{than}; the job "
                    f"still scored 95% of them within {within(lat['p95'])}. Its micro-batches took "
                    f"{secs(batch_time(w['games']))} on average for the game query and "
                    f"{secs(batch_time(w['sessions']))} for the session query.")
    return out


def diff_text(c: dict) -> str:
    if not c.get("differ"):
        return "none"
    return ", ".join(f"{k}: {c['differ'][k]:,} rows, up to {c['max_abs_diff'][k]:.3g}" for k in c["differ"])


def reproduce() -> list[str]:
    return ["Stop the live streaming job, producers and eval workers first (the replay wants the memory and CPU); "
            "Kafka, MongoDB and Elasticsearch stay up:", "",
            "```bash",
            "docker compose stop streaming producers eval-workers",
            "docker compose run --rm jobs python -m tools.stream_bench load --label optimized",
            "# the same with the checkpoints and the archive on a Docker volume",
            "docker compose run --rm -v cheater-hunter-ckpt:/data/checkpoints/replay "
            "-v cheater-hunter-archive:/data/lake/archive/replay-stream jobs python -m tools.stream_bench load "
            "--label volume",
            "docker compose run --rm jobs python -m tools.stream_bench faithful --label optimized",
            "docker compose run --rm --no-deps jobs python -m tools.stream_bench report   # only rewrite this page",
            "docker compose run --rm jobs python -m tools.stream_bench clean   # delete the replay's data",
            "docker volume rm cheater-hunter-ckpt cheater-hunter-archive",
            "docker compose start streaming producers eval-workers",
            "```", "",
            "Each run appends a line to `bench/stream_results.jsonl` (the numbers behind this page); the streaming "
            "job's own log and its per-batch metrics are in `data/bench/stream/<run>/`. The baseline run measured "
            "the streaming job before the changes of section 3: the scoring and Spark code of commit f893064, with "
            "only the replay namespace and the measurements added. It drew its games from a pool of 6,000 random "
            "June games instead of 8,000. The run labelled `partial` (quoted in section 3) had the game query's "
            "changes only: the session features were still computed inside the state step."]
