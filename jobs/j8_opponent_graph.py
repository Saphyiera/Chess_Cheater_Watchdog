"""J8 opponent graph: who played whom, over every month in the lake.

  * lake/opponent_pairs : one row per pair of players (a < b): games, a's points, draws, short decisive
                          games, first and last game, time controls, months, ratings, latest game ids
  * lake/player_graph   : per player: games, opponents, share of games against the most frequent one,
                          opponents Lichess banned or closed (labels as they are now), repeated pairings
  * MongoDB opponent_pairs (+ each side's highest model risk), graph_clusters, graph_farming and
    graph_summary, for the review app

Clusters: accounts Lichess banned (tosViolation) or that the model scores at or above the alert
threshold in some month, linked when two of them played each other; connected components with
Spark joins (common.graph.connected_components). Lichess pairs banned accounts with each other, so
a cluster of banned accounts is partly Lichess's own pairing pool, not collusion. Farming: series of
games one side nearly always won against an account that was banned or closed, new, or that lost
very short games (common.graph.farming).

Nothing here feeds the model: an opponent's ban is a label (see common.graph).

    spark-submit jobs/j8_opponent_graph.py [--months 2026-04 2026-05 2026-06]
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone

import pandas as pd

from common import config, storage
from common import graph as G
from common.spark import get_spark, lake_path
from jobs.j6_score_publish import _clean, score_month

MAX_IDS = 10       # latest game ids kept per pair


def pair_table(spark, months: list[str]):
    """Every pair of players who met, from the games table (one row per unordered pair)."""
    from pyspark.sql import functions as fn

    games = spark.read.parquet(lake_path("games")).where(fn.col("month").isin(months))
    white, black = fn.col("white"), fn.col("black")
    a_white = fn.col("a") == white
    pts = (fn.when(fn.col("result") == "1-0", 1.0).when(fn.col("result") == "0-1", 0.0)
           .when(fn.col("result") == "1/2-1/2", 0.5))
    g = (games.where(white.isNotNull() & black.isNotNull() & (white != "") & (black != "") & (white != black))
         .withColumn("a", fn.least(white, black)).withColumn("b", fn.greatest(white, black))
         .withColumn("w_pts", pts)
         .withColumn("a_pts", fn.when(a_white, fn.col("w_pts")).otherwise(1.0 - fn.col("w_pts")))
         .withColumn("a_elo", fn.when(a_white, fn.col("white_elo")).otherwise(fn.col("black_elo")))
         .withColumn("b_elo", fn.when(a_white, fn.col("black_elo")).otherwise(fn.col("white_elo"))))
    decisive = fn.col("w_pts").isNotNull() & (fn.col("w_pts") != 0.5)
    latest = fn.slice(fn.sort_array(fn.collect_list(fn.struct("utc_ts", "game_id")), asc=False), 1, MAX_IDS)
    return (g.groupBy("a", "b").agg(
        fn.count("*").alias("games"),
        fn.count("w_pts").alias("results"),
        fn.coalesce(fn.sum("a_pts"), fn.lit(0.0)).alias("a_pts"),
        fn.sum((fn.col("w_pts") == 0.5).cast("int")).alias("draws"),
        fn.sum((decisive & (fn.col("plies") <= G.SHORT_PLIES)).cast("int")).alias("short"),
        fn.min("utc_ts").alias("first_ts"), fn.max("utc_ts").alias("last_ts"),
        fn.array_sort(fn.collect_set("speed")).alias("speeds"),
        fn.array_sort(fn.collect_set("month")).alias("months"),
        fn.avg("a_elo").alias("a_elo"), fn.avg("b_elo").alias("b_elo"),
        fn.min_by("a_elo", "utc_ts").alias("a_elo_first"), fn.max_by("a_elo", "utc_ts").alias("a_elo_last"),
        fn.min_by("b_elo", "utc_ts").alias("b_elo_first"), fn.max_by("b_elo", "utc_ts").alias("b_elo_last"),
        latest.getField("game_id").alias("game_ids")))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--months", nargs="*", help="default: every month in the lake")
    ap.add_argument("--min-cluster", type=int, default=3, help="smallest group of accounts listed as a cluster")
    args = ap.parse_args()

    spark = get_spark("j8_opponent_graph")
    from pyspark.sql import functions as fn

    games = spark.read.parquet(lake_path("games"))
    months = args.months or sorted(r["month"] for r in games.select("month").distinct().collect())
    threshold = config.alert_threshold()

    # who is who: Lichess's verdict now (labels) and the model's highest risk in any month
    labels = storage.load_labels_pandas()
    people = G.statuses(labels)
    risk = []
    for m in months:
        version, _, scored = score_month(spark, m, labels)
        risk.append(scored.loc[scored["risk_score"].notna(), ["player", "risk_score"]])
    risk = (pd.concat(risk).groupby("player", as_index=False)["risk_score"].max()
            .rename(columns={"risk_score": "max_risk"}))
    people = people.merge(risk, on="player", how="outer")
    people["status"] = people["status"].fillna("unknown")
    # NaN would compare above any threshold in Spark: unscored players get null instead
    ppl = (spark.createDataFrame(people[["player", "status", "max_risk"]])
           .withColumn("max_risk", fn.nanvl("max_risk", fn.lit(None).cast("double"))).cache())
    print(f"{len(months)} months; {len(labels)} labelled players; {len(risk)} scored by {version}")

    pairs = pair_table(spark, months)
    pairs.coalesce(4).write.mode("overwrite").parquet(lake_path("opponent_pairs"))
    pairs = spark.read.parquet(lake_path("opponent_pairs")).cache()

    # per player: opponents and how many of them Lichess banned or closed
    sides = (pairs.select(fn.col("a").alias("player"), fn.col("b").alias("opp"), "games")
             .unionByName(pairs.select(fn.col("b").alias("player"), fn.col("a").alias("opp"), "games"))
             .join(ppl.select(fn.col("player").alias("opp"), fn.col("status").alias("opp_status")), "opp", "left"))

    def opp_is(*s):
        return fn.coalesce(fn.col("opp_status").isin(*s), fn.lit(False))

    prof = (sides.groupBy("player").agg(
        fn.sum("games").alias("games"), fn.count("*").alias("opponents"), fn.max("games").alias("top_opp_games"),
        fn.sum(opp_is(*G.CHECKED).cast("int")).alias("checked_opponents"),
        fn.sum(opp_is("flagged").cast("int")).alias("flagged_opponents"),
        fn.sum(fn.when(opp_is("flagged"), fn.col("games")).otherwise(0)).alias("games_vs_flagged"),
        fn.sum(opp_is("closed").cast("int")).alias("closed_opponents"),
        fn.sum(fn.when(opp_is("closed"), fn.col("games")).otherwise(0)).alias("games_vs_closed"),
        fn.sum((fn.col("games") >= G.REPEAT_GAMES).cast("int")).alias("repeat_opponents"),
        fn.sum(fn.col("games") * fn.col("games")).alias("_sq"))
        .withColumn("top_opp_share", fn.col("top_opp_games") / fn.col("games"))
        .withColumn("opp_concentration", fn.col("_sq") / (fn.col("games") * fn.col("games"))).drop("_sq")
        .join(ppl, "player", "left").fillna({"status": "unknown"}))
    prof.coalesce(4).write.mode("overwrite").parquet(lake_path("player_graph"))
    prof = spark.read.parquet(lake_path("player_graph"))

    # how much more often banned accounts meet than chance, and the ban rate by banned opponents
    checked = (pairs.join(ppl.select(fn.col("player").alias("a"), fn.col("status").alias("sa")), "a")
               .join(ppl.select(fn.col("player").alias("b"), fn.col("status").alias("sb")), "b")
               .where(fn.col("sa").isin(*G.CHECKED) & fn.col("sb").isin(*G.CHECKED)))
    c = checked.agg(fn.count("*").alias("pairs"),
                    fn.sum(((fn.col("sa") == "flagged") & (fn.col("sb") == "flagged")).cast("int")).alias("ff"),
                    fn.sum((fn.col("sa") == "flagged").cast("int") + (fn.col("sb") == "flagged").cast("int"))
                    .alias("f_deg")).first()
    expected = G.pairs_vs_chance(c["pairs"], c["ff"], c["f_deg"])
    windows = [{"month": r["month"], "from": G._iso(r["from"]), "to": G._iso(r["to"]), "games": r["games"]}
               for r in games.where(fn.col("month").isin(months)).groupBy("month")
               .agg(fn.min("utc_ts").alias("from"), fn.max("utc_ts").alias("to"), fn.count("*").alias("games"))
               .orderBy("month").collect()]
    rates = G.flag_rate_by_share(prof.where(fn.col("status").isin(*G.CHECKED))
                                 .select("status", "flagged_opponents", "checked_opponents").toPandas())
    sizes = pairs.agg(fn.count("*").alias("pairs"), fn.sum("games").alias("games"),
                      *[fn.sum((fn.col("games") >= k).cast("int")).alias(f"met{k}") for k in (2, 3, 5)]).first()

    # clusters: banned or high-risk accounts that played each other
    nodes = ppl.where((fn.col("status") == "flagged") | (fn.col("max_risk") >= threshold)).select("player")
    sus = (pairs.join(fn.broadcast(nodes.select(fn.col("player").alias("a"))), "a")
           .join(fn.broadcast(nodes.select(fn.col("player").alias("b"))), "b")
           .select("a", "b", "games", "speeds", "months").cache())
    comp, rounds = G.connected_components(sus.select(fn.col("a").alias("src"), fn.col("b").alias("dst")))
    clusters = G.cluster_docs(comp.toPandas(), sus.toPandas(), people, threshold, args.min_cluster)
    print(f"clusters: {nodes.count()} banned or high-risk accounts, {sus.count()} pairs among them, "
          f"components in {rounds} rounds; {len(clusters)} clusters of {args.min_cluster}+ "
          f"(largest {clusters[0]['size'] if clusters else 0})")

    # rating farming: one-sided series of 3+ games
    share = fn.col("a_pts") / fn.col("results")
    cand = pairs.where((fn.col("results") >= G.FARM_MIN_GAMES)
                       & ((share >= G.FARM_MIN_SHARE) | (share <= 1 - G.FARM_MIN_SHARE))).toPandas()
    farm = G.farming(cand, people)
    print(f"farming: {len(cand)} one-sided series of {G.FARM_MIN_GAMES}+ games, {len(farm)} with evidence")

    now = datetime.now(timezone.utc).isoformat()
    summary = {"_id": "latest", "months": months, "windows": windows, "built_at": now, "model_version": version,
               "alert_threshold": threshold, "players": prof.count(), "pairs": sizes["pairs"],
               "games": sizes["games"], "met2": sizes["met2"], "met3": sizes["met3"], "met5": sizes["met5"],
               "checked_pairs": c["pairs"], "banned_pairs": c["ff"], "banned_pairs_expected": expected,
               "flag_rate_by_share": rates, "cluster_nodes": nodes.count(), "cluster_pairs": sus.count(),
               "clusters": len(clusters), "cluster_rounds": rounds,
               "largest_cluster": clusters[0]["size"] if clusters else 0,
               "cluster_leads": sum(d["leads"] for d in clusters), "farming": len(farm),
               "rules": {"repeat_games": G.REPEAT_GAMES, "short_plies": G.SHORT_PLIES,
                         "farm_min_games": G.FARM_MIN_GAMES, "farm_min_share": G.FARM_MIN_SHARE,
                         "farm_new_days": G.FARM_NEW_DAYS, "farm_short_share": G.FARM_SHORT_SHARE,
                         "min_cluster": args.min_cluster}}

    db = storage.mongo_db()
    # pairs go to a new collection that replaces the old one in one step, so the app never sees half
    risk_of = ppl.select("player", "max_risk")
    docs = (pairs.join(risk_of.select(fn.col("player").alias("a"), fn.col("max_risk").alias("a_risk")), "a", "left")
            .join(risk_of.select(fn.col("player").alias("b"), fn.col("max_risk").alias("b_risk")), "b", "left")
            .drop("a_elo_first", "a_elo_last", "b_elo_first", "b_elo_last"))
    tmp = db["opponent_pairs_new"]
    tmp.drop()
    batch, n = [], 0
    for row in docs.toLocalIterator():
        d = row.asDict()
        d["_id"] = f"{d['a']}|{d['b']}"
        d["first_ts"], d["last_ts"] = G._iso(d["first_ts"]), G._iso(d["last_ts"])
        batch.append(_clean(d))
        if len(batch) == 5000:
            tmp.insert_many(batch, ordered=False)
            n, batch = n + len(batch), []
    if batch:
        tmp.insert_many(batch, ordered=False)
        n += len(batch)
    tmp.create_index("a")
    tmp.create_index("b")
    tmp.rename("opponent_pairs", dropTarget=True)

    db.graph_clusters.delete_many({})
    if clusters:
        db.graph_clusters.insert_many([{**d, "members": [_clean(m) for m in d["members"]]} for d in clusters])
    db.graph_clusters.create_index("members.player")
    db.graph_farming.delete_many({})
    if farm:
        db.graph_farming.insert_many([_clean(d) for d in farm])
    db.graph_farming.create_index("winner")
    db.graph_farming.create_index("loser")
    db.graph_summary.replace_one({"_id": "latest"}, _clean(summary), upsert=True)
    spark.stop()

    ratio = c["ff"] / expected if expected else float("nan")
    print(f"opponent_pairs: {n}; banned accounts met each other {c['ff']} times among {c['pairs']} checked pairs, "
          f"{ratio:.1f}x the {expected:.0f} expected by chance; graph_clusters: {len(clusters)}; "
          f"graph_farming: {len(farm)}")
    for r in rates:
        print(f"  banned opponents {r['bucket']:>10}: {r['players']:>6} players, "
              f"{(r['rate'] or 0):.1%} banned themselves")


if __name__ == "__main__":
    main()
