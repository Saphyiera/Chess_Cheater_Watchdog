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
