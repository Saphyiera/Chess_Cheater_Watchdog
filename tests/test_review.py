"""Review helpers: replay, move tags, game explanation, and the web app's game-id parsing."""
import math

import pandas as pd
import pytest

from common import review as R


def test_replay_from_san_and_uci_gives_same_positions():
    san = R.replay([{"ply": 1, "san": "e4"}, {"ply": 2, "san": "e5"}, {"ply": 3, "san": "Nf3"}])
    uci = R.replay([{"ply": 3, "uci": "g1f3"}, {"ply": 1, "uci": "e2e4"}, {"ply": 2, "uci": "e7e5"}])
    assert [m["fen"] for m in san] == [m["fen"] for m in uci]
    assert [m["san"] for m in uci] == ["e4", "e5", "Nf3"]
    assert [m["uci"] for m in san] == ["e2e4", "e7e5", "g1f3"]


def test_replay_jumps_to_fen_when_the_start_is_unknown():
    # a live feed joined mid-game: the first move is not legal from the starting position
    fen = "rnbqkbnr/pppp1ppp/8/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R b KQkq - 1 2"
    out = R.replay([{"ply": 3, "uci": "g1f3", "fen": fen}, {"ply": 4, "uci": "b8c6"}])
    assert out[0]["fen"] == fen
    assert out[1]["san"] == "Nc6"


def test_replay_stops_at_an_unplayable_move_without_position():
    out = R.replay([{"ply": 1, "san": "e4"}, {"ply": 2, "san": "Qh4"}, {"ply": 3, "san": "Nf3"}])
    assert len(out) == 1


def _move(ply, side, acc, cpl, win, drop, think=5.0):
    return {"ply": ply, "side": side, "accuracy": acc, "cp_loss": cpl, "win_pct": win, "win_drop": drop,
            "think_s": think}


def test_tags_follow_the_feature_definitions():
    moves = [
        _move(5, "w", 100.0, 0.0, 50.0, 0.0),           # book
        _move(11, "w", 100.0, 3.0, 50.0, 0.0),          # best in a balanced position: suspicious
        _move(12, "b", 40.0, 150.0, 20.0, 25.0),        # black mistake
        _move(13, "w", 100.0, 0.0, 90.0, 0.0, 0.4),     # best, instant; swing 50 -> 90 = critical
        _move(15, "w", 30.0, 400.0, 40.0, 45.0),        # blunder
    ]
    t = R.tag_moves(moves)
    assert t[0]["tags"] == ["book"] and not t[0]["suspicious"]
    assert {"best", "hard"} <= set(t[1]["tags"]) and t[1]["suspicious"]
    assert "mistake" in t[2]["tags"]
    assert {"best", "critical", "instant"} <= set(t[3]["tags"]) and t[3]["suspicious"]
    assert t[3]["swing"] == pytest.approx(40.0)
    assert "blunder" in t[4]["tags"] and "mistake" not in t[4]["tags"]


def test_summary_ignores_nan_accuracy():
    moves = R.tag_moves([_move(11, "w", 100.0, 0.0, 50.0, 0.0), _move(13, "w", math.nan, None, None, None)])
    s = R.summary(moves, "w")
    assert s["moves"] == 1 and s["best"] == 1 and s["hard_best"] == 1


def test_explain_signs_z_towards_engine_like():
    peers = {"acc_mean": {"mean": 80.0, "std": 5.0}, "acpl": {"mean": 50.0, "std": 10.0},
             "think_cv": {"mean": 1.0, "std": 0.2}}
    rows = R.explain_side({"acc_mean": 95.0, "acpl": 20.0, "think_cv": 1.2, "think_mean": 4.0}, peers)
    by = {r["feature"]: r for r in rows}
    assert by["acc_mean"]["z"] == pytest.approx(3.0) and by["acc_mean"]["flag"]
    assert by["acpl"]["z"] == pytest.approx(3.0)                 # lower loss = more engine-like
    assert by["think_cv"]["z"] == pytest.approx(-1.0) and not by["think_cv"]["flag"]
    assert by["think_mean"]["context"] and by["think_mean"]["z"] is None
    assert rows[0]["feature"] in ("acc_mean", "acpl") and rows[-1]["context"]


