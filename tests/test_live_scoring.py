"""The streaming job scores a whole micro-batch at once (score_frame, session_scores): the same numbers as
scoring each side of each game, or each session, on its own, which is what the job used to do."""
import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from common import features as F
from common import models as M
from streaming import s1_live_scoring as S1

SPEEDS, BANDS = ("blitz", "bullet"), range(600, 3000, 200)


@pytest.fixture(scope="module")
def model():
    rng = np.random.default_rng(5)
    df = pd.DataFrame({c: rng.normal(size=600) for c in F.MODEL_FEATURES})
    y = (rng.random(600) < 0.1).astype(int)
    df.loc[y == 1, "acc_mean"] += 2.0
    df.loc[y == 1, "z_pct_best"] += 2.0
    return M.GBTModel(n_estimators=40).fit(df, y)


@pytest.fixture(scope="module")
def baselines():
    rows = [{"speed": s, "band": b, "feature": f, "mean": 50.0 + i, "std": 5.0 + i}
            for s in SPEEDS for b in BANDS for i, f in enumerate(F.SUSPICION_DIRECTION)]
    return pd.DataFrame(rows)


def _missing(x) -> bool:
    return x is None or (isinstance(x, float) and math.isnan(x))


def _docs(rng):
    docs = []
    for k in range(6):
        n = int(rng.integers(8, 40))
        moves = [{"ply": p, "side": "w" if p % 2 else "b", "accuracy": float(rng.uniform(40, 100)),
                  "cp_loss": float(rng.uniform(0, 80)), "win_pct": float(rng.uniform(10, 90)),
                  "win_drop": float(rng.uniform(0, 30)), "think_s": None if p <= 2 else float(rng.uniform(0, 20)),
                  "clock_s": 180.0 - p, "phase": "opening" if p < 20 else "middlegame",
                  "ts": 1780272000.0 + 5 * p + 600 * k} for p in range(1, n + 1)]
        if k == 1:   # a replayed move: the last version counts
            moves.append({**moves[-1], "accuracy": 12.0})
        if k == 2:   # an evaluation that is missing
            moves[11]["accuracy"] = None
        docs.append({"_id": f"g{k}", "speed": SPEEDS[k % 2], "base_s": 180, "white": f"p{k}",
                     "black": None if k == 3 else f"q{k}", "white_elo": 1500 + 100 * k, "black_elo": 1600,
                     "result": "1-0" if k == 4 else None, "moves": moves})
    docs.append({"_id": "empty", "speed": "blitz", "white": "x", "black": "y", "moves": []})
    return docs


def _one_side_at_a_time(docs, profiles, created, baselines, model):
    """The job's old loop: game_features of one side, live_player_vector, add_z_scores, age, model."""
    out = {}
    for d in docs:
        moves = pd.DataFrame(d.get("moves", []))
        if moves.empty:
            continue
        moves = moves.drop_duplicates("ply", keep="last")
        at = S1._event_time(moves["ts"].max())
        for side, name, elo, opp in (("w", d.get("white"), d.get("white_elo"), d.get("black_elo")),
                                     ("b", d.get("black"), d.get("black_elo"), d.get("white_elo"))):
            sm = moves[moves["side"] == side]
            if sm.empty or not name:
                continue
            game = {"game_id": d["_id"], "side": side, "player": name, "speed": d.get("speed"),
                    "elo": elo, "opp_elo": opp, "result": d.get("result"), "base_s": d.get("base_s")}
            gf = F.game_features(sm, game)
            vec = F.live_player_vector(profiles.get((name, d.get("speed"))), gf)
            row = pd.DataFrame([{**vec, "player": name, "speed": d.get("speed"), "month": at.strftime("%Y-%m")}])
            row = F.add_z_scores(row, baselines)
            row["account_age_days"] = S1._age_days(created.get(name), at)
            out[(d["_id"], side)] = {"risk": float(model.predict(row)[0]), "reasons": M.top_reasons(row.iloc[0]),
                                     "ply": int(sm["ply"].max()), "gf": gf}
    return out


def test_a_micro_batch_scores_as_one_side_at_a_time(model, baselines):
    rng = np.random.default_rng(11)
    docs = _docs(rng)
    profile = {c: float(rng.uniform(0, 90)) for c in F.PLAYER_FEATURE_COLS} | {   # a row of player_profiles
        "n_games": 7, "n_eval_games": 7, "acc_game_max": 92.0, "elo_mean": 1700.0, "player": "p0", "speed": "blitz"}
    profiles = {("p0", "blitz"): profile, ("q1", "bullet"): {**profile, "pct_best": None}}
    created = {"p0": datetime(2020, 5, 1, tzinfo=timezone.utc), "q4": datetime(2026, 5, 30, tzinfo=timezone.utc)}
    want = _one_side_at_a_time(docs, profiles, created, baselines, model)
    got = S1.score_frame(docs, profiles, created, baselines, model)
    assert len(want) == len(got) == 11   # 6 games x 2 sides, one without a black player, one without moves
    for r in got.to_dict("records"):
        w = want[(r["game_id"], r["side"])]
        assert r["risk"] == w["risk"] and r["reasons"] == w["reasons"] and r["ply"] == w["ply"]
        for k in F.GAME_FEATURE_COLS:
            a, b = r[k], w["gf"][k]
            if _missing(b):
                assert _missing(a), k
            else:
                assert a == pytest.approx(b, rel=1e-12, abs=1e-12), k
    assert S1.score_frame([docs[-1]], {}, {}, baselines, model).empty


def test_sessions_score_as_one_at_a_time(model, baselines):
    rng = np.random.default_rng(3)
    feats = []
    for k in range(5):
        f = {c: float(rng.uniform(0, 100)) for c in F.PLAYER_FEATURE_COLS}
        feats.append(f | {"player": f"s{k}", "month": "2026-06", "speed": SPEEDS[k % 2],
                          "band": None if k == 2 else 1400 + 200 * k})
    feats.insert(1, None)   # a session without features is not scored
    ages = [100.0, math.nan, math.nan, 2.0, 3000.0, 15.0]
    got = S1.session_scores(feats, ages, baselines, model)
    for f, age, (risk, reasons) in zip(feats, ages, got, strict=True):
        if f is None:
            assert (risk, reasons) == (None, [])
            continue
        vec = F.add_z_scores(pd.DataFrame([f]), baselines)
        vec["account_age_days"] = age
        assert risk == float(model.predict(vec)[0]) and reasons == M.top_reasons(vec.iloc[0])
    assert S1.session_scores([None, None], [1.0, 2.0], baselines, model) == [(None, []), (None, [])]


def test_scores_go_to_elasticsearch_in_one_bulk_request_from_the_driver(monkeypatch):
    calls = []
    monkeypatch.setattr(S1, "_es", object())
    monkeypatch.setattr(S1.storage, "es_bulk", lambda index, docs, id_field=None, es=None: calls.append(
        (index, docs, id_field)))
    S1.write_es([{"doc_id": "g1_w", "risk_score": 0.7, "reasons": ["acc_mean high", "think_cv low"]},
                 {"doc_id": "g1_b", "risk_score": 0.1, "reasons": []}], "game-scores-live")
    S1.write_es([], "alerts")   # nothing to write: no request
    assert len(calls) == 1
    index, docs, id_field = calls[0]
    assert (index, id_field) == ("game-scores-live", "_id")
    assert docs == [{"risk_score": 0.7, "_id": "g1_w", "reasons": "acc_mean high, think_cv low"},
                    {"risk_score": 0.1, "_id": "g1_b", "reasons": ""}]
