# Jinzo developer Makefile.
#
# Run ``make`` (no args) to see the list of targets. Every target is
# a thin wrapper around ``uv run ...`` so the venv is always the one
# resolved from ``pyproject.toml`` + ``uv.lock``.

.PHONY: help install sync lint format typecheck test test-unit test-fast \
        check invariants clean clean-caches

.DEFAULT_GOAL := help

help:  ## Show this help.
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z_-]+:.*?## / {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

# ─── Setup ────────────────────────────────────────────────────────
install: sync  ## Alias for `sync`.

sync:  ## Resolve and install dependencies into .venv via uv.
	uv sync

# ─── Quality gates ────────────────────────────────────────────────
lint:  ## Run ruff strict.
	uv run ruff check .

format:  ## Auto-format with ruff.
	uv run ruff format .

typecheck:  ## Run mypy strict on src + invariants + tools.
	uv run mypy src/jinzo audit verifiers tools

test:  ## Run all tests with coverage (per pyproject addopts).
	uv run pytest

test-unit:  ## Run unit tests only, no coverage (fast).
	uv run pytest tests/unit/ --no-cov

test-fast: test-unit  ## Alias for `test-unit`.

check: lint typecheck test  ## Lint + typecheck + full test suite.

# ─── Phase 0 utilities ────────────────────────────────────────────
invariants:  ## Print INVARIANT_HASH lines for verifiers/ and audit/.
	uv run python tools/check_invariants.py

# ─── Cleanup ──────────────────────────────────────────────────────
clean-caches:  ## Remove pytest/ruff/mypy caches and __pycache__ trees.
	rm -rf .pytest_cache .ruff_cache .mypy_cache htmlcov .coverage coverage.xml
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	find . -type f -name '*.pyc' -delete

clean: clean-caches  ## clean-caches plus build/dist artifacts (keeps .venv).
	rm -rf dist build
	find . -type d -name '*.egg-info' -prune -exec rm -rf {} +
