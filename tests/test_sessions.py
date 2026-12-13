"""Player sessions of the speed layer (common.sessions): what the Spark state keeps and emits."""
import json
import math

import pandas as pd
import pytest

from common import features as F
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
    assert (row["first_ts"], json.loads(row["session"])) == (1000.0, s)   # the driver computes the features


def test_a_session_keeps_its_most_recent_games_and_its_id():
    s = S.new_session("bob", "bullet")
    for k in range(4):
        S.add_events(s, _events(f"g{k}", "w", range(11, 21, 2), 100.0 * (k + 1), acc=80.0), max_games=3)
    assert sorted(s["games"]) == ["g1", "g2", "g3"]
    assert s["first_ts"] == 200.0
    assert s["id"] == "bob|bullet|100"   # the id is the session's, not its oldest game's
    at_once = S.add_events(S.new_session("bob", "bullet"), pd.concat(
        [_events(f"g{k}", "w", range(11, 21, 2), 100.0 * (k + 1), acc=80.0) for k in range(4)]), max_games=3)
    assert (at_once["id"], sorted(at_once["games"])) == (s["id"], sorted(s["games"]))   # same in one batch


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
    assert json.loads(row["session"])["games"]["g"]["side"] == "w"
    assert row["player"] == "dan" and row["session_id"] == "dan|blitz|10"


def _games(session):
    return sorted(session["games"])


def test_a_long_idle_gap_splits_the_session_even_inside_one_batch():
    gap = S.SESSION_GAP_S
    g1 = _events("g1", "w", range(11, 31, 2), 1000.0, acc=90.0, result="1-0")   # ends near 1101
    g2 = _events("g2", "b", range(12, 32, 2), 1200.0, acc=80.0)                  # 99 s later: same session
    g3 = _events("g3", "w", range(11, 31, 2), 1300.0 + gap, acc=70.0)           # idle > gap: a new session
    closed, s = S.fold(S.new_session("erin", "blitz"), pd.concat([g3, g1, g2]))  # any order in the batch
    assert [_games(c) for c in closed] == [["g1", "g2"]]
    assert closed[0]["id"] == "erin|blitz|1000"
    assert _games(s) == ["g3"] and s["id"] == f"erin|blitz|{int(1300 + gap)}"


def test_sessions_do_not_depend_on_how_events_are_cut_into_batches():
    gap = S.SESSION_GAP_S
    frames = [_events(f"g{k}", "w", range(11, 21, 2), t0, acc=80.0, result="1-0")
              for k, t0 in enumerate([0.0, 500.0, 600.0 + gap, 700.0 + 3 * gap, 800.0 + 3 * gap])]
    events = pd.concat(frames, ignore_index=True)

    def run(cuts):
        ended, s = [], S.new_session("finn", "rapid")
        for part in cuts:
            c, s = S.fold(json.loads(json.dumps(s)), part)   # the state goes through JSON between batches
            ended += c
        return [(c["id"], _games(c)) for c in ended] + [(s["id"], _games(s))]

    one_batch = run([events])
    assert one_batch == [("finn|rapid|0", ["g0", "g1"]), (f"finn|rapid|{int(600 + gap)}", ["g2"]),
                         (f"finn|rapid|{int(700 + 3 * gap)}", ["g3", "g4"])]
    assert run([events.iloc[i:i + 1] for i in range(len(events))]) == one_batch   # one event per batch
    assert run([events.iloc[:7], events.iloc[7:19], events.iloc[19:]]) == one_batch


def test_fold_of_nothing_changes_nothing():
    s = S.new_session("gus", "blitz")
    assert S.fold(s, _events("g", "w", [], 0.0, acc=80.0)) == ([], s)


def _features_one_session(session):
    """The reference: one session's frames on their own (how the stateful step computed them before)."""
    moves = S.session_moves(session)
    if moves.empty:
        return None, []
    gf = F.game_features_frame(moves)
    row = F.player_features_frame(gf).iloc[0].to_dict()
    feats = {k: (v if k in F.PLAYER_KEY_COLS else S._val(v)) for k, v in row.items()}
    feats["band"] = int(feats["band"]) if feats.get("band") is not None else None
    games = sorted(({"game_id": r["game_id"], "side": r["side"], "n_eval_moves": int(r["n_eval_moves"]),
                     "acc_mean": S._val(r["acc_mean"]), "pct_best": S._val(r["pct_best"]),
                     "score": S._val(r["score"]), "result": session["games"][r["game_id"]]["result"],
                     "start_ts": session["games"][r["game_id"]]["start_ts"]} for r in gf.to_dict("records")),
                   key=lambda x: x["start_ts"])
    return feats, games


def test_a_micro_batch_of_sessions_gets_the_features_of_each_on_its_own():
    gap = S.SESSION_GAP_S
    ev = pd.concat([_events("g1", "w", range(11, 41, 2), 0.0, acc=91.0, think=2.0, result="1-0"),
                    _events("g2", "b", range(12, 30, 2), 400.0, acc=64.0, think=9.0, result="1/2-1/2")])
    long = _events("g3", "w", range(11, 31, 2), 1000.0, acc=77.0)
    long.loc[long.index[5:], "ts"] += gap + 60      # idle in the middle of g3: it is split between two sessions
    ended, open_ = S.fold(S.new_session("hana", "blitz"), pd.concat([ev, long]))
    other = S.add_events(S.new_session("hana", "bullet"), _events("g1", "b", range(12, 30, 2), 5.0, acc=50.0,
                                                                  result="0-1"))   # the same game id elsewhere
    no_moves = S.add_events(S.new_session("ivan", "rapid"), _events("g9", "w", [], 0.0, acc=0.0, result="1-0"))
    no_moves["games"]["g9"] = {"side": "w", "elo": 1500.0, "opp_elo": None, "base_s": 600.0, "result": "0-1",
                               "start_ts": 9.0, "last_ts": 9.0, "moves": {}}   # an end without moves
    sessions = [*ended, open_, other, no_moves, S.new_session("jo", "blitz")]
    assert [len(s["games"]) for s in sessions] == [3, 1, 1, 1, 0]
    got = S.sessions_features(sessions)
    assert len(got) == len(sessions)
    for s, (feats, games) in zip(sessions, got, strict=True):
        ref_feats, ref_games = _features_one_session(s)
        assert games == ref_games
        assert (feats is None) == (ref_feats is None)
        if feats is not None:
            assert feats.keys() == ref_feats.keys() and feats["player"] == s["player"]
            for k, v in ref_feats.items():
                same = (v is None and feats[k] is None) or v == feats[k] or (
                    isinstance(v, float) and math.isnan(v) and math.isnan(feats[k]))
                assert same, (k, v, feats[k])
    assert got[-2:] == [(None, []), (None, [])]
    assert S.sessions_features([]) == []
