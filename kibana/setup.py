"""Builds the Kibana dashboard (8 charts from the deep dive, 3 live tables) as saved objects and imports it.

Writes kibana/dashboard.ndjson (commit it: it is the exported dashboard) and POSTs it to
Kibana's saved objects import API. Charts are Vega-Lite specs querying Elasticsearch directly;
the live tables (games, alerts, player sessions) are saved searches.

    python -m kibana.setup                    # KIBANA_URL defaults to http://kibana:5601 in Docker
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import requests

KIBANA_URL = os.environ.get("KIBANA_URL", "http://kibana:5601" if os.path.exists("/.dockerenv")
                            else "http://localhost:5601")
OUT = Path(__file__).with_name("dashboard.ndjson")
SCHEMA = "https://vega.github.io/schema/vega-lite/v5.json"


def hits(index: str, query: dict | None = None, size: int = 10000, sort: list | None = None) -> dict:
    body = {"size": size, "query": query or {"match_all": {}}}
    if sort:
        body["sort"] = sort
    return {"url": {"index": index, "body": body}, "format": {"property": "hits.hits"}}


def term(field: str, value) -> dict:
    return {"term": {field: value}}


def both(*clauses) -> dict:
    return {"bool": {"filter": list(clauses)}}


PANELS = {
    "overview": ("Overview", {
        "$schema": SCHEMA,
        "data": {"url": {"index": "player-scores", "body": {"size": 0, "aggs": {
            "players": {"cardinality": {"field": "player_hash"}},
            "games": {"sum": {"field": "n_games"}},
            "flagged": {"filter": {"term": {"flagged": True}}},
            "rows": {"value_count": {"field": "player_hash"}}}}},
            "format": {"property": "aggregations"}},
        "transform": [
            {"calculate": "format(datum.games.value, ',.0f')", "as": "g"},
            {"calculate": "format(datum.players.value, ',.0f')", "as": "p"},
            {"calculate": "format(datum.flagged.doc_count / max(datum.rows.value, 1), '.2%')", "as": "f"}],
        "hconcat": [
            {"layer": [{"mark": {"type": "text", "fontSize": 34, "fontWeight": "bold", "dy": -10},
                        "encoding": {"text": {"field": k}}},
                       {"mark": {"type": "text", "fontSize": 13, "dy": 22, "color": "#69707d"},
                        "encoding": {"text": {"value": label}}}], "width": 180, "height": 90}
            for k, label in (("g", "games processed"), ("p", "players scored"), ("f", "share flagged by the model"))],
        "config": {"view": {"stroke": None}},
    }),
    "where": ("Where cheating happens: share of flagged accounts", {
        "$schema": SCHEMA,
        "data": hits("stats-daily", term("kind", "cell")),
        "mark": "rect",
        "encoding": {
            "x": {"field": "_source.band", "type": "ordinal", "title": "rating band"},
            "y": {"field": "_source.speed", "type": "nominal", "title": "time control",
                  "sort": ["ultraBullet", "bullet", "blitz", "rapid", "classical"]},
            "color": {"field": "_source.flag_rate", "type": "quantitative", "title": "tosViolation share",
                      "scale": {"scheme": "orangered"}},
            "tooltip": [{"field": "_source.flag_rate", "format": ".1%", "title": "flagged"},
                        {"field": "_source.checked", "title": "players checked"}]},
    }),
    # one data source for both views: Kibana's Vega fails ("Error") on a concat whose views each
    # query Elasticsearch themselves
    "when": ("When: share of games by flagged players", {
        "$schema": SCHEMA,
        "data": hits("stats-daily", {"terms": {"kind": ["hour", "weekday"]}}),
        "hconcat": [
            {"transform": [{"filter": "datum._source.kind == 'hour'"}], "mark": "bar", "width": 360,
             "encoding": {"x": {"field": "_source.hour", "type": "ordinal", "title": "hour (UTC)"},
                          "y": {"field": "_source.flag_rate", "type": "quantitative", "title": "flagged share",
                                "axis": {"format": ".1%"}}}},
            {"transform": [{"filter": "datum._source.kind == 'weekday'"}], "mark": "bar", "width": 200,
             "encoding": {"x": {"field": "_source.weekday", "type": "ordinal", "title": "weekday (1 = Sun)"},
                          "y": {"field": "_source.flag_rate", "type": "quantitative", "title": None,
                                "axis": {"format": ".1%"}}}}],
    }),
    "accuracy": ("Accuracy fingerprint: flagged vs clean", {
        "$schema": SCHEMA,
        "data": hits("player-scores", {"exists": {"field": "label"}}),
        "transform": [{"calculate": "datum._source.label == 1 ? 'flagged' : 'clean'", "as": "group"},
                      {"calculate": "datum._source.acc_mean", "as": "acc"},
                      {"filter": "isValid(datum.acc)"}],
        "mark": {"type": "area", "opacity": 0.5, "interpolate": "step"},
        "encoding": {
            "x": {"field": "acc", "bin": {"maxbins": 40}, "title": "mean move accuracy"},
            "y": {"aggregate": "count", "stack": None, "title": "players", "type": "quantitative"},
            "color": {"field": "group", "scale": {"domain": ["clean", "flagged"], "range": ["#6092c0", "#e7664c"]}}},
    }),
    "clock": ("Clock fingerprint: accuracy vs think-time variation", {
        "$schema": SCHEMA,
        "data": hits("player-scores", {"exists": {"field": "label"}}, size=5000),
        "transform": [{"calculate": "datum._source.label == 1 ? 'flagged' : 'clean'", "as": "group"}],
        "mark": {"type": "circle", "opacity": 0.5, "size": 18},
        "encoding": {
            "x": {"field": "_source.think_cv", "type": "quantitative", "title": "think-time variation (CV)"},
            "y": {"field": "_source.acc_mean", "type": "quantitative", "title": "mean accuracy",
                  "scale": {"zero": False}},
            "color": {"field": "group", "scale": {"domain": ["clean", "flagged"], "range": ["#6092c0", "#e7664c"]}},
            "order": {"field": "group"}},
    }),
    "switch": ("Switch-on: accuracy by move number", {
        "$schema": SCHEMA,
        "data": hits("stats-daily", term("kind", "ply")),
        "mark": {"type": "line", "point": True},
        "encoding": {
            "x": {"field": "_source.ply_bucket", "type": "quantitative", "title": "ply (10-ply buckets)"},
            "y": {"field": "_source.acc_mean", "type": "quantitative", "title": "mean accuracy",
                  "scale": {"zero": False}},
            "color": {"field": "_source.group", "title": None,
                      "scale": {"domain": ["clean", "flagged"], "range": ["#6092c0", "#e7664c"]}}},
    }),
    "model_pr": ("Model quality: precision-recall on the test month", {
        "$schema": SCHEMA,
        "data": hits("model-metrics", both(term("kind", "pr_point"), term("is_latest_run", True))),
        "mark": "line",
        "encoding": {
            "x": {"field": "_source.recall", "type": "quantitative", "title": "recall"},
            "y": {"field": "_source.precision", "type": "quantitative", "title": "precision"},
            "color": {"field": "_source.model", "title": "model"}},
    }),
    "model_imp": ("Model quality: feature importance (current model)", {
        "$schema": SCHEMA,
        "data": hits("model-metrics", both(term("kind", "importance"), term("is_current", True),
                                    term("is_latest_run", True))),
        "mark": "bar",
        "encoding": {
            "y": {"field": "_source.feature", "type": "nominal", "sort": "-x", "title": None},
            "x": {"field": "_source.importance", "type": "quantitative", "title": "share of gain"}},
    }),
}

DATA_VIEWS = {
    "dv-live": ("game-scores-live", "ts"), "dv-alerts": ("alerts", "ts"),
    "dv-players": ("player-scores", "scored_at"), "dv-stats": ("stats-daily", "date"),
    "dv-metrics": ("model-metrics", "ts"), "dv-sessions": ("player-sessions-live", "ts"),
}

# saved searches: (id, title, data view, columns)
SEARCHES = [
    ("live", "Live watch: games by risk score", "dv-live",
     ["risk_score", "player_hash", "speed", "ply", "acc_mean", "reasons", "url", "latency_s"]),
    ("alerts", "Live alerts (kind: game or player)", "dv-alerts",
     ["kind", "risk_score", "player_hash", "speed", "n_games", "reasons", "url"]),
    ("sessions", "Live player sessions: each player's live games scored together", "dv-sessions",
     ["risk_score", "player_hash", "speed", "n_games", "n_eval_moves", "reasons", "alerted", "closed"]),
]

LAYOUT = [  # (panel id, x, y, w, h) on Kibana's 48-column grid
    ("overview", 0, 0, 24, 8), ("where", 24, 0, 24, 14), ("live", 0, 8, 24, 14),
    ("alerts", 24, 14, 24, 8), ("sessions", 0, 22, 48, 10),
    ("when", 0, 32, 24, 12), ("accuracy", 24, 32, 24, 12),
    ("clock", 0, 44, 24, 14), ("switch", 24, 44, 24, 14), ("model_pr", 0, 58, 24, 14),
    ("model_imp", 24, 58, 24, 14),
]


def build_objects() -> list[dict]:
    empty_search = json.dumps({"query": {"query": "", "language": "kuery"}, "filter": []})
    objs = []
    for oid, (title, tfield) in DATA_VIEWS.items():
        objs.append({"type": "index-pattern", "id": oid,
                     "attributes": {"title": title, "name": title, "timeFieldName": tfield}, "references": []})
    for pid, (title, spec) in PANELS.items():
        vis_state = {"title": title, "type": "vega", "aggs": [],
                     "params": {"spec": json.dumps(spec, indent=1)}}
        objs.append({"type": "visualization", "id": f"vis-{pid}",
                     "attributes": {"title": title, "visState": json.dumps(vis_state), "uiStateJSON": "{}",
                                    "description": "", "kibanaSavedObjectMeta": {"searchSourceJSON": empty_search}},
                     "references": []})
    for sid, title, dv, cols in SEARCHES:
        ss = json.dumps({"query": {"query": "", "language": "kuery"}, "filter": [],
                         "indexRefName": "kibanaSavedObjectMeta.searchSourceJSON.index"})
        objs.append({"type": "search", "id": f"search-{sid}",
                     "attributes": {"title": title, "columns": cols, "sort": [["risk_score", "desc"]],
                                    "kibanaSavedObjectMeta": {"searchSourceJSON": ss}},
                     "references": [{"name": "kibanaSavedObjectMeta.searchSourceJSON.index",
                                     "type": "index-pattern", "id": dv}]})
    panels, refs = [], []
    for i, (pid, x, y, w, h) in enumerate(LAYOUT, start=1):
        searches = {s[0] for s in SEARCHES}
        kind, ref_id = ("search", f"search-{pid}") if pid in searches else ("visualization", f"vis-{pid}")
        panels.append({"type": kind, "panelIndex": str(i), "panelRefName": f"panel_{i}", "embeddableConfig": {},
                       "gridData": {"x": x, "y": y, "w": w, "h": h, "i": str(i)}})
        refs.append({"name": f"panel_{i}", "type": kind, "id": ref_id})
    objs.append({"type": "dashboard", "id": "chess-cheater-watchdog",
                 "attributes": {"title": "Chess Cheater Watchdog", "description": "Batch and live views",
                                "panelsJSON": json.dumps(panels),
                                "optionsJSON": json.dumps({"useMargins": True, "hidePanelTitles": False}),
                                "timeRestore": True, "timeFrom": "now-90d", "timeTo": "now",
                                "refreshInterval": {"pause": False, "value": 10000},
                                "kibanaSavedObjectMeta": {"searchSourceJSON": empty_search}},
                 "references": refs})
    return objs


def main():
    objs = build_objects()
    OUT.write_text("\n".join(json.dumps(o) for o in objs) + "\n", encoding="utf-8")
    print(f"wrote {OUT} ({len(objs)} saved objects)")
    try:
        r = requests.post(f"{KIBANA_URL}/api/saved_objects/_import", params={"overwrite": "true"},
                          headers={"kbn-xsrf": "true"},
                          files={"file": ("dashboard.ndjson", OUT.read_bytes(), "application/ndjson")}, timeout=60)
        print(r.status_code, r.text[:500])
        if r.ok:
            print(f"open {KIBANA_URL}/app/dashboards#/view/chess-cheater-watchdog")
    except requests.RequestException as exc:
        print(f"Kibana not reachable at {KIBANA_URL}: {exc}. Import {OUT} by hand under Stack Management.")


if __name__ == "__main__":
    main()
