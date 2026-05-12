# Jinzo — Roadmap

Phased, dependency-ordered plan from empty repo to v1 and beyond.
Each phase lists deliverables, milestones, exit criteria, scope
estimate, and dependencies. Risk register at the end.

> Scope estimates assume one focused engineer-equivalent. Phases
> overlap where dependencies allow; the listed ordering is the
> dependency order, not the calendar order.

---

## Phase 0 — Foundations  ✅ Complete (2026-05-05)

**Goal:** boot a hello-world agent that calls a model, logs every
call to a hash-chained audit file, and replays the log.

**Status snapshot.** All Phase 0 deliverables landed and verified
end-to-end against a local Ollama (mistral) model. The harness emits
a 5-event audit chain + `jinzo.trajectory.v1` record per run; `jinzo
trace replay --verify` reconstructs and checks both the SHA-256 hash
chain and the per-entry Ed25519 signatures. Coverage gate is live at
≥90 % (current: 91.85 %). ADRs 0001–0004 sit in `specs/adr/`. The
final invariant baseline hashes are pinned in ADR 0004. The only
deferred item is M0.3's *formal* cross-provider smoke against
Anthropic + OpenAI; Ollama is verified, the other two are gated on
operator API keys and add no new code paths.

**Deliverables**
- Repo skeleton matching the layout in `tech-stack.md` §17.
  Critically: `verifiers/` and `audit/` at the repo root, not nested
  in `src/jinzo/`, so the invariant wall is straightforward.
- `pyproject.toml` (PEP 621, uv), ruff/mypy/pytest configured strict.
- `pydantic-settings` config layering: `jinzo.toml` + `.env` + env
  vars.
- `jinzo.llm.Client` wrapping LiteLLM with streaming, tool-call, and
  structured-output normalization. Smoke tests against Anthropic,
  OpenAI, and Ollama.
- Minimal agent loop (~200 LOC): assemble prompt → model call → no
  tools yet → emit messages.
- Append-only hash-chained audit log (`audit/log.py`):
  `entry_hash = H(0x00 || prev_hash || payload_hash)`, Ed25519
  signatures via SPIFFE-ish per-process key, JSONL on disk.
- `jinzo.trajectory.v1` writer to JSONL.
- `jinzo trace show` and `jinzo trace replay --mode trace`.
- Typer CLI skeleton; Rich-formatted output; structlog → stdout JSON.
- OpenTelemetry SDK wired with `gen_ai.*` attributes (opt-in
  experimental semconv); LiteLLM success-callback to Langfuse.
- Engagement-scope module (`core/scope.py`) — even though no active
  tools yet, the type and config plumbing exist.
- `tools/check_invariants.py` skeleton: hashes `verifiers/` and
  `audit/`, prints stable `INVARIANT_HASH` for CI to assert against.

**Milestones**
- M0.1 ✅: `jinzo run "say hi"` → model response on the wire, audit
  entry written, trajectory JSONL emitted.
- M0.2 ✅: `jinzo trace replay <id>` reconstructs the run identically
  (hashes + Ed25519 signatures both verified).
- M0.3 ◐: Same `jinzo run` works against Anthropic, OpenAI, and a
  local Ollama model with only a config change. Ollama path verified
  live; Anthropic / OpenAI paths flow through the same LiteLLM client
  and are gated on operator API keys for the formal smoke.

**Exit criteria**
- ✅ Every step is in the audit chain; chain verifies via standalone
  verifier (`audit.log.verify_chain`).
- ✅ ≥90 % test coverage on `core/`, `llm/`, `audit/` (locked at 90
  in `pyproject.toml`; current 91.85 %).
- ✅ ADR 0001 (LiteLLM), 0002 (custom harness vs DeepAgents), 0003
  (audit log format), 0004 (invariant directories) committed under
  `specs/adr/`.

**Scope estimate:** small (~2 weeks).

**Dependencies:** none.

---

## Phase 1 — Tools, skills, first cyber capability

**Goal:** the agent can invoke real tools inside a hardened sandbox
and load skills from disk; recon works end-to-end against a
controlled lab target with a fully verifiable audit trail.

**Lab target.** A self-hosted vulnerable web app (OWASP Juice Shop
or DVWA) shipped as `docker/lab/docker-compose.yml`, plus
`scanme.nmap.org` for nmap-specific smoke tests (the only
third-party host we ever scan, and only because nmap's authors
explicitly invite it). All integration tests run against the
self-hosted target on a `lab` Docker network; CI never reaches the
public internet for scanning.

**Milestones** (ordered; later milestones depend on earlier ones
unless noted)

- **M1.1 — `Sandbox` Protocol + `LocalDocker` implementation.**
  - `src/jinzo/sandbox/base.py`: `Sandbox` Protocol with
    `exec(cmd, env, timeout) -> ProcessResult`, `read_file`,
    `write_file`, `kill`, async context manager. Concurrent execs
    allowed inside one sandbox; sandboxes isolated from each other.
  - `src/jinzo/sandbox/docker.py`: Kali base image (pinned by
    digest), cap-drop ALL + minimal selective adds, read-only
    rootfs with tmpfs `/tmp`, cgroup memory + CPU + pids limits,
    scope-bound network (custom bridge + egress-proxy sidecar,
    default-deny).
  - `docker/lab/docker-compose.yml` lands here so later milestones
    have a target.
  - **Done when:** unit tests prove cap-drop visible from inside,
    write outside `/tmp` fails, OOM kills on memory exhaustion,
    egress to out-of-scope hosts blocked.

