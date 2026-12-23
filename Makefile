.PHONY: check

check:
	@uv run --locked --quiet python scripts/check.py
