.PHONY: install test lint run eval fixtures demo-up demo-down

install:
	pip install -e ".[dev]"

test:
	python -m pytest

lint:
	ruff check src tests scripts

run:
	vigil serve

# Needs an LLM key in .env. Results land in evals/results/latest.md
eval:
	vigil eval

# Re-record telemetry fixtures from real runs of the buggy service (~8 minutes)
fixtures:
	python scripts/record_fixtures.py

demo-up:
	docker compose up -d --build

demo-down:
	docker compose down -v
