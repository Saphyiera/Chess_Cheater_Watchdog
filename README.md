# Chess Cheater Watchdog

Spots likely engine users on Lichess from three signals: move quality that's too good for the player's rating, clock use that's too regular, and results that jump suddenly. It uses a Lambda architecture. A **batch layer** (Spark) learns from the monthly Lichess dumps, labelled with the `tosViolation` flags from the Lichess users API. A **speed layer** (Kafka, Stockfish workers and Spark Structured Streaming) scores live games with the batch model. Kibana shows both, and a **review web app** lets a person check flagged players game by game and watch live games.

This is the **small local version**. It streams only the first `MAX_GAMES` games of each monthly dump (1 million by default) instead of the full 29 GB file, and is sized for a 16 GB laptop. The lake holds January to June 2026: a million games is about the first 11 hours of each month's first day (651,904 games kept, those Lichess analysed plus a calibration sample). The model trains on April–May and is tested on June; the other months are scored with it and add players, history and opponents.

```
Lichess dumps ──► stream filter ──► chunks ──► J1 parse ─► J2 Stockfish gap-fill ─► J3 features ─► J4 baselines ─► J5 train ─► J6 score ─► J7 review export ─► J8 opponent graph
Lichess users API ──► label crawler ──► MongoDB labels ──────────────────────────────────────────────┘                  │
Lichess TV + watchlist ──► producers ──► Kafka ──► eval workers ──► S1 streaming (model from J5) ──► Elasticsearch ──► Kibana
                                          └──────────────────────────────────► MongoDB live_games, live_players ──► review web app (:8088)
```

## Layout

| Path | What |
| --- | --- |
| `common/` | Code shared by every layer: chess formulas, the PGN parser, feature definitions, models, storage helpers |
| `ingest/` | `stream_filter.py`, `label_crawler.py`, `live_producers.py` |
| `workers/eval_worker.py` | Stockfish pool: `moves.live` → `moves.evaluated` |
| `jobs/j1…j8` | PySpark batch jobs (J7 exports the review queue and game pages to MongoDB; J8 builds the opponent graph) |
| `streaming/s1_live_scoring.py` | Spark Structured Streaming job: a score per live game (5-second micro-batches) and per player across their live games (stateful, 10-second micro-batches; session logic in `common/sessions.py`) |
| `ui/` | Review web app: FastAPI (`app.py`), Kafka tail for instant boards (`live_tail.py`), plain-JS page (`static/`), piece sets (`static/pieces/`, see its `CREDITS.md`) |
| `kibana/` | `setup.py` builds and imports the dashboard: 8 charts and 3 live tables (`dashboard.ndjson`) |
| `tools/` | `status.py`, `load_labels.py`, `local_pipeline.py` (the batch logic in pandas, no Docker needed), `benchmark.py` and `bench_report.py` (batch scaling benchmark), `stream_bench.py` and `stream_report.py` (speed layer benchmark: June replayed through a second streaming job) |
| `bench/`, `docs/` | Raw benchmark results (`results.jsonl`, `stream_results.jsonl`, `host.json`) and the reports built from them (`docs/benchmark.md`, `docs/stream_benchmark.md`) |

## Getting started (Windows)

1. Install Docker Desktop with the WSL2 backend. Give WSL2 enough memory in `%UserProfile%\.wslconfig`, then run `wsl --shutdown`:
   ```ini
   [wsl2]
   memory=12GB
   processors=10
   ```
2. Install `make` with `choco install make`, or run the commands from the `Makefile` by hand.
3. Run `make env` and edit `.env`: set `HASH_SALT`, and optionally `LICHESS_TOKEN`.
4. Run `make build` to build the app image (Spark 3.5.10, Stockfish 19 and the Python dependencies).

Tested on this laptop with Docker's default 8 GB of memory and no `make`. The jobs ran in Spark local mode inside the `jobs` container instead of on the standalone cluster:
```sh
docker compose run --rm jobs spark-submit --master "local[6]" --driver-memory 3g jobs/j3_features.py --months 2026-04 2026-05 2026-06
```
Measured run times for the 3 × 1M-game slice, with the lake in `data/`: J1 4 min, J2 11 min, J3 3 min (vectorized features; it was 52 min with one pandas call per game), J4–J6 1–3 min each, J7 1 min. How these change with the data size, the number of cores and the disk: [docs/benchmark.md](docs/benchmark.md).

