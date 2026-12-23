.PHONY: check scenario

check:
	@uv run --locked --quiet python scripts/check.py

scenario:
	@uv run --locked --quiet python scripts/scenario.py
