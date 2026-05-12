# Jinzo

Agentic cybersecurity harness with HyperAgents-style self-improvement.

> **Status:** Phase 0 — foundations. The agent loop, audit chain,
> trajectory writer, LLM client, and CLI are working end-to-end. Tools,
> sandboxes, verifiers, sub-agents, and the evolutionary meta-loop
> arrive in Phases 1–5. See [`specs/roadmap.md`](specs/roadmap.md) for
> the full plan.

---

## What this is

Jinzo is a Python-3.12+, async-native agent harness for offensive and
defensive cybersecurity work, designed from the start as a dual-purpose
production-and-training system: every run produces an auditable
trajectory that is also a labeled RLVR training record.

Each run produces three durable artefacts under
`~/.jinzo/runs/<trajectory_id>/`:

- a **hash-chained, Ed25519-signed audit log** (RFC 6962 leaf hash) of
  every meaningful event (`session.start`, `user.prompt.submit`,
  `model.request`, `model.response`, `session.end`);
- a **content-addressed blob store** so payloads are referenced by
  hash, not embedded in the chain;
- a **`jinzo.trajectory.v1`** record with OpenTelemetry GenAI semconv
  attributes, ready for RLVR export in Phase 4.

---

## Quick start

You need **Python 3.12+** and [**uv**](https://docs.astral.sh/uv/).

```bash
git clone <this-repo> jinzo && cd jinzo
make sync                 # resolves pyproject.toml + uv.lock into .venv/
cp .env.example .env      # fill in API keys you want to use
```

### Run something — local Ollama (no API keys)

If you have [Ollama](https://ollama.com/) running on `localhost:11434`
with at least one model pulled (e.g. `ollama pull mistral:latest`):

```bash
uv run jinzo run "Say hi in two words." \
    --model ollama_chat/mistral:latest \
    --max-tokens 32 \
    --temperature 0
```

You'll see Rich-formatted model output + a summary block on stdout, and
JSON-structured logs on stderr (Unix-style split).

### Run against Anthropic / OpenAI

Add `ANTHROPIC_API_KEY` (or `OPENAI_API_KEY`) to `.env`, then:

```bash
uv run jinzo run "Say hi in two words." -m anthropic/claude-sonnet-4-5
uv run jinzo run "Say hi in two words." -m openai/gpt-5
```

### Inspect the run

Every run prints a `trajectory_id`. Use it to see what happened:

```bash
uv run jinzo trace show <trajectory_id>      # human-readable trajectory
uv run jinzo trace replay <trajectory_id>    # audit timeline + chain verification
```

`trace replay` re-walks the chain, recomputes every entry hash, and
verifies the Ed25519 signature on each entry against `signer.pub`. A
single tampered byte fails the run.

---

## Commands

| Command | What it does |
|---|---|
| `jinzo run <prompt>` | Single-turn model call with full audit + trajectory. |
| `jinzo trace show <trajectory_id>` | Pretty-print a stored trajectory. |
| `jinzo trace replay <trajectory_id>` | Walk + verify the audit chain. `--mode trace` only in Phase 0; `shadow` / `live` arrive in Phase 4. |
| `jinzo --help` / `jinzo <cmd> --help` | Always works. |

Useful flags on `jinzo run`:

- `--model / -m`        — override the configured default model.
- `--system`            — optional system prompt.
- `--max-tokens`        — output token cap.
- `--temperature`       — sampling temperature.
- `--api-base`          — override the LLM endpoint (e.g. point at a remote Ollama).
- `--runs-root`         — override `~/.jinzo/runs`.

---

## Configuration

Three layers, highest precedence first:

1. **CLI args** — `--model`, `--max-tokens`, …
2. **Process env** — `JINZO_AGENT__DEFAULT_MODEL=...` etc. (`__` is the
   nesting delimiter for `[agent]`-style sections).
3. **`.env` file** — provider keys (`ANTHROPIC_API_KEY`,
   `LANGFUSE_PUBLIC_KEY`, …) **and** any `JINZO_*` overrides. Loaded
   by `bootstrap_environment()` at CLI startup.
4. **`~/.config/jinzo/jinzo.toml`** — per-user overrides
   (`$XDG_CONFIG_HOME` honoured).
5. **`./jinzo.toml`** — project-local config (committed).
6. **Built-in defaults**.

See [`jinzo.toml`](jinzo.toml) and [`.env.example`](.env.example) for
the full schema and key list. The TOML schema mirrors
[`specs/tech-stack.md` §15](specs/tech-stack.md).

### Observability

Three layers wired by `bootstrap_observability()`:

- **structlog** → JSON to stderr (the agent binds `trajectory_id`,
  `model`, `task_id` into every record via contextvars).
- **OpenTelemetry** → real `TracerProvider`; a span around every model
  call carrying `gen_ai.*` semantic-convention attributes. Set
  `OTEL_EXPORTER_OTLP_ENDPOINT` to ship spans to a collector;
  `OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_latest_experimental` opts in
  to the experimental attribute names.
- **Langfuse** (self-hosted) → LiteLLM `success_callback` is wired
  only when both `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are
  present.

Self-hosting Langfuse is mandatory: trajectories may contain
attacker-style payloads, exploit code, and target IPs that we cannot
send to a SaaS.

---

## Two invariant directories

`verifiers/` and `audit/` live at the **repo root**, not under
`src/jinzo/`. They are read-only to the meta-agent during evolutionary
self-improvement (Phase 5) and are guarded by three independent gates
(filesystem mount, CI guard, hash pinning). See
[`specs/tech-stack.md` §10](specs/tech-stack.md) for the rationale —
verifier code is the fitness function and the audit writer is the
accountability primitive; making either editable would corrupt
self-improvement.

Compute the current invariant hashes locally:

```bash
make invariants
```

These hashes will be pinned into the evolution archive in Phase 5; any
diff fails the generation.

---

## Project layout

```
jinzo/
├── pyproject.toml         PEP 621; uv-managed; ruff/mypy/pytest strict
├── jinzo.toml             runtime config (tech-stack.md §15)
├── .env.example           secrets template
├── Makefile               developer entry points (run `make`)
├── src/jinzo/             agent loop, llm client, sandbox, tools, mcp,
│                          skills, evolution, storage, observability,
│                          config, cli, server
├── verifiers/             ← INVARIANT (read-only to meta-agent)
├── audit/                 ← INVARIANT (read-only to meta-agent)
├── skills/                project-shipped Anthropic-format SKILL.md folders
├── prompts/
├── docker/                custom Kali image, egress-proxy
├── tools/check_invariants.py   CI gate
├── specs/{mission,tech-stack,roadmap}.md
├── specs/adr/             architectural decision records
└── tests/{unit,integration,evolution,evals}/
```

Architecture lives in [`specs/`](specs/):

- [`specs/mission.md`](specs/mission.md) — goals and v1 success criteria
- [`specs/tech-stack.md`](specs/tech-stack.md) — prescriptive stack decisions
- [`specs/roadmap.md`](specs/roadmap.md) — phased deliverables, exit
  criteria, and the risk register
- [`specs/adr/`](specs/adr/) — architectural decision records

---

## Development

The Makefile is the canonical entry point — run `make` to see all targets.

```bash
make sync          # uv sync into .venv/
make lint          # ruff check (strict)
make format        # ruff format
make typecheck     # mypy strict
make test          # pytest with coverage (per pyproject addopts)
make test-fast     # unit tests only, no coverage
make check         # lint + typecheck + test
make invariants    # print INVARIANT_HASH for verifiers/ and audit/
make clean         # caches + build artefacts (keeps .venv)
```

The full test suite runs in seconds against mocked LiteLLM. The
sandbox integration suite (`tests/integration/`) is gated on
`JINZO_INTEGRATION=1` and a reachable docker daemon — run it with
`make test-integration`. `make sandbox-doctor` prints a structured
diagnosis of the docker host config (cgroup version, network,
image, egress-proxy) before you run integration tests, so a
misconfigured laptop is flagged up front.

---

## Phase 0 status

| Milestone | Status |
|---|---|
| **M0.1** — `jinzo run` produces model response + audit + trajectory | ✓ |
| **M0.2** — `jinzo trace replay` reconstructs the run identically and verifies the chain | ✓ |
| **M0.3** — same `jinzo run` works against Anthropic, OpenAI, and a local Ollama with only a config-string change | partial — Ollama smoke-tested live; Anthropic / OpenAI need API keys to verify |

Phase 0 exit criteria:

- ≥ 90% test coverage on `core/`, `llm/`, `audit/` — currently 92% with 83 tests.
- ADRs 0001–0004 — *pending*: LiteLLM choice, custom-harness vs DeepAgents,
  audit log format, invariant directories.

---

## License

TBD. The HyperAgents project (which Jinzo's evolutionary loop is
modelled on) ships under CC-BY-NC-SA-4.0; we do **not** vendor that
code, only treat it as reference architecture. ADR 0005 will record
our final license choice.