### Batch layer
```sh
make up            # MongoDB + label crawler (leave it running: about 120k players a day)
make ingest        # stream filter: first 1M games of each month, Jan–Jun 2026
make batch-up      # Spark master + worker
make serve-up      # Elasticsearch + Kibana
make batch         # J1 parse → J2 evals → J3 features → J4 baselines → J5 train → J6 score → J7 review → J8 graph
make kibana        # import the dashboard → http://localhost:5601
make ui            # review web app → http://localhost:8088
make labels        # status of chunks, lake, labels, models
```

### Speed layer (live demo)
```sh
make stream-up     # Kafka, live producers, eval workers, streaming job (+ ES and Kibana)
make logs S=streaming
```

The demo is busy on the laptop; stop the batch services first (`docker compose stop spark-master spark-worker`).

The streaming job runs two queries on the evaluated moves:
- **Games** (every 5 s): each live game's moves go to MongoDB `live_games`; each side is scored with the batch model, blended with the player's history; above the alert threshold an alert goes to Elasticsearch and Kafka.
- **Player sessions** (every 10 s): Spark keeps a state per player and time control (`applyInPandasWithState` with an event-time timeout): the moves of every live game we saw them play, until they have been idle for 30 minutes. Each changed session is scored like a batch player-month, with the same features and model, and written to MongoDB `live_players` and Elasticsearch `player-sessions-live`. One game is weak evidence, a run of them is not: a session of 2+ games and 30+ evaluated moves above the threshold raises a player alert (`kind: player` in the `alerts` index and topic). The state and Kafka offsets are kept in `data/checkpoints/s1_sessions`, so a restart resumes the sessions.

**Replay benchmark** (`make stream-bench`, about 35 minutes; stop the live streaming job, producers and eval workers first). `tools/stream_bench.py` replays June's games from the lake through a second copy of the streaming job, with topics, collections, indices and checkpoints of its own (`STREAM_NS=replay`), so the live system is untouched. It steps up the number of games played at once and times each move from Kafka to its score, then replays the first 30 minutes of June 1 in event-time order, 20 times faster than real time, and compares the stream's results with the batch layer's. Up to 800 games at once, 95% of moves are scored within 9 s; before the changes it led to, 25 games at once already took 15 s. Charts, tables and what changed: [docs/stream_benchmark.md](docs/stream_benchmark.md).

### Review web app (http://localhost:8088)

Started by the `serve` and `stream` profiles (`docker compose --profile stream up -d ui`). Run J7 first (`make review`).

