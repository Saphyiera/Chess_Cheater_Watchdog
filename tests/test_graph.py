"""Opponent graph helpers (common.graph): statuses, statistics, clusters, farming, one player's opponents."""
import glob
import math
import os
import sys

import pandas as pd
import pytest

from common import graph as G


def test_statuses_from_labels():
    labels = pd.DataFrame({"player": ["a", "b", "c"], "tos_violation": [True, False, False],
                           "disabled": [True, True, False], "created_at": [None, None, None]})
    assert list(G.statuses(labels)["status"]) == ["flagged", "closed", "open"]


def test_flag_rate_by_share_of_banned_opponents():
    players = pd.DataFrame({
        "status": ["open", "flagged", "open", "flagged", "flagged", "open", "closed"],
        "flagged_opponents": [0, 0, 1, 1, 3, 2, 0],
        "checked_opponents": [5, 4, 20, 5, 4, 0, 1]})      # the row with no checked opponent is left out
    rows = {r["bucket"]: r for r in G.flag_rate_by_share(players)}
    assert list(rows) == ["none", "up to 10%", "10%–25%", "25%–50%", "over 50%"]
    assert (rows["none"]["players"], rows["none"]["flagged"]) == (3, 1)
    assert rows["up to 10%"]["players"] == 1 and rows["up to 10%"]["rate"] == 0.0      # 1 of 20
    assert rows["10%–25%"]["players"] == 1 and rows["10%–25%"]["rate"] == 1.0          # 1 of 5 = 20%
    assert rows["25%–50%"]["players"] == 0 and rows["25%–50%"]["rate"] is None
    assert rows["over 50%"]["players"] == 1                                             # 3 of 4


def test_pairs_expected_by_chance_keep_each_players_opponents():
    # 4 checked pairs; banned players appear 3 times as an end: 3^2 / (4 * 4)
    assert G.pairs_vs_chance(4, 1, 3) == pytest.approx(9 / 16)
    assert G.pairs_vs_chance(0, 0, 0) is None


def test_cluster_documents():
    comp = pd.DataFrame({"node": ["a", "b", "c", "x", "y"], "comp": ["a", "a", "a", "x", "x"]})
    edges = pd.DataFrame({"a": ["a", "b", "x"], "b": ["b", "c", "y"], "games": [3, 1, 2],
                          "speeds": [["blitz"], ["bullet", "blitz"], ["rapid"]], "months": [["2026-04"]] * 3})
    people = pd.DataFrame({"player": ["a", "b", "c", "x", "y"],
                           "status": ["flagged", "open", "unknown", "flagged", "flagged"],
                           "max_risk": [0.9, 0.8, math.nan, 0.2, 0.1]})
    docs = G.cluster_docs(comp, edges, people, threshold=0.66, min_size=3)
    assert len(docs) == 1                                   # x-y has only two members
    d = docs[0]
    assert d["_id"] == "C1" and d["size"] == 3 and d["banned"] == 1 and d["leads"] == 1 and d["games"] == 4
    assert d["speeds"] == ["blitz", "bullet"] and d["months"] == ["2026-04"]
    assert d["members"][0] == {"player": "b", "status": "open", "risk": 0.8, "games": 4, "opponents": 2, "lead": True}
    assert {m["player"]: m["games"] for m in d["members"]} == {"a": 3, "b": 4, "c": 1}
    assert d["members"][2]["risk"] is None and d["members"][2]["status"] == "unknown"
    assert G.cluster_docs(comp.iloc[:0], edges, people, 0.66) == []


def _pair(a, b, results, a_pts, **kw):
    row = {"a": a, "b": b, "games": results, "results": results, "a_pts": a_pts, "short": 0,
           "first_ts": pd.Timestamp("2026-05-10 12:00"), "last_ts": pd.Timestamp("2026-05-12 12:00"),
           "a_elo": 1500.0, "b_elo": 1200.0, "a_elo_first": 1480.0, "a_elo_last": 1530.0,
           "b_elo_first": 1210.0, "b_elo_last": 1190.0, "speeds": ["blitz"], "game_ids": ["g1", "g2"]}
    return row | kw


