"""Player sessions of the speed layer (common.sessions): what the Spark state keeps and emits."""
import json

import pandas as pd
import pytest

from common import sessions as S


def _events(gid, pside, plies, t0, acc, think=3.0, result=None):
    """A player's own moves in one game (10 s apart), and the game's end when a result is given."""
    base = {"game_id": gid, "pside": pside, "elo": 1800, "opp_elo": 1750, "base_s": 180}
    rows = [{**base, "type": "move", "ply": p, "ts": t0 + 10.0 * i, "result": None, "accuracy": acc,
             "cp_loss": 5.0, "win_pct": 55.0, "win_drop": 0.5, "think_s": think, "clock_s": 170.0 - i,
             "phase": "middlegame"} for i, p in enumerate(plies)]
    if result:
        rows.append({**base, "type": "end", "ply": None, "ts": t0 + 10.0 * len(rows) + 1, "result": result,
                     **{k: None for k in S.MOVE_KEYS}})
    return pd.DataFrame(rows)


def test_a_session_scores_all_of_a_players_live_games_together():
    s = S.new_session("alice", "blitz")
    S.add_events(s, _events("g1", "w", range(11, 51, 2), 1000.0, acc=90.0, result="1-0"))
    s = json.loads(json.dumps(s))   # the Spark state is the session as JSON
    S.add_events(s, _events("g2", "b", range(12, 52, 2), 2000.0, acc=70.0, result="0-1"))
    assert s["id"] == "alice|blitz|1000"
    feats, games = S.session_features(s)
    assert [g["game_id"] for g in games] == ["g1", "g2"]
    assert [g["n_eval_moves"] for g in games] == [20, 20]
    assert feats["n_games"] == 2 and feats["n_eval_games"] == 2
    assert feats["acc_mean"] == pytest.approx(80.0)    # mean of the two games, as for a batch player
    assert feats["score_mean"] == pytest.approx(1.0)   # won as White (1-0) and as Black (0-1)
    assert feats["band"] == 1800
    row = S.summary_row(s, closed=False)
    assert (row["n_games"], row["n_eval_moves"], row["first_ts"]) == (2, 40, 1000.0)


def test_a_session_keeps_its_most_recent_games_and_its_id():
    s = S.new_session("bob", "bullet")
    for k in range(4):
        S.add_events(s, _events(f"g{k}", "w", range(11, 21, 2), 100.0 * (k + 1), acc=80.0), max_games=3)
    assert sorted(s["games"]) == ["g1", "g2", "g3"]
    assert s["first_ts"] == 200.0
    assert s["id"] == "bob|bullet|100"   # the id is the session's, not its oldest game's


def test_a_replayed_move_replaces_the_same_ply():
    s = S.new_session("carol", "rapid")
    S.add_events(s, _events("g", "b", [12, 14], 50.0, acc=60.0))
    S.add_events(s, _events("g", "b", [14], 80.0, acc=100.0))
    assert len(s["games"]["g"]["moves"]) == 2
    assert s["games"]["g"]["moves"]["14"][0] == 100.0
    assert s["last_ts"] == 80.0


def test_player_alerts_need_two_games_enough_moves_and_fire_once():
    th = 0.66
    assert S.should_alert(0.9, th, 2, S.MIN_MOVES_FOR_ALERT, False)
    assert not S.should_alert(0.9, th, 1, 60, False)      # one game is the per-game alert's job
    assert not S.should_alert(0.9, th, 3, S.MIN_MOVES_FOR_ALERT - 1, False)
    assert not S.should_alert(0.5, th, 3, 60, False)      # below the threshold
    assert not S.should_alert(0.9, th, 3, 60, True)       # already alerted in this session
    assert not S.should_alert(None, th, 3, 60, False)     # not scored


def test_summary_row_matches_the_spark_output_schema():
    s = S.add_events(S.new_session("dan", "blitz"), _events("g", "w", range(11, 31, 2), 10.0, acc=75.0))
    row = S.summary_row(s, closed=True)
    assert list(row) == [field.split()[0] for field in S.OUTPUT_DDL.split(", ")]
    assert row["closed"] is True
    assert json.loads(row["games"])[0]["game_id"] == "g"
    assert json.loads(row["features"])["player"] == "dan"