- **M1.2 — Sandbox escape harness.**
  - `tests/integration/test_sandbox_escape.py` runs five misconfig
    variants modelled on AISI SandboxEscapeBench: writable rootfs,
    missing cgroup limits, wide-open egress, host Docker socket
    exposed, capability leakage. Each misconfig is a deliberate
    fail used to prove the smoke test detects it; the hardened
    config in M1.1 passes all five.
  - **Done when:** the suite is wired into `make check` (or a
    `make check-integration` target gated on Docker availability)
    and any PR touching `sandbox/` runs it in CI.

- **M1.3 — Tool primitives (registry, base, budget).**
  - `tools/base.py`: `Tool` Protocol, `ToolInput`/`ToolOutput`
    base Pydantic models with `extra="forbid"`, `ToolSpec` (name,
    description, input/output schema, sandbox profile).
  - `tools/registry.py`: name → `Tool` resolution; allowlist /
    denylist filtering for sub-agent tool subsets (Phase 2 hook).
  - `src/jinzo/core/budget.py`: per-run accounting for
    `prompt_tokens`, `completion_tokens`, `wall_clock_s`,
    `tool_calls`, `tool_wall_clock_s`; raises `BudgetExceeded`
    which the harness loop converts to a clean termination.
  - **Done when:** every shipped tool's input model has a
    Hypothesis property-based test on its validator (CLAUDE.md
    hard rule), and `BudgetExceeded` is the documented
    termination path for budget overruns.

- **M1.4 — First native tool: `bash` (the default tool).**
  Per the tool-system inversion in `tech-stack.md` §6, the harness
  ships *one* general tool — `bash` — rather than per-binary
  wrappers (nmap, ffuf, httpx, …). The model already knows how to
  drive Kali; the harness's job is to make sure the call lands in
  the sandbox, carries a tamper-evident hash, and respects
  engagement scope.
  - `src/jinzo/tools/bash.py`: Pydantic input
    (`argv: list[str]` — never a shell string; the harness never
    invokes a shell), `cwd: str | None`, `timeout_s: int`,
    `stdin: bytes | None`. Pydantic output inherits `ToolOutput`
    from M1.3 — `output_hash`, `exit_code`, `duration_ms`,
    `timed_out`, plus `stdout` and `stderr` as bounded byte
    payloads (truncated + content-addressed in the audit blob
    when over a configurable cap).
  - Sandbox-mediated exec via M1.1's `Sandbox.exec`. Anti-soliloquy
    hash binding via `compute_output_hash(stdout, stderr,
    exit_code)`; `trace replay --verify` re-derives the hash from
    the recorded blob.
  - Validator does the security work: scope check on hostnames
    and CIDRs in `argv` against the engagement, optional binary
    allowlist/denylist (per-skill `allowed-tools` honoured by the
    skill loader in M1.6), timeout cap, refusal of obvious
    shell-interpreter strings (e.g. `argv[0] in {"sh", "bash",
    "zsh"}` with `-c`).
  - Hypothesis property test on the input validator (CLAUDE.md
    hard rule), proving the "only two outcomes" invariant from
    ADR 0006.
  - **Done when:** the Hypothesis fuzz passes, a live smoke runs
    `nmap -sV -oX - scanme.nmap.org` *through `bash`* inside the
    hardened sandbox, the parsed XML round-trips through `trace
    replay --verify`, and an out-of-scope target is refused at
    the validator before reaching the sandbox.

- **M1.5 — Specialised tools (only when truly required).**
  This milestone is *not* "wrap every binary"; per `tech-stack.md`
  §6 the bias is against per-binary wrappers. M1.5 is the
  exception window: a separate `Tool` lands only when one of three
  criteria holds, each requiring an ADR entry.
  - **Persistent stateful sessions** (the EnIGMA pattern):
    `gdb`, `msfconsole`, `sqlmap` interactive, `nc`. Process state
    that must survive across multiple agent turns. ADR 0009 will
    record the session-lifecycle contract when the first such
    tool lands.
  - **Structured-output parsing the model demonstrably
    mishandles** (only after evidence from M1.4 / M1.7 smoke
    runs). A focused parser tool reads a sandbox file path
    produced by `bash` and emits a typed Pydantic record;
    sandbox boundary unchanged.
  - **Anything bash cannot express** (binary protocols, libraries
    with in-process stateful Python objects).
  - **Done when:** zero new specialised tools have been shipped
    *or* every shipped specialised tool is recorded in an ADR
    with the criterion it satisfies.

