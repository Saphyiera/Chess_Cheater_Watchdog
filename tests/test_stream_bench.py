"""The stream benchmark's replay (tools.stream_bench): event times, event JSON, latency and the offline check."""
import json
import math

import numpy as np
import pandas as pd
import pytest

from common import sessions as S
from tools import stream_bench as B


def _game(gid="g1", start="2026-06-01 00:10:00", n=6, white="ann", black="bob", result="1-0", think=None):
    games = pd.DataFrame([{"game_id": gid, "utc_ts": pd.Timestamp(start), "speed": "blitz", "base_s": 180.0,
                           "inc_s": 2.0, "white": white, "black": black, "white_elo": 1800.0, "black_elo": np.nan,
                           "result": result}])
    think = think or [np.nan, np.nan] + [3.0] * (n - 2)
    moves = pd.DataFrame({"game_id": gid, "ply": range(1, n + 1), "side": ["w", "b"] * (n // 2),
                          "eval_cp": 20.0, "mate": [np.nan] * (n - 1) + [3.0], "clock_s": 170.0,
                          "think_s": think, "win_pct": 55.0, "win_drop": 1.0, "accuracy": 90.0, "cp_loss": 4.0,
                          "phase": "opening"})
    return games, moves


def test_moves_are_played_when_their_think_time_has_passed():
    assert B.move_offsets([np.nan, np.nan, 3.0, 0.0, 5.0]).tolist() == [2.0, 4.0, 7.0, 7.0, 12.0]


def test_replayed_events_look_like_the_eval_workers():
    games, moves = _game()
    (g,) = B.build_games(games, moves.sample(frac=1, random_state=1))   # any row order in the lake
    events = [json.loads(body) for _, body in g["events"]]
    assert [e["type"] for e in events] == ["move"] * 6 + ["end"]
    assert [e["ply"] for e in events[:-1]] == [1, 2, 3, 4, 5, 6]
    offs = [o for o, _ in g["events"]]
    assert offs == sorted(offs) and offs[-1] == offs[-2] + B.END_AFTER_S
    first = events[0]
    assert first["white_elo"] == 1800 and isinstance(first["white_elo"], int)   # integer fields stay integers
    assert first["black_elo"] is None and first["mate"] is None                  # NaN becomes null
    assert events[5]["mate"] == 3 and isinstance(events[5]["mate"], int)
    assert events[-1]["result"] == "1-0" and events[-1]["ply"] == 6
    assert "ts" not in first   # stamped when sent
    start = pd.Timestamp("2026-06-01 00:10:00", tz="UTC").timestamp()
    assert g["start"] == start and g["moves"]["ts"].tolist() == [start + o for o in offs[:-1]]


def test_the_sender_stamps_event_time_and_send_time():
    sent = []

    class Prod:
        def produce(self, topic, key, value):
            sent.append(json.loads(value))

        def poll(self, _):
            pass

    s = B.Sender.__new__(B.Sender)
    s.prod, s.topic, s.times = Prod(), "t", []
    s.send("g", json.dumps({"type": "move"}), ts=1000.5)
    s.send("g", json.dumps({"type": "move"}))
    assert sent[0]["ts"] == 1000.5 and sent[0]["sent_ts"] == pytest.approx(s.times[0], abs=1e-3)
    assert sent[1]["ts"] == sent[1]["sent_ts"]   # load mode: the event happens when it is sent


def test_latency_percentiles_merge_the_batches_histograms():
    w = 0.25   # the histogram's bin
    a = {"lat": {"0": 40, "4": 50}}      # 40 events under 0.25 s, 50 in [1.0, 1.25)
    b = {"lat": {"40": 10}}              # 10 events in [10.0, 10.25)
    st = B.latency_stats([a, b])
    assert st["n"] == 100
    assert st["p50"] == pytest.approx(5 * w)     # nearest rank: the 50th of 100 events is in bin 4
    assert st["p95"] == pytest.approx(41 * w) and st["max"] == pytest.approx(41 * w)
    assert B.latency_stats([]) == {}


def test_es_writes_are_split_by_whether_the_session_state_step_was_running(tmp_path):
    recs = [  # the session query's state step (collect) runs over [100, 110) and [200, 204)
        {"kind": "sessions", "start": 100.0, "stages": {"collect": 10.0, "score_compute": 1.0, "es": 0.5}},
        {"kind": "sessions", "start": 200.0, "stages": {"collect": 4.0}},
        # stages in the order they ran: the es write of the first runs over [102, 108), inside the state step
        {"kind": "games", "start": 100.0, "done": 108.5, "stages": {"collect": 1.0, "archive": 1.0, "es": 6.0}},
        {"kind": "games", "start": 150.0, "done": 151.0, "stages": {"collect": 0.5, "es": 0.2}},    # alone
        {"kind": "games", "start": 203.5, "done": 205.0, "stages": {"collect": 0.0, "es": 1.5}},    # 1/3 inside
    ]
    path = tmp_path / "s1.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    w = B.Watch(path)
    res = B.es_overlap(w)
    assert res["alone"]["batches"] == 1 and res["alone"]["p50"] == pytest.approx(0.2)
    assert res["during_state_step"]["batches"] == 1 and res["during_state_step"]["max"] == pytest.approx(6.0)
    assert "state_step_share" not in res   # only for a window
    part = B.es_overlap(w, 100.0, 120.0)   # the first game micro-batch ended in it; the state step ran 10 s of 20
    assert part["during_state_step"]["batches"] == 1 and part["alone"]["batches"] == 0
    assert part["state_step_share"] == pytest.approx(0.5)


def test_the_offline_sessions_match_feeding_the_events_batch_by_batch():
    g1, m1 = _game("g1", "2026-06-01 00:00:00", n=8)
    g2, m2 = _game("g2", "2026-06-01 00:05:00", n=8, white="bob", black="ann", result="0-1")
    g3, m3 = _game("g3", "2026-06-01 02:00:00", n=8)   # after a long break: a new session for both
    built = B.build_games(pd.concat([g1, g2, g3]), pd.concat([m1, m2, m3]))
    ev = B.player_events(built)
    assert set(ev["player"]) == {"ann", "bob"}
    assert len(ev[ev["type"] == "move"]) == 24 and len(ev[ev["type"] == "end"]) == 6
    assert (ev.loc[(ev["type"] == "move") & (ev["player"] == "ann") & (ev["game_id"] == "g1"), "pside"] == "w").all()
    offline = B.offline_sessions(ev)
    assert sorted(len(s["games"]) for s in offline.values()) == [1, 1, 2, 2]
    ann = ev[ev["player"] == "ann"].sort_values("ts")
    ended, s = [], S.new_session("ann", "blitz")
    for part in (ann.iloc[k:k + 5] for k in range(0, len(ann), 5)):   # as micro-batches would cut it
        c, s = S.fold(json.loads(json.dumps(s)), part)
        ended += c
    assert {x["id"] for x in [*ended, s]} == {k for k, v in offline.items() if v["player"] == "ann"}


def test_compare_counts_differences_and_treats_missing_as_equal():
    left = pd.DataFrame({"a": [1.0, math.nan, 3.0], "b": [1.0, 2.0, 3.0]})
    right = pd.DataFrame({"a": [1.0, math.nan, 3.5], "b": [1.0, 2.0 + 1e-12, 3.0]}, index=[7, 8, 9])
    res = B._compare(left, right, ["a", "b"])
    assert res["rows"] == 3 and res["rows_equal"] == 2
    assert res["differ"] == {"a": 1} and res["max_abs_diff"]["a"] == pytest.approx(0.5)
