from ingest.label_crawler import parse_users
from ingest.live_producers import Producers


def test_parse_users_labels():
    users = [
        {"id": "cheater1", "tosViolation": True, "createdAt": 1700000000000},
        {"id": "closed1", "disabled": True},
        {"id": "clean1", "createdAt": 1600000000000},
    ]
    recs = {r["_id"]: r for r in parse_users(["cheater1", "closed1", "clean1", "gone1"], users)}
    assert recs["cheater1"]["tos_violation"] and not recs["cheater1"]["disabled"]
    assert recs["closed1"]["disabled"] and not recs["closed1"]["tos_violation"]
    assert not recs["clean1"]["tos_violation"] and recs["clean1"]["created_at"].startswith("2020-09-13")
    assert recs["gone1"]["found"] is False


def test_ply_from_fen():
    # after 1. e4 (white's move, ply 1) black is to move, fullmove 1
    assert Producers.ply_from_fen("rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1") == (1, "w")
    # after 1... e5 (black's move, ply 2) white is to move, fullmove 2
    assert Producers.ply_from_fen("rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2") == (2, "b")
    # the TV sample: white to move at fullmove 22 -> black just played ply 42
    assert Producers.ply_from_fen("r2q2k1/1pp3pp/3p4/2nPP2b/1pP1N3/1P2p1PP/P1Q3B1/5RK1 w - - 1 22") == (42, "b")