def test_baselines_and_peer_lookup():
    gf = pd.DataFrame({"speed": ["blitz"] * 3, "elo": [1510, 1590, 1650], "acc_mean": [80.0, 90.0, 85.0]})
    for c in list(R.EXPLAIN) + R.INFO:
        if c not in gf:
            gf[c] = float("nan")
    base = R.game_baselines(gf)
    peers = R.peers_for(base, "blitz", 1555)
    assert peers["acc_mean"]["mean"] == pytest.approx(85.0)
    assert R.peers_for(base, "bullet", 1555) == {}


def test_game_view_is_json_clean():
    view = R.game_view({"white": "a", "black": "b", "white_elo": 1500, "black_elo": 1500},
                       [{"ply": 1, "san": "e4", "accuracy": math.nan, "mate": math.nan}], {}, {})
    m = view["moves"][0]
    assert m["accuracy"] is None and m["mate"] is None and m["ply"] == 1 and m["fen"]
    assert set(view["sides"]) == {"w", "b"}


def test_parse_game_id():
    pytest.importorskip("fastapi")
    from ui.app import parse_game_id

    assert parse_game_id("https://lichess.org/abcdEFGH") == "abcdEFGH"
    assert parse_game_id("lichess.org/abcdEFGH/black") == "abcdEFGH"
    assert parse_game_id("abcdEFGHijkl") == "abcdEFGH"            # player-specific 12-character link
    assert parse_game_id("https://lichess.org/abcdEFGH#32") == "abcdEFGH"
    assert parse_game_id("not a game") is None


def test_summary_counts_engine_matches_and_longest_run():
    moves = [{"ply": p, "side": "w", "engine_match": m, "accuracy": 90.0, "tags": []}
             for p, m in ((11, True), (13, True), (15, False), (17, True), (19, True), (21, True))]
    moves.append({"ply": 5, "side": "w", "engine_match": True, "accuracy": 100.0, "tags": ["book"]})  # book: ignored
    s = R.summary(moves, "w")
    assert (s["engine_known"], s["engine"], s["engine_streak"]) == (6, 5, 3)


def test_engine_tag_only_after_the_book():
    t = R.tag_moves([{"ply": 4, "side": "b", "engine_match": True}, {"ply": 12, "side": "b", "engine_match": True},
                     {"ply": 14, "side": "b", "engine_match": False}])
    assert ["engine" in m["tags"] for m in t] == [False, True, False]


def test_live_engine_stats():
    pytest.importorskip("fastapi")
    from ui.app import engine_stats

    moves = [{"ply": p, "side": "w" if p % 2 else "b", "engine_match": p not in (13, 16)} for p in range(1, 21)]
    st = engine_stats(moves)
    assert st["w"] == {"known": 5, "match": 4, "streak": 3, "longest": 3}      # plies 11..19, miss at 13
    assert st["b"] == {"known": 5, "match": 4, "streak": 2, "longest": 2}      # plies 12..20, miss at 16


def test_engine_pass_with_stockfish():
    import shutil

    from common import config
    if not shutil.which(config.STOCKFISH_PATH):
        pytest.skip("Stockfish not installed")
    played = R.replay([{"ply": 1, "san": "e4"}, {"ply": 2, "san": "e5"}, {"ply": 3, "san": "Qh5"}])
    out = R.engine_pass(played, fill_evals=True)
    assert all(m["engine_best"] and m["best_after"] and m["engine_best_san"] for m in out)
    assert out[1]["engine_best"] == out[0]["best_after"]       # best before a move = best reply to the last one
    assert isinstance(out[0]["engine_match"], bool) and out[0]["eval_cp"] is not None


