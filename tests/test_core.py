import math

import numpy as np
import pandas as pd
import pytest

from common import chessmath as cm
from common import features as F
from common import models as M
from common import pgn as P

GAME = """[Event "Rated Blitz game"]
[Site "https://lichess.org/AbCdEfGh"]
[White "Alice"]
[Black "Bob"]
[Result "0-1"]
[UTCDate "2026.04.02"]
[UTCTime "13:05:00"]
[WhiteElo "1510"]
[BlackElo "1590"]
[ECO "C20"]
[TimeControl "180+2"]
[Termination "Normal"]

1. e4 { [%eval 0.18] [%clk 0:03:00] } 1... e5 { [%eval 0.22] [%clk 0:03:00] } 2. Qh5?! { [%eval -0.3] [%clk 0:02:58] } 2... Nc6 { [%eval -0.25] [%clk 0:02:59] } 3. Bc4 { [%eval -0.3] [%clk 0:02:55] } 3... g6 { [%eval -0.2] [%clk 0:02:50] } 4. Qf3 { [%eval -0.35] [%clk 0:02:52] } 4... Nf6 { [%eval -0.3] [%clk 0:02:49] } 5. Qb3?? { [%eval #-2] [%clk 0:02:40] } 5... Nd4 { [%eval -9.5] [%clk 0:02:30] } 0-1

"""


def test_time_control_and_band():
    assert cm.parse_time_control("180+2") == (180, 2, "blitz")
    assert cm.parse_time_control("60+0")[2] == "bullet"
    assert cm.parse_time_control("15+0")[2] == "ultraBullet"
    assert cm.parse_time_control("600+5")[2] == "rapid"
    assert cm.parse_time_control("1800+20")[2] == "classical"
    assert cm.parse_time_control("-")[2] == "correspondence"
    assert cm.rating_band(1599) == 1400 and cm.rating_band(1600) == 1600
    assert cm.rating_band(300) == 600 and cm.rating_band(3300) == 2800


def test_win_pct_and_accuracy():
    assert cm.win_pct(0) == pytest.approx(50.0)
    assert cm.win_pct(1000) > 97 and cm.win_pct(-1000) < 3
    assert cm.move_accuracy(60, 60) == pytest.approx(100.0)
    assert cm.move_accuracy(60, 40) < cm.move_accuracy(60, 55) < 100
    assert cm.move_accuracy(90, 10) < 1.5   # Lichess adds a +1 "uncertainty bonus"


def test_annotate_move_perspective():
    # Black move that turns +0.30 into +3.00 for White is a mistake for Black
    d = cm.annotate_move("b", 20, 30.0, 300.0, 100.0, 110.0, 2)
    assert d["cp_loss"] == 270.0 and d["accuracy"] < 60 and d["think_s"] == 12.0
    # White improving its own position loses nothing
    d = cm.annotate_move("w", 21, 30.0, 300.0, None, None, 0)
    assert d["cp_loss"] == 0 and d["accuracy"] == pytest.approx(100.0) and d["think_s"] is None


def test_parse_game():
    game, moves = P.parse_game(GAME)
    assert game["game_id"] == "AbCdEfGh" and game["speed"] == "blitz" and game["plies"] == 10
    assert game["white"] == "alice" and game["has_eval"] and game["base_s"] == 180
    assert [m["san"] for m in moves[:3]] == ["e4", "e5", "Qh5"]           # annotations stripped
    assert moves[0]["eval_cp"] == pytest.approx(18.0)                    # "0.18" is 18 cp, not 1800
    assert moves[8]["mate"] == -2 and moves[8]["eval_cp"] is None
    assert moves[8]["cp_loss"] == pytest.approx(1000 - 30)               # -0.30 -> mated (capped at -10)
    assert moves[0]["think_s"] is None and moves[2]["think_s"] == pytest.approx(4.0)  # 180-178+2
    assert moves[5]["phase"] == "opening"


