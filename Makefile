-include .env

# Small local version. Months and sizes can be overridden: make ingest MONTHS="2026-04" MAX_GAMES=200000
MONTHS       ?= 2026-01 2026-02 2026-03 2026-04 2026-05 2026-06
TRAIN_MONTHS ?= 2026-04 2026-05
TEST_MONTHS  ?= 2026-06
SCORE_MONTH  ?= 2026-06
MAX_GAMES    ?= 1000000
# unanalysed games J2 evaluates across all MONTHS (2,000 per three months)
GAPFILL      ?= 4000
SPARK        ?= spark://spark-master:7077
SUBMIT        = docker compose run --rm jobs spark-submit --master $(SPARK) --driver-memory 1500m --executor-memory 2500m

.PHONY: help env build up batch-up serve-up stream-up down ps logs topics ingest labels parse evals features review graph ui \
        baselines train score batch bench bench-report stream-bench stream-bench-report stream kibana test lint \
        sync-gcs clean-staging

help:
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | sed 's/:.*## /\t/' | column -t -s "$$(printf '\t')"

env:            ## create .env from .env.example
	@test -f .env || cp .env.example .env

build: env      ## build the app image (Spark 3.5.10 + Stockfish 19 + Python deps)
	docker compose build jobs

up: env         ## MongoDB + label crawler (always on)
	docker compose up -d mongo crawler

batch-up: up    ## + Spark master and worker
	docker compose --profile batch up -d

serve-up: up    ## + Elasticsearch and Kibana
	docker compose --profile serve up -d

stream-up: up   ## + Kafka, live producers, eval workers, streaming job, ES, Kibana
	docker compose --profile stream up -d

down:           ## stop everything
	docker compose --profile batch --profile serve --profile stream --profile tools down

ps:
	docker compose --profile batch --profile serve --profile stream ps

logs:           ## follow logs: make logs S=streaming
	docker compose logs -f $(S)

ingest:         ## stream filter: first MAX_GAMES games of each month -> chunks + coverage
	for m in $(MONTHS); do docker compose run --rm jobs python -m ingest.stream_filter --month $$m --max-games $(MAX_GAMES) --chunk-mb 64; done

labels:         ## label crawler status
	docker compose run --rm jobs python -m tools.status

parse:          ## J1 chunks -> games, moves
	$(SUBMIT) jobs/j1_parse_pgn.py --months $(MONTHS)

evals:          ## J2 Stockfish gap-fill + calibration
	$(SUBMIT) jobs/j2_eval_gapfill.py --months $(MONTHS) --max-games $(GAPFILL)

features:       ## J3 game and player features
	$(SUBMIT) jobs/j3_features.py --months $(MONTHS)

baselines:      ## J4 speed x band baselines
	$(SUBMIT) jobs/j4_baselines.py --months $(TRAIN_MONTHS)

train:          ## J5 models, evaluated on TEST_MONTHS
	$(SUBMIT) jobs/j5_train.py --train-months $(TRAIN_MONTHS) --test-months $(TEST_MONTHS)

score:          ## J6 score, publish to ES, refresh watchlist and profiles
	$(SUBMIT) jobs/j6_score_publish.py --month $(SCORE_MONTH)

review:         ## J7 review queue + game pages for the web app (MongoDB)
	$(SUBMIT) jobs/j7_review_export.py --month $(SCORE_MONTH)

graph:          ## J8 opponent graph: pairs, clusters of banned or high-risk accounts, rating farming (lake + MongoDB)
	$(SUBMIT) jobs/j8_opponent_graph.py

batch: parse evals features baselines train score review graph   ## the whole batch layer

bench:          ## scaling benchmark of J1 J3 J4 J5, lake on a Docker volume (stop stream and serve first; ~1 h) -> docs/benchmark.md
	docker compose run --rm -v cheater-hunter-bench:/bench jobs python -m tools.benchmark --bench-dir /bench

bench-report:   ## rewrite docs/benchmark.md and its charts from bench/results.jsonl
	docker compose run --rm --no-deps jobs python -m tools.benchmark --report

stream-bench:   ## speed layer benchmark: June replayed through a second streaming job (stop streaming, producers, eval-workers first; ~35 min) -> docs/stream_benchmark.md
	docker compose run --rm jobs python -m tools.stream_bench load --label optimized
	docker compose run --rm jobs python -m tools.stream_bench faithful --label optimized
	docker compose run --rm --no-deps jobs python -m tools.stream_bench report

stream-bench-report: ## rewrite docs/stream_benchmark.md and its charts from bench/stream_results.jsonl
	docker compose run --rm --no-deps jobs python -m tools.stream_bench report

ui:             ## review web app -> http://localhost:8088
	docker compose --profile serve up -d ui

kibana:         ## import data views and the dashboard
	docker compose run --rm jobs python -m kibana.setup

test:           ## unit tests (locally: .venv/Scripts/python -m pytest)
	docker compose run --rm --no-deps jobs python -m pytest -q tests

lint:
	docker compose run --rm --no-deps jobs ruff check .

sync-gcs:       ## archive the lake and models to the GCS bucket
	gcloud storage rsync -r data/lake $(GCS_BUCKET)/lake && gcloud storage rsync -r data/models $(GCS_BUCKET)/models

clean-staging:  ## delete parsed chunks (after J1)
	rm -rf data/staging/chunks
