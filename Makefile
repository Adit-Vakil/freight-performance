# Freight Performance & Demand Analytics. All targets run from the repo root.
PY ?= .venv/bin/python
PIP_INSTALL = uv pip install --python $(PY)

.PHONY: setup demo smoke test lint format dashboard incremental-demo export up down demo-postgres test-postgres

setup:  ## create .venv and install pinned dependencies + the package (editable)
	@command -v uv >/dev/null 2>&1 || { echo "uv not found: pip install uv (or see README for plain pip)"; exit 1; }
	uv venv --python 3.11 .venv
	$(PIP_INSTALL) -r requirements.lock
	$(PIP_INSTALL) -e . --no-deps

demo:  ## full 50,000-shipment run on the SQLite fallback (no Docker needed)
	$(PY) -m freight reset-db
	$(PY) -m freight run-all
	@echo "Dashboard: make dashboard"

smoke:  ## small fast run (3,000 shipments) into data/freight_smoke.db
	$(PY) -m freight --config config/smoke.yaml reset-db
	$(PY) -m freight --config config/smoke.yaml run-all

test:  ## portable test suite (SQLite; the PostgreSQL test skips unless TEST_DATABASE_URL is set)
	$(PY) -m pytest

lint:
	$(PY) -m ruff check src tests dashboard

format:
	$(PY) -m ruff check --fix src tests dashboard

dashboard:
	$(PY) -m streamlit run dashboard/app.py

incremental-demo:
	$(PY) -m freight incremental-demo

export:  ## export marts to outputs/marts/*.csv (Power BI CSV route)
	$(PY) -m freight export-marts

up:  ## start PostgreSQL (needs Docker); copies .env.example -> .env on first run
	@test -f .env || cp .env.example .env
	docker compose up -d --wait

down:
	docker compose down

demo-postgres: up  ## full run against the Docker PostgreSQL
	DATABASE_URL=$$(grep ^DATABASE_URL .env | cut -d= -f2-) $(PY) -m freight reset-db
	DATABASE_URL=$$(grep ^DATABASE_URL .env | cut -d= -f2-) $(PY) -m freight run-all

test-postgres: up
	TEST_DATABASE_URL=$$(grep ^DATABASE_URL .env | cut -d= -f2-) $(PY) -m pytest -m postgres -v