def test_farming_needs_a_one_sided_series_and_evidence():
    people = pd.DataFrame({
        "player": ["w1", "l1", "w2", "l2", "l3", "w4", "l4", "l5"],
        "status": ["open", "flagged", "open", "open", "open", "open", "closed", "open"],
        "created_at": [None, None, None, pd.Timestamp("2026-05-01", tz="UTC"), pd.Timestamp("2020-01-01", tz="UTC"),
                       None, None, None]})
    pairs = pd.DataFrame([
        _pair("l1", "w1", 4, 0.0),                       # b won all against a banned account
        _pair("l2", "w2", 3, 0.5),                       # loser 9 days old at the first game
        _pair("l3", "w2", 5, 0.0, short=3),              # old account, but 3 of 5 games over within 10 moves
        _pair("l4", "w4", 4, 2.0),                       # closed loser, but the series was even: no
        _pair("l5", "w4", 6, 0.0),                       # one-sided, but nothing else points to farming
        _pair("l1", "w4", 2, 0.0),                       # too few games
    ])
    out = G.farming(pairs, people)
    by = {d["_id"]: d for d in out}
    assert set(by) == {"w1|l1", "w2|l2", "w2|l3"}
    assert by["w1|l1"]["evidence"] == ["loser_banned"] and by["w1|l1"]["winner_pts"] == 4.0
    assert by["w2|l2"]["evidence"] == ["loser_new"] and by["w2|l2"]["loser_age_days"] == 9.5
    assert by["w2|l3"]["evidence"] == ["short_games"] and by["w2|l3"]["short"] == 3
    # the winner is b here: its ratings are b's
    assert by["w1|l1"]["rating_gap"] == -300.0 and by["w1|l1"]["winner_gain"] == -20.0
    assert by["w1|l1"]["first_ts"].startswith("2026-05-10T12:00") and by["w1|l1"]["game_ids"] == ["g1", "g2"]
    assert [d["_id"] for d in out][0] == "w2|l3"         # most games first among equal evidence


def test_opponents_from_the_players_side():
    pairs = [{"a": "ann", "b": "bob", "games": 3, "results": 3, "a_pts": 2.5, "draws": 1, "a_elo": 1500.0,
              "b_elo": 1450.0, "a_risk": 0.1, "b_risk": 0.7},
             {"a": "abe", "b": "ann", "games": 1, "results": 1, "a_pts": 1.0, "draws": 0},
             {"a": "ann", "b": "cid", "games": 1, "results": 0, "a_pts": 0.0, "draws": 0}]
    o = G.opponents("ann", pairs, {"bob": "flagged", "abe": "open"})
    rows = {r["opponent"]: r for r in o["rows"]}
    assert (rows["bob"]["wins"], rows["bob"]["draws"], rows["bob"]["losses"]) == (2, 1, 0)
    assert (rows["abe"]["wins"], rows["abe"]["losses"]) == (0, 1)
    assert rows["bob"]["elo"] == 1500.0 and rows["bob"]["opp_elo"] == 1450.0 and rows["bob"]["risk"] == 0.7
    assert rows["cid"]["status"] == "unknown" and rows["cid"]["wins"] + rows["cid"]["losses"] == 0
    assert [r["opponent"] for r in o["rows"]] == ["bob", "abe", "cid"]
    assert (o["games"], o["opponents"], o["checked_opponents"], o["banned_opponents"], o["banned_games"]) == (5, 3, 2, 1, 3)
    assert o["repeat_opponents"] == 1 and o["top"]["opponent"] == "bob"
    assert G.opponents("zed", [], {})["top"] is None


@pytest.fixture(scope="module")
def spark():
    home = os.environ.get("SPARK_HOME")
    if home:   # the Docker image: PySpark comes with Spark, outside site-packages
        sys.path[:0] = [f"{home}/python", *glob.glob(f"{home}/python/lib/py4j-*.zip")]
    pytest.importorskip("pyspark")
    from pyspark.sql import SparkSession

    os.environ.setdefault("PYSPARK_PYTHON", sys.executable)      # Windows: no "python" on the PATH

    try:
        s = (SparkSession.builder.master("local[1]").appName("test_graph")
             .config("spark.sql.shuffle.partitions", "2").config("spark.ui.enabled", "false").getOrCreate())
    except Exception as exc:  # noqa: BLE001 - no Java here
        pytest.skip(f"Spark cannot start: {str(exc)[:80]}")
    yield s
    s.stop()


def test_connected_components_with_spark(spark):
    edges = spark.createDataFrame([("d", "c"), ("c", "b"), ("b", "a"), ("x", "y"), ("y", "y"), ("p", "q"), ("q", "p")],
                                  ["src", "dst"])
    comp, rounds = G.connected_components(edges)
    got = {r["node"]: r["comp"] for r in comp.collect()}
    assert got == {"a": "a", "b": "a", "c": "a", "d": "a", "x": "x", "y": "x", "p": "p", "q": "p"}
    assert rounds == 4                                     # a reaches d in 3 steps, one more to see no change
