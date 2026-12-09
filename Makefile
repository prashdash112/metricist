RUN := cd backend && uv run --locked

.PHONY: install fmt lint types test check

install:
	cd backend && uv sync --locked

fmt:
	$(RUN) ruff format .
	$(RUN) ruff check --fix .

lint:
	$(RUN) ruff check .
	$(RUN) ruff format --check .

types:
	$(RUN) pyright

test:
	$(RUN) pytest

check: lint types test