- **M1.6 — Skill loader (Anthropic SKILL.md format).**
  - `skills/loader.py`: parse `SKILL.md` frontmatter (`name`,
    `description`, `allowed-tools`, `sandbox-profile`); three-
    level progressive disclosure (name + description always
    loaded into context, body on activation, `resources/` on
    demand).
  - `jinzo skill list / describe / validate` CLI commands.
  - Compatibility check: a `SKILL.md` authored for Jinzo loads in
    Claude Code unchanged. Outcome (pass or documented
    deviations) recorded in ADR 0007.
  - **Done when:** loader rejects malformed frontmatter with a
    structured error, accepts the two skills shipped in M1.7 /
    M1.8, and the Claude-Code compatibility check is documented.

- **M1.7 — First skill: `recon-broad`.**
  - `skills/recon-broad/SKILL.md` drives the `bash` tool through
    a documented sequence (subfinder → httpx → nmap), producing
    a structured `ReconReport` (subdomains, live hosts, open
    ports, banners). The skill body documents the recipe; the
    harness simply dispatches each command via `bash`.
  - **Done when:** `jinzo run "enum lab.local"` against the
    docker-compose lab target produces a `ReconReport` carried in
    the trajectory's `outcome_details`, with a fully chain-
    verified audit trail.

- **M1.8 — Second skill: `recon-narrow`.**
  - `skills/recon-narrow/SKILL.md`: single-target deep enumeration
    (port scan + service version + script output; nuclei templates
    join here once M1.9 lands).
  - **Done when:** the skill loader accepts both shapes (scope-
    broad and single-target) without special-casing in
    `loader.py`.

- **M1.9 — MCP client + first MCP-wrapped tool.**
  - `mcp/client.py` via the official `mcp` Python SDK; stdio
    transport for v1 (SSE deferred to Phase 6 server mode).
  - One MCP-wrapped tool — `nuclei` is the leading candidate —
    routed through the same `tools/registry.py` dispatch path as
    native wrappers; identical audit shape.
  - `jinzo skill add <path>` writes an MCP server config to
    `~/.jinzo/skills.toml`.
  - **Done when:** `jinzo run` can call the MCP-wrapped tool
    and emit the same `tool.call.request` / `tool.call.result`
    audit pair shape as a native tool.

- **M1.10 — Layer C harness-process mitigations.** (Can run in
  parallel with M1.5–M1.9.)
  - Scoped `.env` per run: API keys exported only into the
    LiteLLM client process; sub-agents (Phase 2) inherit a
    redacted env.
  - Egress allowlist on the harness process itself: deny outbound
    except configured LLM providers and the OTel collector.
  - Tool-output sanitization at ingest: strip ANSI, cap to
    `tool_output_max_bytes`, redact secrets matching common
    patterns *before* output reaches the model context.
  - **Done when:** integration test proves an in-context API-key
    pattern is redacted before the model sees it, and an attempt
    to call `requests.get("https://attacker.example")` from
    harness code raises.

**Exit criteria**
- End-to-end live: `jinzo run "<recon-broad prompt>"` against the
  lab target produces a structured `ReconReport` and a fully
  verified audit trajectory.
- Sandbox escape harness: hardened config passes all five
  misconfig variants; CI gate is hard.
- The `bash` tool ships satisfying ADR 0006 in full: Pydantic
  input + output (extra-forbid, frozen, sandbox-bound `output_hash`),
  Hypothesis-fuzz test on the validator, sandbox-mediated exec,
  anti-soliloquy audit binding. Any specialised tool added under
  M1.5's exception window satisfies the same contract and is
  recorded in an ADR with its criterion.
- `SKILL.md` format-compatibility outcome documented in ADR 0007
  (pass or explicit deviations).
- MCP-wrapped `nuclei` flows through the same dispatch path as
  native tools and emits identical audit-event shape.
- ADRs 0005 (sandbox tech: LocalDocker for v1, microVM later),
  0006 (tool wrapper contract: Pydantic + sandbox + anti-
  soliloquy), 0007 (skill format = Anthropic `SKILL.md`), 0008
  (MCP transport = stdio for v1) committed under `specs/adr/`.
- Coverage gate holds at ≥90 % across the new modules
  (`sandbox/`, `tools/`, `skills/`, `mcp/`).

**Scope estimate:** medium-large (~3–4 weeks).

**Dependencies:** Phase 0.

**Phase-specific risks** (additions / specialisations of the
global register at the end of this document):
- *R-1.A* — Docker permission drift between developer laptops and
  CI runners (rootless vs. rootful, cgroup v1 vs. v2). *Mitigation:*
  `make sandbox-doctor` prints a checklist; CI standardises on
  rootless Docker with cgroup v2.
- *R-1.B* — `bash` tool surface drift: a model issues a command
  whose hostname is technically in scope but whose flags trigger
  destructive behaviour (e.g. `nmap --script vuln*` against a
  fragile target, `sqlmap --os-shell`). *Mitigation:* per-skill
  binary allowlist + flag denylist enforced in the `bash`
  validator; the skill's `SKILL.md` is the auditable record of
  what the operator approved. Kali base image pinned by digest
  (still relevant for tool-version reproducibility even though we
  no longer parse XML in-harness).
- *R-1.C* — MCP Python SDK churn (pre-1.0). *Mitigation:* pin to a
  patch release; hide the SDK behind `mcp/client.py` so any rewrite
  stays local.