def test_iter_games_and_headers():
    games = list(P.iter_games((GAME + GAME).splitlines(keepends=True)))
    assert len(games) == 2
    h = P.headers_only(games[0])
    assert h["White"] == "Alice" and "Result" in h
    assert P.is_analysed(games[0]) and not P.is_bot_game(h)


def _side_moves(side="b"):
    game, moves = P.parse_game(GAME)
    df = pd.DataFrame(moves)
    return game, df[df["side"] == side]


def test_game_and_player_features():
    game, m = _side_moves("b")
    info = {**game, "side": "b", "player": "bob", "elo": 1590, "opp_elo": 1510, "month": "2026-04"}
    gf = F.game_features(m, info)
    assert gf["n_moves"] == 5 and gf["score"] == 1.0
    assert math.isnan(gf["acc_mean"])          # all 5 moves are book moves (plies <= 10)
    assert 0 <= gf["acc_opening"] <= 100 and gf["think_mean"] > 0
    assert gf["expected"] == pytest.approx(cm.expected_score(1590, 1510))
    gf["n_eval_moves"], gf["acc_mean"] = 12, 88.0
    rows = pd.DataFrame([gf, {**gf, "game_id": "x2", "acc_mean": 95.0}])
    pf = F.player_features(rows)
    assert pf["n_games"] == 2 and pf["band"] == 1400 and pf["acc_game_max"] == 95.0


def test_z_scores_and_live_vector():
    players = pd.DataFrame([{"player": "a", "speed": "blitz", "band": 1400, **{k: 1.0 for k in F.SUSPICION_DIRECTION}}])
    base = pd.DataFrame([{"speed": "blitz", "band": 1400, "feature": k, "mean": 0.0, "std": 0.5}
                         for k in F.SUSPICION_DIRECTION])
    z = F.add_z_scores(players, base)
    assert z["z_acc_mean"].iloc[0] == pytest.approx(2.0)
    s = F.z_suspicion(z).iloc[0]
    expected = np.mean([2.0 * d for d in F.SUSPICION_DIRECTION.values()])
    assert s == pytest.approx(expected)
    vec = F.live_player_vector({"n_games": 3, "acc_mean": 80.0, "elo_mean": 1500}, {"acc_mean": 100.0})
    assert vec["acc_mean"] == pytest.approx(85.0) and vec["n_games"] == 4 and vec["band"] == 1400
    fresh = F.live_player_vector(None, {"acc_mean": 91.0, "elo": 2050.0, "n_eval_moves": 10})
    assert fresh["n_games"] == 1 and fresh["band"] == 2000


def test_metrics():
    y = np.array([0] * 990 + [1] * 10)
    perfect = y.astype(float)
    r = M.evaluate(y, perfect)
    assert r["pr_auc"] == pytest.approx(1.0) and r["recall_at_1pct_fpr"] == 1.0
    assert M.precision_at_k(y, perfect, 10) == 1.0
    rnd = M.evaluate(y, np.random.default_rng(0).random(1000))
    assert rnd["pr_auc"] < 0.2


def test_models_learn_a_signal():
    rng = np.random.default_rng(1)
    n = 1500
    df = pd.DataFrame({c: rng.normal(size=n) for c in F.MODEL_FEATURES})
    y = (rng.random(n) < 0.05).astype(int)
    df.loc[y == 1, "acc_mean"] += 3.0
    df.loc[y == 1, "z_acc_mean"] += 3.0
    for model in (M.GBTModel(), M.SwarmModel(n_members=5), M.IsoForestModel(), M.ZScoreModel()):
        model.fit(df, y)
        s = model.predict(df)
        assert s.shape == (n,) and np.all((s >= 0) & (s <= 1))
    assert M.evaluate(y, M.GBTModel().fit(df, y).predict(df))["pr_auc"] > 0.5


def test_top_reasons():
    row = {f"z_{k}": 0.0 for k in F.SUSPICION_DIRECTION} | {"z_acc_mean": 3.2, "z_think_cv": -2.5}
    reasons = M.top_reasons(row)
    assert reasons[0].startswith("accuracy +3.2") and "think-time variation" in reasons[1]
    assert M.top_reasons({"z_acc_mean": math.nan}) == []
