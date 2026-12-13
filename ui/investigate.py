"""Investigate any Lichess player on demand: fetch their recent rated games, run Stockfish over them,
and score them with the current batch model, using the same feature code as the batch and live layers.

One investigation runs at a time (a queue), with ENGINE_THREADS Stockfish processes. Progress and the
result go to MongoDB `investigations`; each game becomes a game page in `review_games`
(source = "investigation").
"""
from __future__ import annotations

import json
import logging
import math
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import joblib
import numpy as np
import pandas as pd
import requests

from common import config
from common import features as F
from common import models as M
from common import pgn as P
from common import review as R

log = logging.getLogger("ui.investigate")
ENGINE_THREADS = 3
PERF_TYPES = "bullet,blitz,rapid,classical"
MIN_PLIES = 12


def _clean(x):
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_clean(v) for v in x]
    if isinstance(x, (np.floating, float)):
        return None if math.isnan(x) else float(x)
    if isinstance(x, np.integer):
        return int(x)
    if isinstance(x, np.bool_):
        return bool(x)
    if isinstance(x, pd.Timestamp):
        return x.isoformat()
    return x


def load_model():
    cur = json.loads((config.MODELS_DIR / "current.json").read_text())
    vdir = config.MODELS_DIR / cur["version"]
    return (f"{cur['version']}/{cur['model']}", joblib.load(vdir / f"{cur['model']}.joblib"),
            pd.read_parquet(vdir / "baselines.parquet"))