def test_position_info_gives_legal_moves_with_san_and_fen():
    pytest.importorskip("fastapi")
    from ui.app import position_info

    start = position_info("rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1")
    assert start["turn"] == "w" and len(start["moves"]) == 20 and start["check"] is None and start["over"] is None
    e4 = next(m for m in start["moves"] if m["uci"] == "e2e4")
    assert e4["san"] == "e4" and e4["fen"].startswith("rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b")
    # castling, promotion (four choices) and check are all in the list
    pos = position_info("4k3/1P6/8/8/8/8/8/4K2R w K - 0 1")
    ucis = {m["uci"] for m in pos["moves"]}
    assert "e1g1" in ucis and {"b7b8q", "b7b8n", "b7b8r", "b7b8b"} <= ucis
    assert next(m for m in pos["moves"] if m["uci"] == "b7b8q")["san"] == "b8=Q+"
    mate = position_info("rnb1kbnr/pppp1ppp/8/4p3/6Pq/5P2/PPPPP2P/RNBQKBNR w KQkq - 1 3")
    assert mate["check"] == "e1" and mate["over"] == "checkmate" and mate["moves"] == []
    with pytest.raises(ValueError):
        position_info("8/8/8/8/8/8/8/8 w - - 0 1")          # no kings


def test_live_clock_runs_for_the_side_to_move():
    pytest.importorskip("fastapi")
    from ui.app import live_clock

    moves = [{"ply": 1, "side": "w", "clock_s": 180, "ts": 100.0},
             {"ply": 2, "side": "b", "clock_s": 178, "ts": 103.0},
             {"ply": 3, "side": "w", "clock_s": 175, "clock_w": 175, "clock_b": 178, "ts": 110.0}]
    c = live_clock(moves, 180, ended=False)
    assert c == {"w": 175, "b": 178, "turn": "b", "since": 110.0, "running": True}
    assert live_clock(moves[:1], 180, ended=False)["running"] is False     # clocks start after both first moves
    assert live_clock(moves, 180, ended=True)["running"] is False
    assert live_clock([], 300, ended=False) == {"w": 300, "b": 300, "turn": "w", "since": None, "running": False}


def test_live_tail_wakes_waiters_on_a_move():
    import threading
    import time

    from common import config
    from ui.live_tail import LiveTail

    tail = LiveTail()
    seen = tail.versions(["abcdEFGH"])
    got = {}

    def waiter():
        t0 = time.time()
        got["vers"] = tail.wait_change(["abcdEFGH"], seen, timeout=5.0)
        got["waited"] = time.time() - t0

    th = threading.Thread(target=waiter)
    th.start()
    time.sleep(0.2)
    tail._apply(config.T_MOVES_LIVE, {"game_id": "abcdEFGH", "type": "move", "ply": 1, "side": "w", "uci": "e2e4",
                                      "fen": "x", "clock_s": 60, "clock_w": 60, "clock_b": 60, "ts": 1.0})
    th.join(5)
    assert got["vers"] != seen and got["waited"] < 2.0
    assert tail.snapshot("abcdEFGH")["moves"][1]["clock_b"] == 60


def test_difficulty_buckets_and_the_peer_think_curve():
    edges = [R.difficulty_bucket(x) for x in (0.0, 0.49, 0.5, 1.99, 2.0, 9.9, 10.0, 55.0, None)]
    assert edges == [0, 0, 1, 1, 2, 3, 4, 4, None]
    rows = [{"speed": "blitz", "band": b, "bucket": k, "q25": 1.0, "q50": 2.0 + k, "q75": 4.0, "n": 100}
            for b in (1600, 2000) for k in range(5) if not (b == 2000 and k == 4)]
    curves = pd.DataFrame(rows)
    c = R.think_curve_for(curves, "blitz", 2050)   # the 2000 band lacks a bucket: nearest full band is 1600
    assert [x["band"] for x in c] == [1600] * 5
    assert [x["q50"] for x in c] == [2.0, 3.0, 4.0, 5.0, 6.0]
    assert R.think_curve_for(curves, "bullet", 1700) is None
    assert R.think_curve_for(None, "blitz", 1700) is None
