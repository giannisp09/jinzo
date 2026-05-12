# ADR 0001 — LiteLLM as the model abstraction

- **Status:** Accepted
- **Date:** 2026-05-05
- **Phase:** 0

## Context

Jinzo must talk to many model providers (Anthropic, OpenAI, Google,
local Ollama / vLLM, …) with one uniform interface. We need:

- a single OpenAI-shape API for `complete`, `stream`, and tool calls;
- tool-call argument normalisation across providers;
- structured-output / response-format support;
- streaming;
- best-effort cost tracking;
- a path to virtual keys, per-tenant budgets, and central logging in
  server mode (Phase 6).

We also have an explicit anti-goal: **don't import the LangChain /
LangGraph runtime.** Borrowing ideas is fine; vendoring the framework
is not (see ADR 0002).

## Decision

Use **LiteLLM (Python SDK)** as the cross-provider client, wrapped
behind a thin `jinzo.llm.Client` interface that exposes only
`complete`, `stream`, and `tool_call_round`. Outputs are typed
Pydantic records (`CompletionResult`, `CompletionChunk`, `ToolCall`,
`Usage`) so downstream code never touches LiteLLM's `ModelResponse`
shape.

Version pin: `litellm>=1.50,<2.0`. LiteLLM ships frequently and shifts
provider-specific routing details (Anthropic beta headers,
OpenAI Responses-API routing) between minor versions; the upper bound
is deliberate. Exact pinning lives in `uv.lock`.

For server mode (Phase 6), deploy `litellm[proxy]` separately for
virtual keys, per-tenant budgets, and central logging. The Python SDK
remains the in-process integration.

## Consequences

- **One dependency for 100+ providers.** The Ollama smoke check in
  Phase 0 is literally a model-string change
  (`ollama_chat/mistral:latest`); Anthropic / OpenAI need only API
  keys.
- **Tool-call normalisation is free** — LiteLLM unifies the
  OpenAI / Anthropic / Ollama tool-call shape; we still parse the
  JSON-string `arguments` field into a dict (with an `_unparsed`
  fallback) for our own type guarantees.
- **Cost tracking is best-effort.** `litellm.completion_cost` raises
  on models without pricing data (Ollama, vLLM, custom); the wrapper
  treats this as a `cost_usd=None` rather than an error. Risk #11
  (LiteLLM moves fast) is mitigated by the minor pin.
- **The wrapper is a future swap point.** If LiteLLM diverges
  irreparably or a direct-SDK approach becomes preferable for a
  specific provider, only `jinzo.llm.client` changes.

## Alternatives considered

- **Direct provider SDKs (`anthropic`, `openai`, `google-genai`, …)**
  — would require N integrations + N retry / fallback / streaming
  implementations. Too much surface area for Phase 0.
- **LangChain / LangGraph** — heavyweight runtime; pulls a tree we
  don't want, and conflicts with the custom-harness decision in
  ADR 0002.
- **`aisuite`** (Andrew Ng) — narrower coverage, smaller ecosystem,
  no proxy-mode equivalent.
- **Microsoft Semantic Kernel** — opinionated about plugins / planners
  in ways that conflict with our skill / sub-agent design (§4, §5).

## References

- `specs/tech-stack.md` §2 — model abstraction
- `risk #11` in `specs/roadmap.md` — LiteLLM churn mitigation
- `src/jinzo/llm/client.py` — the wrapper
