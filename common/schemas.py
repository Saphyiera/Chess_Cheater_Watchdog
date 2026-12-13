"""Spark schemas of the lake tables (imported lazily so non-Spark code does not need pyspark)."""
from __future__ import annotations

from common import features as F


def games_schema():
    from pyspark.sql import types as T

    return T.StructType([
        T.StructField("game_id", T.StringType(), False),
        T.StructField("utc_ts", T.TimestampType()),
        T.StructField("speed", T.StringType()),
        T.StructField("base_s", T.IntegerType()),
        T.StructField("inc_s", T.IntegerType()),
        T.StructField("white", T.StringType()),
        T.StructField("black", T.StringType()),
        T.StructField("white_elo", T.IntegerType()),
        T.StructField("black_elo", T.IntegerType()),
        T.StructField("result", T.StringType()),
        T.StructField("termination", T.StringType()),
        T.StructField("eco", T.StringType()),
        T.StructField("plies", T.IntegerType()),
        T.StructField("has_eval", T.BooleanType()),
        T.StructField("eval_source", T.StringType()),
    ])


def moves_schema():
    from pyspark.sql import types as T

    return T.StructType([
        T.StructField("game_id", T.StringType(), False),
        T.StructField("ply", T.IntegerType()),
        T.StructField("side", T.StringType()),
        T.StructField("san", T.StringType()),
        T.StructField("eval_cp", T.DoubleType()),
        T.StructField("mate", T.IntegerType()),
        T.StructField("clock_s", T.DoubleType()),
        T.StructField("think_s", T.DoubleType()),
        T.StructField("win_pct", T.DoubleType()),
        T.StructField("win_drop", T.DoubleType()),
        T.StructField("accuracy", T.DoubleType()),
        T.StructField("cp_loss", T.DoubleType()),
        T.StructField("phase", T.StringType()),
    ])


def game_features_schema():
    from pyspark.sql import types as T

    fields = [
        T.StructField("game_id", T.StringType()), T.StructField("side", T.StringType()),
        T.StructField("player", T.StringType()), T.StructField("speed", T.StringType()),
        T.StructField("utc_ts", T.TimestampType()), T.StructField("month", T.StringType()),
        T.StructField("n_moves", T.IntegerType()), T.StructField("n_eval_moves", T.IntegerType()),
    ]
    fields += [T.StructField(c, T.DoubleType()) for c in F.GAME_FEATURE_COLS if c not in ("n_moves", "n_eval_moves")]
    return T.StructType(fields)


def player_features_schema():
    from pyspark.sql import types as T

    fields = [T.StructField(c, T.StringType()) for c in F.PLAYER_KEY_COLS]
    fields += [T.StructField("n_games", T.IntegerType()), T.StructField("n_eval_games", T.IntegerType())]
    fields += [T.StructField(c, T.DoubleType()) for c in F.PLAYER_FEATURE_COLS if c not in ("n_games", "n_eval_games")]
    fields += [T.StructField("band", T.IntegerType())]
    return T.StructType(fields)


def move_event_schema():
    """Value of moves.evaluated (JSON)."""
    from pyspark.sql import types as T

    return T.StructType([
        T.StructField("type", T.StringType()),          # "move" or "end"
        T.StructField("game_id", T.StringType()),
        T.StructField("source", T.StringType()),        # tv or watchlist
        T.StructField("speed", T.StringType()),
        T.StructField("base_s", T.IntegerType()),
        T.StructField("inc_s", T.IntegerType()),
        T.StructField("white", T.StringType()),
        T.StructField("black", T.StringType()),
        T.StructField("white_elo", T.IntegerType()),
        T.StructField("black_elo", T.IntegerType()),
        T.StructField("ply", T.IntegerType()),
        T.StructField("side", T.StringType()),
        T.StructField("uci", T.StringType()),
        T.StructField("fen", T.StringType()),           # position after the move
        T.StructField("eval_cp", T.DoubleType()),
        T.StructField("mate", T.IntegerType()),
        T.StructField("clock_s", T.DoubleType()),
        T.StructField("think_s", T.DoubleType()),
        T.StructField("win_pct", T.DoubleType()),
        T.StructField("win_drop", T.DoubleType()),
        T.StructField("accuracy", T.DoubleType()),
        T.StructField("cp_loss", T.DoubleType()),
        T.StructField("phase", T.StringType()),
        T.StructField("engine_best", T.StringType()),     # engine's best move before this move
        T.StructField("engine_best_san", T.StringType()),
        T.StructField("engine_match", T.BooleanType()),   # the player chose it
        T.StructField("best_after", T.StringType()),      # engine's best reply after this move
        T.StructField("result", T.StringType()),
        T.StructField("ts", T.DoubleType()),            # producer timestamp (epoch s): event time
        T.StructField("sent_ts", T.DoubleType()),       # replays only: when the event was sent, for latency
    ])