class Investigator:
    def __init__(self, db_fn, baselines_fn):
        self.db_fn = db_fn
        self.baselines_fn = baselines_fn
        self.q: queue.Queue[tuple[str, int]] = queue.Queue()
        self.session = requests.Session()
        self._model = (None, None, None, 0.0)
        # persistent threads: each keeps one Stockfish process for the app's lifetime
        self.pool = ThreadPoolExecutor(ENGINE_THREADS, thread_name_prefix="inv-sf")
        threading.Thread(target=self._loop, name="investigator", daemon=True).start()

    # ------------------------------------------------------------ public
    def submit(self, name: str, max_games: int) -> dict:
        db = self.db_fn()
        doc = {"_id": name, "player": name, "status": "queued", "max_games": max_games,
               "requested_at": datetime.now(timezone.utc), "progress": {}, "error": None}
        db.investigations.replace_one({"_id": name}, doc, upsert=True)
        self.q.put((name, max_games))
        return {"player": name, "status": "queued", "position": self.q.qsize()}

    def recover(self) -> None:
        """Jobs cut off by a restart are marked as failed (they are not resumed)."""
        try:
            self.db_fn().investigations.update_many({"status": {"$in": ["queued", "running"]}},
                                                    {"$set": {"status": "error",
                                                              "error": "interrupted by a restart; run it again"}})
        except Exception:  # noqa: BLE001 - MongoDB not up yet
            pass

    # ------------------------------------------------------------ worker
    def _loop(self) -> None:
        while True:
            name, max_games = self.q.get()
            t0 = time.time()
            try:
                self.run(name, max_games)
                log.warning("investigation %s done in %.0f s", name, time.time() - t0)
            except Exception as exc:  # noqa: BLE001 - report the failure on the page
                log.exception("investigation %s failed", name)
                self._set(name, status="error", error=str(exc)[:300])

    def _set(self, name: str, **fields) -> None:
        self.db_fn().investigations.update_one({"_id": name}, {"$set": _clean(fields)})

    def model(self):
        version, model, baselines, ts = self._model
        if model is None or time.time() - ts > 300:
            version, model, baselines = load_model()
            self._model = (version, model, baselines, time.time())
        return version, model, baselines

    def fetch_user(self, name: str) -> dict:
        r = self.session.get(f"{config.LICHESS_URL}/api/user/{name}", headers=config.lichess_headers(), timeout=20)
        if r.status_code == 404:
            raise ValueError(f"no Lichess account called {name}")
        r.raise_for_status()
        return r.json()

    def fetch_games(self, name: str, max_games: int) -> list[str]:
        params = {"max": max_games, "rated": "true", "perfType": PERF_TYPES, "clocks": "true", "evals": "true",
                  "opening": "false"}
        with self.session.get(f"{config.LICHESS_URL}/api/games/user/{name}", params=params, stream=True,
                              headers=config.lichess_headers("application/x-chess-pgn"), timeout=(10, 120)) as r:
            if r.status_code == 429:
                raise RuntimeError("Lichess rate limit hit; try again in a minute")
            r.raise_for_status()
            return list(P.iter_games(line + "\n" for line in r.iter_lines(decode_unicode=True)))

    def run(self, name: str, max_games: int) -> None:
        started = time.time()
        self._set(name, status="running", stage="profile", started_at=datetime.now(timezone.utc))
        user = self.fetch_user(name)
        uid = user.get("id", name).lower()
        created = user.get("createdAt")
        profile = {"username": user.get("username", name), "title": user.get("title"),
                   "tos_violation": bool(user.get("tosViolation")), "disabled": bool(user.get("disabled")),
                   "created_at": datetime.fromtimestamp(created / 1000, timezone.utc).isoformat() if created else None,
                   "ratings": {p: (user.get("perfs", {}).get(p) or {}).get("rating")
                               for p in ("bullet", "blitz", "rapid", "classical")}}
        self._set(name, stage="games", profile=profile)

        texts = self.fetch_games(uid, max_games)
        parsed = []
        for text in texts:
            headers = P.headers_only(text)
            if headers.get("Variant", "Standard") != "Standard" or "FEN" in headers:
                continue
            res = P.parse_game(text)
            if res and len(res[1]) >= MIN_PLIES:
                parsed.append(res)
        if not parsed:
            raise ValueError("no rated standard games with at least 6 moves each")

        total = sum(len(mv) for _, mv in parsed)
        done = {"n": 0, "games": 0}
        lock = threading.Lock()
        self._set(name, stage="engine", progress={"positions": 0, "total": total, "games": 0, "n_games": len(parsed)})
        last_push = [0.0]

        def tick(_i, _n):
            with lock:
                done["n"] += 1
                if time.time() - last_push[0] > 1.0:
                    last_push[0] = time.time()
                    self._set(name, progress={"positions": done["n"], "total": total, "games": done["games"],
                                              "n_games": len(parsed)})

        def analyse(item):
            game, plies = item
            played = R.replay(plies)
            has_eval = bool(game["has_eval"])
            played = R.engine_pass(played, fill_evals=not has_eval, progress=tick)
            if not has_eval:   # derived values from our own evals, as J2 does
                base = [{"san": m["san"], "eval_cp": m["eval_cp"], "mate": m["mate"], "clock_s": m["clock_s"]}
                        for m in played]
                derived = P.annotate_plies(base, game["base_s"], game["inc_s"])
                played = [{**m, **d} for m, d in zip(played, derived, strict=False)]
                game["eval_source"] = "ours"
            with lock:
                done["games"] += 1
            return game, played

        analysed = list(self.pool.map(analyse, parsed))

        self._set(name, stage="scoring", progress={"positions": total, "total": total, "games": len(parsed),
                                                   "n_games": len(parsed)})
        version, model, baselines = self.model()
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        rows = []
        for game, moves in analysed:
            for side, player, elo, opp in (("w", game["white"], game["white_elo"], game["black_elo"]),
                                           ("b", game["black"], game["black_elo"], game["white_elo"])):
                for m in moves:
                    if m["side"] == side:
                        rows.append({**{k: m.get(k) for k in F.MOVE_COLS}, "game_id": game["game_id"], "side": side,
                                     "player": player, "speed": game["speed"], "utc_ts": game["utc_ts"],
                                     "month": month, "elo": elo, "opp_elo": opp, "result": game["result"],
                                     "base_s": game["base_s"]})
        gf = F.game_features_frame(pd.DataFrame(rows))
        mine = gf[gf["player"] == uid]
        pf = F.player_features_frame(mine)
        pf["band"] = pd.to_numeric(pf["band"])
        pf["created_at"] = profile["created_at"]
        pf = F.add_account_age(F.add_z_scores(pf, baselines), pd.DataFrame(columns=["player", "created_at"]),
                               at=datetime.now(timezone.utc).replace(tzinfo=None))
        pf["risk_score"] = model.predict(pf)
        pf["explain"] = M.explain(model, pf)
        threshold = config.alert_threshold()
        speeds = []
        for r in pf.sort_values("n_games", ascending=False).to_dict("records"):
            speeds.append({"speed": r["speed"], "n_games": r["n_games"], "n_eval_games": r["n_eval_games"],
                           "band": r["band"], "risk_score": r["risk_score"], "above": r["risk_score"] >= threshold,
                           "reasons": M.top_reasons(r), "acc_mean": r["acc_mean"], "pct_best": r.get("pct_best"),
                           "z": {k: r.get(f"z_{k}") for k in F.SUSPICION_DIRECTION}, "explain": r["explain"]})

        # game pages
        feats = {(r["game_id"], r["side"]): r for r in gf.to_dict("records")}
        peers_src = self.baselines_fn()
        games_out, now = [], datetime.now(timezone.utc).isoformat()
        db = self.db_fn()
        for game, moves in analysed:
            gid = game["game_id"]
            side = "w" if game["white"] == uid else "b"
            meta = _clean({k: game.get(k) for k in ("white", "black", "white_elo", "black_elo", "result",
                                                     "termination", "speed", "base_s", "inc_s", "eval_source")})
            meta["utc_ts"] = game["utc_ts"].isoformat() if game.get("utc_ts") else None
            meta["url"] = f"https://lichess.org/{gid}"
            meta["month"] = "investigation"
            features = {s: feats.get((gid, s), {}) for s in ("w", "b")}
            peers = {s: R.peers_for(peers_src, game["speed"], game["white_elo" if s == "w" else "black_elo"])
                     for s in ("w", "b")}
            view = R.game_view(meta, moves, features, peers)
            db.review_games.replace_one({"_id": gid}, _clean({"_id": gid, "source": "investigation",
                                                              "investigation": uid, "flagged_sides": [side],
                                                              "exported_at": now, **view}), upsert=True)
            f = features[side]
            sm = view["sides"][side]["summary"]
            score = {"1-0": 1.0, "0-1": 0.0, "1/2-1/2": 0.5}.get(game["result"])
            games_out.append({"game_id": gid, "side": side, "speed": game["speed"], "utc_ts": meta["utc_ts"],
                              "opponent": game["black"] if side == "w" else game["white"],
                              "opp_elo": game["black_elo"] if side == "w" else game["white_elo"],
                              "elo": game["white_elo"] if side == "w" else game["black_elo"],
                              "score": None if score is None else (score if side == "w" else 1 - score),
                              "acc_mean": f.get("acc_mean"), "pct_best": f.get("pct_best"), "acpl": f.get("acpl"),
                              "engine": sm["engine"], "engine_known": sm["engine_known"],
                              "engine_streak": sm["engine_streak"], "suspicious": sum(
                                  1 for m in view["moves"] if m["side"] == side and m["suspicious"]),
                              "eval_source": meta["eval_source"]})
        games_out.sort(key=lambda g: g["utc_ts"] or "", reverse=True)
        self._set(name, status="done", stage="done", model_version=version, threshold=threshold, speeds=speeds,
                  games=games_out, finished_at=datetime.now(timezone.utc), elapsed_s=round(time.time() - started, 1))
