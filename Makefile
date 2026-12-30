RUN := cd backend && uv run --locked
COMPOSE := docker compose -f deploy/compose.yaml --profile demo

.PHONY: install fmt lint types test check demo-up demo-down test-integration eval eval-live

install:
	cd backend && uv sync --locked

fmt:
	$(RUN) ruff format . ../deploy
	$(RUN) ruff check --fix . ../deploy

lint:
	$(RUN) ruff check . ../deploy
	$(RUN) ruff format --check . ../deploy

types:
	$(RUN) pyright

test:
	$(RUN) pytest

check: lint types test

# Starts the demo databases and waits until they're seeded. The metricist
# service in the same profile is left out; tests run their own.
demo-up:
	$(COMPOSE) up -d --wait postgres prometheus

# Stops them and deletes their data; the next demo-up seeds again.
demo-down:
	$(COMPOSE) down -v

test-integration:
	$(RUN) pytest -m integration

# Golden questions on the demo stack, with the fake model. Fails below
# backend/tests/evals/baseline.json.
eval:
	$(RUN) pytest -m eval -s

# The same questions sent to a real model. Needs METRICIST_EVAL_MODEL,
# METRICIST_LLM_API_KEY and optionally METRICIST_EVAL_PROVIDER (anthropic
# or openai). Costs money.
eval-live:
	METRICIST_EVAL_LIVE=1 $(RUN) pytest -m eval -s