- **Review queue**: the month's 300 top-risk players with their reasons, whether Lichess has already banned them, and your decision. Filter by time control, status or name.
- **Player page**: how the model got to the risk score (one bar per signal, from the model's starting point to the score: see Design notes), z-scores against players of the same rating and time control, their most accurate games, a think time vs difficulty chart over those games, their live games and live sessions, and buttons to mark the player cheating, clean or unsure, with a note (stored in MongoDB `reviews`, kept across J7 reruns).
- **Game page** (batch or live): a board you can step through (arrow keys), the move list with suspicious moves marked, White's win chance, per-move accuracy and think time (click a chart to jump), and a "why flagged" panel comparing this game's features with similar players' games. On a live game the board moves about 0.1 s after Lichess sends the move (server-sent events from the Kafka tail), and the clock of the side to move counts down; when the player has played other live games in a row, the panel also shows their session: every game with its result and accuracy, and the risk of all of them together.
- **Think time vs difficulty**: honest players slow down when the position gets sharp; someone copying an engine takes about the same time on every move. The chart puts each move of the player at its difficulty (how many points of win chance the opponent's last move swung) and think time, with their median per difficulty bucket, over the middle half and median of players of the same time control and rating band who were not flagged (J7 writes these per-bucket quartiles to `review_think_curves`). A sentence above it compares the player's calm and sharp moves with the peers'; the numbers are in a table under the chart.
- **Board**: a green board in the style of the big chess sites, with pieces that slide from square to square. Drag a piece or click it and then its target; only legal moves are accepted (promotion asks for the piece; castle by moving the king two squares or onto its rook). Right-drag draws an arrow, right-click marks a square, a left click clears them. Choose the piece set at the top right: the sets are open-licensed Lichess sets (credits and licences in `ui/static/pieces/CREDITS.md`). The speaker button there turns the move and alert sounds on or off.
- **Predict and analyse**: move a piece yourself and the board turns light. On a live game this is a prediction, as a commentator would show it: your moves stay in your browser and never reach the game. When the player really moves, a banner, a sound and the tab title tell you, with whether you guessed the move, and the page keeps a score of your guesses for that game. On a finished game it is an analysis line. Either way Stockfish evaluates every position of your line and shows its best continuation. Esc (or the button) goes back to the game. The rules and these evals come from the server (`/api/position`, `/api/eval`: python-chess and Stockfish at 200k nodes).
- **Live screen**: tick games to watch them side by side. Boards update from Kafka as soon as Lichess sends a move; evals and risk scores follow a few seconds later. Each card can be played on for a prediction too (↶ takes back your move, ⟲ returns to the game). "Follow a game" takes any Lichess game URL: the producers pick it up through MongoDB `follow_requests` (up to 8 followed games besides TV). "Players across games" lists the live sessions from the streaming job: each player's live games in one time control as chips (colour, result, accuracy), scored together, player alerts first.
- **Investigate**: type any Lichess username. The app downloads their last 10–60 rated games, runs Stockfish on every move that has no Lichess eval, and scores each time control with the current model against the stored peer baselines. It takes about 10 s for 20 games. You get a verdict per time control (risk compared with the alert threshold, how the model got there, and the z-score reasons) and a table of the games, each with its engine-match rate and longest streak, that opens the game page. Results go to MongoDB `investigations`; the game pages go to `review_games`.
- **Engine match**: each move shows whether it was the engine's top choice (underlined in the move list). Boards can draw the engine's best reply as an arrow, and a ⚡ meter counts top-engine moves after the opening and the current streak (highlighted at 5 in a row). On the live screen a card flashes "⚡ engine move" when a player hits the engine's choice. Batch games evaluated by Lichess have no top-move data: "Run Stockfish on this game" adds it (about 1–2 s).
- **Find the move**: a puzzle drawn from the suspect's own game, using the positions where they found the strongest moves. You play from that position, and Stockfish (top 3 lines) grades your move against theirs and says when theirs was the only good move. Link straight into it with `#/game/<id>?puzzle=1`.
- **Opponents**: who played whom in the lake's games (J8, `make graph`). Accounts Lichess banned met each other 8.9 times as often as chance would have it over January–June. The tab lists the clusters of banned or high-risk accounts that played each other, drawn as a network, with the high-risk accounts Lichess has not banned as the leads to review, and the series of games that look like rating farming (one side took nearly all the points against an account that was banned or closed, new, or lost very short games). A player page shows their opponents, their cluster and any such series.

Player names are shown in the app: it is a local reviewer tool. Elasticsearch and Kibana keep showing only salted hashes.

### Without Docker
```sh
py -3.12 -m venv .venv && .venv\Scripts\pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest
.venv\Scripts\python -m ingest.stream_filter --month 2026-04 --max-games 200000
.venv\Scripts\python -m ingest.label_crawler          # writes data/labels/*.jsonl
.venv\Scripts\python -m tools.local_pipeline --train 2026-04
```

The crawler always writes JSONL files under `data/labels/` as well as to MongoDB. Once MongoDB is up, `python -m tools.load_labels` imports the labels collected before it.

## Design notes

- **One feature definition.** `common/features.py` is pure pandas. Batch runs it through `applyInPandas`; streaming runs it on the live games of each micro-batch. A player therefore gets the same numbers from both layers.
- **Fast parsing.** Lichess dumps already contain `[%eval]` and `[%clk]`, so J1 parses with regular expressions (about 3,000 games/s per core). python-chess is used only where a board is needed (J2 and the eval workers).
- **Labels are noisy.** `tosViolation` covers any terms-of-service breach, not only engine use. Accounts that are closed but not flagged are left out of training.
- **Elasticsearch from streaming** goes through `foreachBatch` and one bulk request from the driver (the Python client). The es-hadoop streaming sink is broken on Spark 3.5.1+, and its batch write is a small Spark job that has to wait for a free task slot: behind the session query's state step it waited up to a minute. The batch jobs write the same way (`storage.es_bulk`).
- **Honest test set.** With the time split (train April–May, test June), June players who also played in April or May are removed from the test set: their label is the same in every month, so keeping them would reward recognising players rather than behaviour. Run J5 with `--keep-overlap` to see the optimistic numbers.
- **Alert threshold from the model.** J5 sets the alert threshold at the best model's score for the top 1% of test-month players (`ALERT_RATE`) and stores it in `models/current.json`; J6, the streaming job and the review app all read it. Setting `ALERT_THRESHOLD` in `.env` forces a fixed value instead.
- **Lichess-analysed games are a biased sample**: someone asked for the analysis. J2 evaluates a random calibration sample of unanalysed games, and compares our evaluations with Lichess's on the same moves (`lake/eval_calibration`).
- **Live sessions as Spark state.** The per-player sessions are kept by Spark (`applyInPandasWithState`), not in MongoDB: the state is checkpointed with the Kafka offsets, so a restart neither loses nor double-counts moves, and the event-time timeout (watermark 2 minutes, session gap 30 minutes) closes a session from the data's own clock, not the wall clock. The session logic itself (`common/sessions.py`) is plain Python and pandas, unit-tested without Spark. A session splits wherever the player was idle for 30 minutes of event time, also inside one micro-batch, so sessions do not depend on how the events were cut into micro-batches (a job catching up after a pause gets them in one big batch). The state step only folds the new events in; the driver then computes the features of all the sessions a micro-batch changed in one pass. Sessions are scored with the batch features and model, so a session and a batch month mean the same thing.
- **Why a score.** For the LightGBM model, J7 and the investigations store each player's exact per-feature contributions (TreeSHAP, LightGBM's `pred_contrib`, `models.explain`). They add up to the score on the model's log-odds scale. The player page turns them into score points, biggest push first, starting from the model's average (15% for v002). In points a push depends on the bars before it, because the same log-odds step moves the score more near 50% than near 0% or 100%. A feature and its z-score against peers count as one signal. The other models fall back to the z-score reasons. The chart showed a weakness of v002 straight away: an unknown account age (a player the label crawler has not reached yet) pulls the score down. For one queued player it costs 34 points: 89% with the age unknown, 94–98% with any known age. Only 118 of the 101,697 training rows had no known age, but 80,404 of the 122,187 June players (66%) have none yet.
- **The opponent graph is not a model feature.** J8 links banned or high-risk accounts that played each other and finds the connected groups with Spark joins (label propagation, `common/graph.py`). Lichess pairs accounts it has marked with each other, and we do not know when an account was marked, so many games against banned accounts were played after the ban: as a feature, the graph would leak the label. It is there for reviewers.
- **Speed layer capacity.** The replay benchmark ([docs/stream_benchmark.md](docs/stream_benchmark.md)) found the streaming job scoring each side of each game on its own: a pandas frame, the features, the z-score join and a model call per side, 113 ms per game, nearly all of it pandas' fixed costs. The session query did the same per player inside Spark's state step, and held the job's two task slots while the game query's Elasticsearch write, a small Spark job, waited for one. Each micro-batch is now scored in one pass with the same vectorized feature functions as J3 and J4 (0.5 ms per game), the session features are computed on the driver after the state step, and Elasticsearch is written from the driver: the job scores 95% of moves within 9 s up to 800 games at once, 148 moves a second (before the changes, 25 games at once already took 15 s). The live demo follows about 10 games: 3 TV channels and up to 8 followed games.
- **Scaling.** `make bench` (`tools/benchmark.py`) times J1, J3, J4 and J5 on 1M to 3M games scanned and on 1 to 8 cores; [docs/benchmark.md](docs/benchmark.md) has the charts and tables. Where the lake lives matters nearly as much as the cores. With the lake in `data/`, a Windows folder that Docker reaches over 9p, the four jobs take 534 s for 3M games on 6 cores; on a Docker volume they take 315 s. J3 is the worst case, 3.3× slower on the Windows folder, because every Parquet file open, `stat` and rename is a round trip to Windows. The real lake stays in `data/` anyway, so that Windows tools can read it. On the volume, J1 grows in step with the data (about 52 s per million games scanned) and the other jobs grow more slowly. The four jobs run 2.4× faster on 8 cores than on 1 but gain little past 6: J1 parses at most 5 chunks at once (a zstd file cannot be split), LightGBM in J5 takes every CPU whatever Spark is given, and past 4 busy cores the work lands on efficiency cores or shared threads.

## Machine
GPU: RTX 3050 Laptop 4 GB (not used: Stockfish and Spark are CPU-bound) · RAM: 16 GB · 12 cores