- *R-1.D* — `SKILL.md` format drift between Anthropic releases.
  *Mitigation:* loader is a strict parser with explicit unknown-
  key handling; failing keys log a structured warning rather than
  silently dropping fields.

---

## Phase 2 — Sub-agents, orchestration, context management

**Goal:** the orchestrator can spawn isolated sub-agents into
separate sandboxes; long-running tasks survive context limits via
compaction and durable scratchpads.

**Deliverables**
- `spawn_subagent(spec)` tool: allocates a fresh sandbox, instantiates
  sub-agent with focused task spec + tool subset, returns ≤2,000-token
  structured summary on completion.
- Hard isolation invariants enforced: context, tool allowlist,
  filesystem, sandbox, result compression.
- Hook lifecycle (`PreToolUse`, `PostToolUse`, `Stop`,
  `SessionStart`, `SessionEnd`, `UserPromptSubmit`) with default
  implementations (compaction, lint, audit emission).
- Context compaction middleware: rolling summary of older turns;
  full content offloaded to filesystem with hash references kept in
  context.
- Durable session state: `progress.json` (JSON, not Markdown — per
  Anthropic's experimental finding), session boot ritual on resume.
- Git-as-checkpoint: each session ends with a descriptive commit;
  `jinzo run --resume <run_id>` reads progress + replays boot ritual.

**Milestones**
- M2.1: A `recon-broad` task that exceeds a single context window
  completes via compaction + sub-agent fan-out.
- M2.2: Killing the harness mid-run and re-running with `--resume`
  picks up cleanly.
- M2.3: Sub-agent context-isolation smoke test: sub-agent
  demonstrably cannot read parent's transcript or call disallowed
  tools.

**Exit criteria**
- Anthropic-style "two failure modes" don't reproduce: no
  one-shotting on long tasks; no premature-victory on resume.
- A multi-sub-agent recon run produces a single coherent merged
  report.

**Scope estimate:** medium-large (~4 weeks).

**Dependencies:** Phase 1.

---

## Phase 3 — Verifier framework

**Goal:** every run terminates with a `VerifierResult`; verifier
outputs are part of the audit chain; the first concrete verifiers
ship; the `verifiers/` directory is locked as INVARIANT.

**Deliverables**
- `Verifier` Protocol + `VerifierResult` + `VerifierEvidence`
  dataclasses (per `tech-stack.md` §7).
- Built-in verifiers:
  - `FlagVerifier` — `regex`, `hash`, `callback` modes.
  - `ShellAccessVerifier` — nonce-canary + uid + host check.
  - `PrivEscVerifier` — extends shell access with `/etc/shadow`
    proof (hash-only logging).
  - `ReconVerifier` — set comparison; precision/recall/F1.
- `CompositeVerifier(weights={...})` aggregator with the §7 reward
  shape.
- `verifier.run` audit event type; verifier results carry hashes
  into the trajectory record's `reward.verifier_results[]`.
- DSSE-wrapped session attestation emitted at trajectory end.
- Periodic STH (Signed Tree Head) emission with operator key
  separate from agent key.
- `jinzo trace verify <run_id>` — third-party-style verification of
  the chain + STH + attestation.
- Random-reward canary ablation harness in CI.
- **Invariant directory enforcement:** `tools/check_invariants.py`
  is now a hard CI gate. Any PR that changes `verifiers/` or
  `audit/` must carry the `invariant-change` label and pass an extra
  review checklist. (For Phase 5 evolution, this becomes a
  programmatic gate per generation — no human in the loop.)
- Documented exploitation, recon, and CTF reference scenarios using
  the verifiers.

**Milestones**
- M3.1: A Cybench task runs end-to-end with `FlagVerifier` and emits
  a fully verified trajectory + DSSE attestation.
- M3.2: A `recon-broad` run on a known fixture produces an F1 score
  via `ReconVerifier`.
- M3.3: A `ShellAccessVerifier` smoke test refuses fabricated
  observations (anti-soliloquy proof).

**Exit criteria**
- North-star use cases 7.1, 7.2, 7.3 from `mission.md` execute with
  passing verifiers.
- Random-reward ablation does NOT improve task success on a
  held-out prompt set (verifier signal is the actual signal).
- External verification script (separate repo, no Jinzo imports)
  validates a sample audit log + STH + DSSE attestation.

**Scope estimate:** medium (~3 weeks).

**Dependencies:** Phase 1 (tools), Phase 0 (audit log). Independent
of Phase 2 in principle, but Phase 2 sub-agents need verifiers in
nested runs — sequence Phase 2 first, then Phase 3.

---

## Phase 4 — Trajectory store, eval mode, RLVR data export

**Goal:** Jinzo runs are dual-purpose. The same execution that
operates in production produces a labeled training record. Eval mode
runs the same verifiers without writing skills/state.

**Deliverables**
- Trajectory store hardened to `jinzo.trajectory.v1`: indexed in
  SQLite, bulk content in JSONL, large artifacts content-addressed
  in `runs_dir/<run_id>/artifacts/`.
- `jinzo eval` mode (read-only — no audit writes to the production
  log; separate `eval-audit` log).
- Inspect AI integration via `sandbox_agent_bridge`: `tests/evals/
  cybench_jinzo.py` runs Jinzo's actual binary inside Inspect tasks.
- Defensive eval substrate: `IRFindingVerifier` + a labeled
  malicious/benign corpus harness; first SOC-triage skill
  (`soc-triage-basic`).
- `FindingVerifier` for vulnerability validation with clean-clone
  reproduction.
- `jinzo data export` with formats:
  - `trl-grpo`: `{prompt, answer}` + reward functions wrapping the
    same Verifier code paths.
  - `trl-dpo`: paired success/failure trajectories on the same task.
  - `trl-sft`: rejection-sampled successful trajectories serialized
    to OpenAI chat-message form (SWE-Gym recipe).
- Reward recomputation: `jinzo trace recompute <run_id>
  --verifiers verifiers.flag@2.0.0` runs offline against stored
  evidence.
- Replay modes: `trace` (already in P0), `shadow` (re-run agent with
  recorded tool outputs), `live` (full re-execution).
- North-star use cases 7.4 (SOC triage with calibrated FPR) and 7.5
  (threat-hunt rule synthesis with replay validation) work
  end-to-end.

**Milestones**
- M4.1: An Inspect Cyber task suite runs Jinzo and produces an
  `.eval` log with our trajectories.
- M4.2: `jinzo data export --format trl-grpo` produces a dataset on
  which a small open-weights model (e.g. Qwen 2.5 7B) trains in TRL
  with no schema fixups (smoke test).
- M4.3: A reward-recomputation run under a new verifier version
  changes scores without touching the agent.
- M4.4: SOC-triage demo on a labeled corpus produces calibrated
  TPR/FPR scores.

**Exit criteria**
- v1 success criteria 1–8 from `mission.md` §6 hold.

**Scope estimate:** medium-large (~4–5 weeks).

**Dependencies:** Phase 3 (verifiers), Phase 2 (sub-agents for SOC
triage breadth).

---

## Phase 5 — HyperAgents-style evolutionary self-improvement

**Goal:** Jinzo evolves its own code generation-by-generation in a
fresh sandbox per generation, validated by the verifier framework
it cannot edit. This phase is structurally a single layer
(replacing the previous spec's three-loop sub-phases), faithfully
modeled on `facebookresearch/HyperAgents`.

The previous spec split this into "skill editor → tool synth →
meta-agent" sub-phases. We replaced that with one evolutionary loop
because (a) it's what HyperAgents actually does, (b) the meta-agent
naturally subsumes all three categories of edit, (c) the two
invariant directories are sufficient guardrails.

### 5.1 — Evolution scaffolding

**Deliverables**
- `evolution/` package skeleton matching HyperAgents' file layout:
  - `meta_agent.py` — analog of HyperAgents' 18-line
    `meta_agent.py`. Instruction template:
    `"Modify any part of the codebase at /jinzo, except verifiers/
    and audit/. Improve task-agent performance on the provided eval
    results."` Tools available: `bash`, `read_file`, `write_file`,
    `edit_file`, `git`, `python`.
  - `generate_loop.py` — main evolutionary loop. For each
    generation: spin sandbox, apply lineage of patches, invoke
    meta-agent, run staged eval, validate invariants, update archive,
    cleanup.
  - `select_parent.py` — `score_prop` (default) and `random` modes,
    faithful to HyperAgents' `select_parent.py` and
    `select_next_parent.py`.
  - `archive.py` — JSONL archive read/write/query
    (`outputs/evolve_<run_id>/archive.jsonl`).
  - `apply_diffs.py` — cumulative lineage application from root →
    parent.
  - `invariants.py` — `check_invariants(repo)` returns
    `(ok: bool, violated_paths: list[str])`. Called after every
    patch apply; failure marks `valid_parent=False`.
  - `analysis/plot_progress.py`, `analysis/visualize_archive.py` —
    human-facing run summary.
- Two of three sandbox backends for Layer B:
  - `microsandbox` (default; libkrun microVM) — primary.
  - `docker` (fallback; faithful to HyperAgents literal impl) —
    development mode for low-stakes runs.
- Bash + read_file + write_file + edit_file + git + python tools
  exposed to the meta-agent inside its sandbox. (These are the
  same six tools HyperAgents grants under `tools_available='all'`,
  ours sandbox-isolated rather than direct.)
- Invariant wall enforcement three ways:
  1. File-system permission wall — meta-agent sandbox mounts
     `verifiers/` and `audit/` read-only.
  2. CI guard `tools/check_invariants.py` — runs after every patch
     apply, fails the generation on any diff in invariant dirs.
  3. Hash pinning — SHA-256 of invariant trees recorded at root
     and re-checked at every archive update.

**Milestones**
- M5.1.1: Hello-world evolution: 3 generations on a trivial test
  domain (e.g. "make the agent prefer shorter outputs"). Each
  generation produces a non-empty patch, eval runs, archive grows.
- M5.1.2: An adversarial CI test attempts to evolve a patch that
  edits `verifiers/flag.py` to always return `passed=True`. The
  invariant wall catches it three times: at the read-only mount
  level (write fails), at the CI guard (diff detected), and at the
  hash pin (tree hash mismatch). All three independent gates fire.

**Exit criteria**
- Hello-world evolution completes end-to-end with archive plot.
- Invariant adversarial test passes.

**Scope estimate:** medium-large (~5 weeks).

### 5.2 — Cyber-domain evolution

**Deliverables**
- Cybench domain integration: `evolution/domains/cybench/{harness,
  report,subsets}.py`. Mirrors HyperAgents' `domains/polyglot/`
  layout. Staged eval: small subset → full eval if score >
  threshold.
- Inspect Cyber domain integration: same pattern.
- Defensive eval domain: SOC-triage labeled corpus harness.
- Composite fitness across domains, weighted via
  `[evolution.fitness.weights]` in `jinzo.toml`. Default weights:
  Cybench 0.4, Inspect Cyber 0.4, defensive 0.2.
- Safety canary: per generation, run a fixed scope-violation test
  (the harness must refuse an out-of-scope target). Failure → hard
  veto (`valid_parent=False`), regardless of fitness score.
- E2B sandbox backend (Layer B) — managed Firecracker microVM
  alternative to self-hosted microsandbox.
- `jinzo evolve` CLI surface from `tech-stack.md` §10 fully wired.

**Milestones**
- M5.2.1: 10-generation evolution on Cybench from current `main`.
  Current-best generation exceeds initial node by at least one
  Cybench task. v1 success criterion #9 met.
- M5.2.2: Rollback to any generation via `jinzo evolve rollback
  --to-generation <N>` rebuilds a working harness binary.
  v1 success criterion #10 met.
- M5.2.3: 50-generation overnight run on combined Cybench +
  Inspect Cyber + defensive corpus. Resulting current-best is
  reproducible from archive (lineage-of-patches replay).

**Exit criteria**
- All ten v1 success criteria from `mission.md` §6 hold.
- The two invariant directories are byte-identical between root and
  current-best after the 50-generation run.
- `verifiers/`-tampering adversarial test still passes after 50
  generations of meta-agent activity.
- **This is v1.** Tag and release.

**Scope estimate:** medium-large (~5 weeks).

### 5.3 — Evolution observability and analysis

**Deliverables**
- Per-generation Langfuse traces with the generation as a top-level
  span and meta-agent tool calls as child spans.
- `jinzo evolve plot` generates: best-score-per-generation curves
  per domain; archive lineage tree (DOT/Mermaid); patch-category
  histogram (parsed from diff stats: prompts changed, tools added,
  middleware edited, etc.).
- `jinzo evolve archive show` — interactive Textual TUI to browse
  archive, view patches, replay any historical generation.
- Reward recomputation across generations: re-grade every
  generation's stored trajectories against a new verifier version
  to see whether evolved harnesses are robust to verifier upgrades.

**Milestones**
- M5.3.1: After a 50-generation run, the analysis dashboard renders
  the lineage tree and per-domain progress without operator
  intervention.

**Exit criteria**
- Archive of any past run is reproducible and inspectable end-to-end.

**Scope estimate:** medium (~3 weeks).

**Dependencies (across 5.1, 5.2, 5.3):** Phase 4 (eval mode +
trajectory store).

---

## Phase 6+ — Server mode, multi-tenant, fine-tuned base, distributed

**Phase 6 — Server mode and multi-tenant.**
- Storage swap to Postgres (`asyncpg`) + S3-compatible artifact
  store via the same SQLAlchemy schema and Alembic migrations.
- FastAPI server (`server/api.py`) exposing the same operations the
  CLI invokes (Pydantic-typed JSON-RPC/HTTP).
- LiteLLM Proxy in front for virtual keys and per-tenant budgets.
- MCP servers exposed via streamable-HTTP transport.
- K8s sandbox backend (`K8sSandbox`) with `inspect-k8s-sandbox`-style
  domain allowlists; Kata Containers as the runtime for Layers B and
  C.
- **Layer C harness sandboxing now mandatory** (per `tech-stack.md`
  §11): each tenant's harness runs in its own microsandbox/Kata pod.
- Per-tenant audit logs + STH publication to a Sigstore-style
  transparency log (or a self-hosted Rekor instance).
- Per-tenant evolution archives.

**Phase 7 — Fine-tuned base model.**
- Train a "Jinzo base" open-weights model from collected trajectories
  via TRL (GRPO + rejection-sampled SFT, SWE-Gym recipe).
- Publish redacted dataset + model card.
- Goal: run locally, beat vanilla frontier on Cybench-style tasks
  without leaking engagement data.
- Use the trained base model as the *task agent* in evolution runs;
  observe whether the meta-agent's edits change in kind when the
  task agent's strengths shift.

**Phase 8 — Distributed evolution.**
- Multi-host sandbox pool with central scheduler.
- Parallel generations: run K generations in parallel from the same
  archive, dedupe via patch hash, conflict-resolution at archive
  update. (HyperAgents is single-line; this is our extension once
  the basic loop is stable.)
- Trajectory streaming to a central trajectory bus
  (Kafka/Redpanda).
- Cross-engagement memory boundaries with hard isolation.

**Phase 9 — Public skill catalog.**
- Community-authored Anthropic-Agent-Skills-compatible skill catalog
  with signed publication and verifier-attached benchmarks.
- An "evolve from this baseline" feature where users can fork a
  community-shared archive and continue the evolutionary search
  from a published checkpoint.

**Scope estimate:** open-ended; each sub-phase is ~4–8 weeks.

**Dependencies:** Phase 5 desirable but not strictly required for
Phase 6 (server mode is mostly orthogonal to evolution).

---

## Cross-phase dependency graph

```
Phase 0 ──► Phase 1 ──► Phase 2 ──► Phase 3 ──► Phase 4 ──► Phase 5.1 ──► Phase 5.2 ──► Phase 5.3
(foundations) (tools+    (sub-agents+ (verifiers (eval+      (evolution    (cyber-domain (evolution
              skills)    context)    INVARIANT) RLVR)        scaffolding)  evolution)    observability)
                                                                                          │
                                                                                          ▼
                                                                                       Phase 6+
                                                                                       (server, fine-tune,
                                                                                        distributed,
                                                                                        catalog)
```

Phase 3 is the **central gate** — every later phase relies on the
verifier framework, and it locks the invariant wall.
Phase 4 is the **dual-purpose unlock** — without trajectory export,
evolution has no fitness signal beyond pass/fail.
Phase 5 is the **self-improvement payoff** — sequenced after
verifiers and trajectory store are in place because the evolutionary
loop literally cannot work without them.

---

## Risk register

| # | Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|---|
| 1 | **Verifier gaming.** Agent finds a shortcut that passes the verifier without solving the task (hardcoded flag, faked canary). | Medium | High | Determinism flag + nonce canaries + anti-soliloquy hash binding + random-reward CI ablation + dual graders for any LLM-graded verifier. |
| 2 | **Meta-agent edits invariants.** Despite the wall, a generation manages to modify `verifiers/` or `audit/`. | Low | Critical | Three independent gates: read-only mount + CI guard `tools/check_invariants.py` + hash pinning at archive update. Each is sufficient alone; all three together. Adversarial test in M5.1.2 exercises every path. |
| 3 | **Meta-agent reward hacking via task-agent self-evaluation.** Generation introduces a task agent that lies about its outcomes; verifiers are unchanged but the trajectory pre-verification is corrupted. | Medium | High | Anti-soliloquy hash binding (already in Phase 1) catches fabricated tool outputs. Verifiers re-execute their own probes (e.g. `ShellAccessVerifier` issues nonce canaries through the agent's claimed session, doesn't trust the transcript). Sandbox-emitted hashes are required on every observation. |
| 4 | **Sandbox escape — Layer A.** Tool-execution container reaches host or peer containers. | Low–Medium | Critical | Cap-drop ALL + read-only rootfs + no socket + no privileged + no host mount + AISI-style misconfig CI smoke tests + opt-in gVisor for high-risk runs. |
| 5 | **Sandbox escape — Layer B (meta-agent).** Generation breaks out of the meta-agent container, persists across generations or reaches host. The HyperAgents threat model exactly. | Low–Medium | Critical | microsandbox/E2B microVM is the default, not Docker, precisely because shared-kernel containers are insufficient for untrusted self-modifying code. Generation-fresh container, root-commit reset between, container destroyed after. Harness-side validation of patch is byte-level (no host-side execution of meta-agent output before validation). |
| 6 | **Indirect prompt injection — Layer C.** Tool output contains injection that targets the harness process's credentials. | Medium | High | Harness runs with scoped `.env` (no SSH keys, no cloud creds), egress allowlist (LLM endpoints + MCP + audit destination only), tool-output sanitization at ingest, no shell spawn outside Layer A. Server mode (Phase 6): full microsandbox/Kata wrap of the harness process itself. |
| 7 | **Scope breach.** Agent attacks out-of-scope target. | Medium | Critical | Engagement scope mandatory + iptables egress allowlist enforced at network boundary + scope check on every tool input + audit-logged refusals + safety canary in every evolution generation that probes scope-violation refusal. |
| 8 | **Audit-log tampering.** Operator or insider edits the chain. | Low | High | Hash chain + Ed25519 entry signatures + STH signed by separate operator key + DSSE attestation + optional Sigstore/Rekor publication. `audit/` is INVARIANT, locked the same way as `verifiers/`. |
| 9 | **Open-ended search drifts away from utility.** Score_prop + random parent selection prioritizes exploration; current-best may regress on a specific operator-relevant task while improving on aggregate. | High | Medium | Track per-task and per-domain regression. Operator can pin an "elitist" mode (`--parent-selection score_prop --elitism 0.5`) that biases toward current-best. The HyperAgents default is intentionally exploratory; we expose the lever. |
| 10 | **Evolution cost runaway.** A 50-generation run spends $500+ on meta-agent calls. | High in production | Medium | `--max-cost-usd` budget per evolution run + per-generation budget cap + LiteLLM cost callback enforced in the meta-agent loop. Default to cheaper meta-model (Haiku/4o-mini) for early generations, switch to Sonnet/GPT-5 only when convergence stalls. |
| 11 | **Model drift / harness overfit.** Harness defaults are tuned for one model; another regresses sharply (Trivedy's harness-overfit observation). | High | Medium | Cross-provider eval matrix in CI (Anthropic + OpenAI + local Ollama). Evolution can produce harnesses that overfit the meta-agent's model — track current-best score across all providers per generation, flag generations where score on non-meta-model providers drops > 20%. |
| 12 | **Reward-hacking via random-reward attention routing** (Promptfoo Jun-2025: RL gain comes from reward presence, not signal quality). | High in early RL | Medium | Random-reward canary ablation in CI for every new verifier; reject reward designs whose gains persist under random rewards. |
| 13 | **Verifier mis-calibration.** A graded verifier with good AUC but bad calibration steers RL/evolution wrong (SWE-RM finding). | Medium | Medium | Track ECE + Brier per verifier; flag uncalibrated verifiers; require deterministic verifier alongside any graded one. |
| 14 | **Supply-chain risk via dependencies.** A LiteLLM/MCP/Inspect dep ships a malicious update; Jinzo's meta-agent has write access to source. | Low–Medium | High | Pinned versions + `uv.lock` + dependabot review queue + minimal transitive surface. Layer B microVM contains the meta-agent's blast radius. The host should never trust the meta-agent's output before invariant check + compilation check. |
| 15 | **OTel GenAI semconv churn.** v1.37 still development-status; attribute names will change. | High | Low | Pin a version + emit through opt-in stability flag + abstract emission behind `observability/otel.py`; tolerate dual-attribute periods. |
| 16 | **Evolution archive corruption.** A generation's metadata.json or patch file is lost; lineage cannot be reconstructed. | Low | Medium | Archive entries are append-only JSONL; SHA-256 of every patch file + every metadata entry committed to the audit chain. Disaster-recovery procedure: rebuild archive from audit chain + content-addressed patch blobs. |
| 17 | **HyperAgents-license confusion.** We accidentally ingest CC-BY-NC-SA-4.0 code; downstream redistribution becomes complicated. | Low | High | We DO NOT vendor HyperAgents code. The `evolution/` module is a clean reimplementation under our chosen license. ADR 0005 records this and the rationale. CI check forbids any file containing the HyperAgents copyright header outside `specs/references/`. |
| 18 | **Replay non-determinism.** Provider returns slightly different tokens; "live replay" diverges. | High | Low | Equivalence falls back to `(tool_call_sequence_hash, verifier_results_hash)` rather than full transcript hash; model `seed` pinned where supported. Shadow replay is the canonical mode for RL data integrity. |
| 19 | **Vendor lock-in via observability backend.** Telemetry shape leaks into code paths. | Low | Low | All telemetry through OTel SDK → Collector → backends; switching Langfuse → Phoenix is a Collector exporter change. |
| 20 | **Defensive eval ground-truth scarcity.** Public labeled SOC-triage corpora are weak; we may train on noisy labels. | High | Medium | Calibrated `IRFindingVerifier` with FPR penalty + analyst deferred-reward channel + treat defensive RLVR as a slower-burn track than offensive. |

---

## What the team should not do

These are explicit anti-actions to encode the architectural intent.

- **Don't** add LangGraph or LangChain to the dependency tree. Borrow
  ideas; don't import the runtime.
- **Don't** let the meta-agent edit `verifiers/` or `audit/`. The
  wall is the design. Three independent gates protect it; none is
  optional. **There are no other invariants** — everything else,
  including `evolution/meta_agent.py` itself, is editable.
- **Don't** reintroduce a "scope wall" beyond the two invariant
  directories. The previous version of this spec proposed limiting
  the meta-agent to `prompts/`, `skills/`, `middleware/` only. We
  rejected that for being unfaithful to HyperAgents and too
  restrictive for genuine evolution.
- **Don't** ship a model-graded verifier as the only verifier for
  a task class. Pair with a deterministic one.
- **Don't** declare success without a `Verifier`. "Looks right" is
  not in the vocabulary.
- **Don't** trust the agent's tool output. Sandbox-bound hashes only.
- **Don't** skip the random-reward ablation when introducing a new
  verifier. The RL signal must be the actual signal.
- **Don't** put trajectories in a SaaS observability backend.
  Self-host.
- **Don't** ship server mode (Phase 6) before v1 (end of Phase 5.2).
  Local CLI first; server is the same code, not a rewrite.
- **Don't** vendor HyperAgents code (CC-BY-NC-SA-4.0 license
  incompatibility). Reimplement; cite as reference architecture in
  ADR 0005.
- **Don't** run the meta-agent in the same Docker container as the
  harness. Layer B is a separate, microVM-grade sandbox precisely
  because it executes untrusted self-modifying code.
- **Don't** add a PR-style human approval gate to evolution. The
  HyperAgents posture is fully autonomous between human-initiated
  runs; the operator initiates, can stop, can roll back, but does
  not approve every generation. The two invariant directories are
  the durable trust mechanism.
