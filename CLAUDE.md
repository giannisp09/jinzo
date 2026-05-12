# Jinzo — project context for Claude Code

You are working on Jinzo, a verifiable model-agnostic cybersecurity
agent harness. Before doing anything, read in this order:

1. specs/mission.md — vision, principles, v1 success criteria
2. specs/tech-stack.md — every architectural decision with rationale
3. specs/roadmap.md — phased plan; we're currently in Phase <N>
4. specs/adr/ — architectural decision records (one per non-obvious choice)

## Hard rules (non-negotiable)

- Never edit `verifiers/` or `audit/` without an explicit
  "invariant-change" instruction from the user. These are protected
  by file-system permissions and a CI guard in production.
- Never add LangChain or LangGraph as dependencies.
- Every new tool wrapper requires a Pydantic input/output model and
  a Hypothesis-fuzz test of the input validator.
- Every new verifier requires a random-reward ablation entry in CI.
- Use `uv` for dependency management, not pip directly.

## Current phase

Phase 1 — sandbox + tools + skills. Phase 0 is complete; working
through the deliverables in specs/roadmap.md §"Phase 1".

## Style

- Python 3.12+, ruff + mypy strict, pytest + pytest-asyncio.
- Async-first (asyncio + anyio).
- Type hints everywhere.