# ADR 0002 — Custom ~200-LOC harness, not DeepAgents

- **Status:** Accepted
- **Date:** 2026-05-05
- **Phase:** 0

## Context

DeepAgents (langchain-ai) is a popular harness with a well-thought-out
shape: a `write_todos` plan tool, filesystem middleware, ephemeral
sub-agents spawned via a `Task` tool, hook lifecycle, summarisation
middleware. Adopting it would skip a chunk of work.

But DeepAgents is built on LangChain + LangGraph + Pydantic v1. That
dependency tree is heavy, opinionated, and conflicts with three of our
non-negotiables:

1. **Verifiability.** The harness must be small enough that the audit
   chain wrapping every step is obvious from reading the loop. A
   200-LOC loop satisfies this; a multi-package graph runtime does
   not.
2. **Model-agnosticism.** We need the same harness to drive Anthropic,
   OpenAI, and local Ollama/vLLM with identical semantics. LangChain
   abstracts these but adds its own opinions about message shape and
   tool dispatch that fight LiteLLM's normalisation.
3. **Self-modification.** The Phase 5 evolutionary meta-agent edits
   the harness itself. The smaller and more self-contained the loop,
   the smaller the patches the meta-agent has to produce, and the
   easier it is to validate them.

## Decision

Build our own ~200-LOC agent loop. Read DeepAgents (and Anthropic's
"Effective harnesses for long-running agents" post) as reference
implementations, not dependencies.

We **borrow the shapes**:

- `write_todos` plan tool, filesystem middleware, ephemeral
  sub-agents, hooks, summarisation — all reimplemented under our
  chosen license.
- Hook lifecycle named after Claude Agent SDK conventions
  (`PreToolUse`, `PostToolUse`, `Stop`, `SessionStart`, `SessionEnd`,
  `UserPromptSubmit`) so skills and tooling remain durable across
  vendor harnesses.
- Initializer / coding-agent split as **prompt-templated personas**,
  not separate codebases.
- Session boot ritual (`pwd`, read progress, `git log`, run
  `init.sh`).
- JSON, not Markdown, for state files (Anthropic's experimental
  finding: models corrupt JSON less often).
- Git as checkpoint primitive; `git revert` is the recovery path.
- End-to-end verification before declaring success — for us, the
  Verifier framework (Phase 3).

## Consequences

- **Smaller dependency tree.** No LangChain transitive surface; uv's
  lock file is small enough to audit.
- **Full control of the audit/trajectory contract.** The Phase 0 loop
  in `src/jinzo/core/agent.py` is ~200 lines and emits an audit chain
  + `jinzo.trajectory.v1` record per turn — both wired in by hand,
  both visible in one file.
- **More code to maintain.** Hooks, summarisation, FS middleware, and
  sub-agent spawning are all on us. Mitigation: stay disciplined
  about scope (no premature abstractions) and lean on Anthropic's
  published patterns.
- **Cleaner self-improvement target (Phase 5).** The meta-agent edits
  a harness it can read in minutes, not a graph runtime.

## Alternatives considered

- **DeepAgents directly** — pulls LangChain runtime; vendor lock-in.
- **AutoGen / CrewAI** — multi-agent-first, opinionated about role
  structure, doesn't match our isolated-sandbox sub-agent model
  (§5).
- **Inspect AI's agent scaffold** — excellent for evals, but
  Inspect's design is "we run your agent inside our task harness."
  We integrate with Inspect (§16) but our harness is the production
  surface.

## References

- `specs/tech-stack.md` §3 — harness core
- Anthropic — *Effective harnesses for long-running agents* (referenced in spec)
- `src/jinzo/core/agent.py` — the Phase 0 loop
- ADR 0001 — LiteLLM (the model abstraction the loop calls)
