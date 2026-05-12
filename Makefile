# Jinzo developer Makefile.
#
# Run ``make`` (no args) to see the list of targets. Every target is
# a thin wrapper around ``uv run ...`` so the venv is always the one
# resolved from ``pyproject.toml`` + ``uv.lock``.

.PHONY: help install sync lint format typecheck test test-unit test-fast \
        test-integration check check-integration invariants \
        sandbox-doctor sandbox-lab-up sandbox-lab-down \
        cli run chat skill-list skill-add trace-show trace-replay \
        clean clean-caches

.DEFAULT_GOAL := help

# Forward extra ``make`` arguments verbatim to the CLI. Without this
# trick, ``make run "do X"`` would have ``make`` interpret ``do X`` as
# additional goals and bail with "No rule to make target 'do'".
ARGS = $(filter-out $@,$(MAKECMDGOALS))
%:
	@:

help:  ## Show this help.
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z_-]+:.*?## / {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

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

test-integration:  ## Run integration tests (requires docker; gated by JINZO_INTEGRATION=1).
	JINZO_INTEGRATION=1 uv run pytest tests/integration/ -m integration --no-cov

check: lint typecheck test  ## Lint + typecheck + full test suite.

check-integration: check test-integration  ## `check` plus the docker-gated integration suite (M1.2).

# ─── Phase 0 utilities ────────────────────────────────────────────
invariants:  ## Print INVARIANT_HASH lines for verifiers/ and audit/.
	uv run python tools/check_invariants.py

# ─── CLI entry points ─────────────────────────────────────────────
cli:  ## Run the jinzo CLI. Pass args after `--`, e.g. `make cli -- run "hi"`.
	uv run jinzo $(filter-out --,$(ARGS))

run:  ## Run a single-turn model call. Usage: `make run -- "prompt here"`.
	uv run jinzo run $(filter-out --,$(ARGS))

chat:  ## Start an interactive chat session. Usage: `make chat -- --max-tokens 64`.
	uv run jinzo chat $(filter-out --,$(ARGS))

skill-list:  ## List discoverable SKILL.md folders.
	uv run jinzo skill list

skill-add:  ## Register an MCP server. Usage: `make skill-add -- /path/to/server --name foo`.
	uv run jinzo skill add $(filter-out --,$(ARGS))

trace-show:  ## Show a stored trajectory. Usage: `make trace-show -- <trajectory_id>`.
	uv run jinzo trace show $(filter-out --,$(ARGS))

trace-replay:  ## Replay an audit timeline. Usage: `make trace-replay -- <trajectory_id>`.
	uv run jinzo trace replay $(filter-out --,$(ARGS))

# ─── Phase 1 — sandbox dev tooling ────────────────────────────────
sandbox-doctor:  ## Diagnose docker host config (R-1.A): cgroup, network, image, proxy.
	uv run python -m jinzo.sandbox._doctor_cli

sandbox-lab-up:  ## Start the lab targets + egress-proxy sidecar.
	docker compose -f docker/lab/docker-compose.yml up -d --build

sandbox-lab-down:  ## Tear down the lab.
	docker compose -f docker/lab/docker-compose.yml down -v

# ─── Cleanup ──────────────────────────────────────────────────────
clean-caches:  ## Remove pytest/ruff/mypy caches and __pycache__ trees.
	rm -rf .pytest_cache .ruff_cache .mypy_cache htmlcov .coverage coverage.xml
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	find . -type f -name '*.pyc' -delete

clean: clean-caches  ## clean-caches plus build/dist artifacts (keeps .venv).
	rm -rf dist build
	find . -type d -name '*.egg-info' -prune -exec rm -rf {} +
