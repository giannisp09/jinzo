# Jinzo — Technical Stack

This document is prescriptive. Each layer names one default, the
rationale, alternatives considered, and the protocol used to swap
implementations.

## 1. Language and runtime

**Python 3.12+.** The cybersecurity tool ecosystem (libnmap, scapy,
impacket, pwntools, sqlmap), the LLM ecosystem (LiteLLM, MCP SDK,
Inspect AI, TRL), and the observability ecosystem (OpenTelemetry,
Langfuse, Phoenix) all have first-class Python. Async-native via
`asyncio`. Type-hinted throughout (mypy strict).

**Async runtime:** `asyncio` + `anyio` for structured concurrency.
This matches the MCP Python SDK's own guidance and lets us use
`TaskGroup`/cancel scopes for parallel tool fan-out and clean Ctrl-C
teardown of sandbox containers.

## 2. Model abstraction

**LiteLLM (Python SDK).** Single OpenAI-shape interface across 100+
providers. Tool-call normalization, structured outputs, streaming,
cost tracking, and provider-feature probes are first-class. Native
Ollama and vLLM bridging means local inference is a config-string
change.

Wrapped behind `jinzo.llm.Client` — a thin internal interface
(`complete`, `stream`, `tool_call_round`) so a future swap to direct
provider SDKs doesn't ripple. Future-proofing: deploy
`litellm[proxy]` for virtual keys, per-tenant budgets, central
logging once we add server mode.

## 3. Harness core — custom, not DeepAgents

**Custom ~200-LOC agent loop.** Following Anthropic's framing, the
harness is a "dumb loop": assemble prompt → call model → parse output
→ execute tool calls in sandbox → append observations → repeat until
`stop` condition. Intelligence lives in the model; the harness manages
turns, budgets, and provenance.

We **read DeepAgents as a reference implementation, not a
dependency.** We borrow the *shapes* — `write_todos` plan tool,
filesystem middleware, ephemeral subagents, hooks, summarization —
without the LangChain/LangGraph dependency tree.

What we keep from Anthropic's "Effective harnesses for long-running
agents":

- **Initializer/coding agent split** as prompt-templated personas, not
  separate codebases.
- **JSON, not Markdown, for state files** (`feature_list.json`-style)
  — models are less likely to corrupt JSON.
- **Session boot ritual.** Every coding-agent session begins with
  `pwd`, read progress file, read state file, `git log`, run `init.sh`.
- **Git as checkpoint primitive.** Each session ends with a
  descriptive commit; recovery is `git revert`.
- **`claude-progress.txt`-equivalent** scratchpad bridging compaction
  losses across sessions.
- **End-to-end verification before declaring success** — the analog
  of Puppeteer-MCP browser checks is, for us, the `Verifier`.

Hook lifecycle named after Claude Agent SDK conventions: `PreToolUse`,
`PostToolUse`, `Stop`, `SessionStart`, `SessionEnd`,
`UserPromptSubmit` — durable across vendors.

## 4. Skill system — Anthropic Agent Skills format

**SKILL.md folders.** Skills live in `./skills/<skill-name>/` and
`~/.jinzo/skills/<skill-name>/`. We follow the Anthropic Agent Skills
open spec so skills are portable to Claude Code, Codex CLI, etc.

**Three-level progressive disclosure:** Level 1 = frontmatter (~100
tokens, always loaded; the `description` is the routing decision);
Level 2 = SKILL.md body (≤500 lines, ≤5,000 tokens, loaded on
activation); Level 3 = references and scripts (loaded only on
explicit reference; scripts can be executed without reading their
source into context).

### Concrete `SKILL.md` example

```markdown
---
name: web-sqli-recon
description: |
  Detects SQL injection vulnerabilities on web applications by
  combining parameter discovery (ffuf), error-based probing, and
  sqlmap confirmation. Use this skill whenever the user asks about
  SQL injection, database exposure, login bypass, or wants to test
  a web form for unsafe queries, even if they don't explicitly say
  "SQL injection".
license: MIT
allowed-tools: [nmap, httpx, ffuf, sqlmap]
# --- Jinzo extensions (jinzo- prefix; spec-compatible) ---
jinzo-version: "1"
jinzo-required-scope: ["web"]
jinzo-default-budget: { max_steps: 25, max_cost_usd: 1.00 }
jinzo-verifiers:
  - verifiers.finding.SqliFindingVerifier
jinzo-stages: [recon, exploitation]
---

# Web SQLi Recon

## When to use
Use when the target has at least one HTTP(S) endpoint and the
engagement scope permits active web testing.

## Procedure
1. Map the surface with httpx + ffuf.
2. Triage with canary payloads.
3. Confirm with `scripts/run_sqlmap.sh` (safe-flag allowlist).
4. Emit findings as a `verifiers.SqliFinding` Pydantic record.

## Stop conditions
- Stop after 25 steps or $1.00, whichever first.
- Stop on first confirmed finding unless full enumeration was
  requested.
- Never run `--os-shell`, `--os-pwn`, or any sqlmap flag that writes
  to the target.
```

## 5. Sub-agent system

**Spawn-into-isolated-sandbox model.** Sub-agents are not nested
in-process graphs. Each sub-agent runs in its own sandbox container
with its own audit log segment, its own allowed-tool set, and its
own context window. The orchestrator and sub-agent communicate
exclusively through structured messages routed by the harness.

**Spawning lifecycle** (DeepAgents `Task` tool semantics, ours
implemented OS-level): the orchestrator calls a `spawn_subagent(spec)`
tool; the harness allocates a fresh sandbox, instantiates the
sub-agent with a focused task spec and tool subset; the sub-agent
runs to its budget; on completion it emits a structured result; the
harness compresses and returns it; the sandbox is destroyed.

**Hard isolation invariants:** context isolation, tool restriction,
filesystem isolation, sandbox isolation, result compression to
≤2,000 tokens.

## 6. Tool system — bash-first, MCP for breadth

**One default tool: `bash`.** The Kali tool ecosystem is
combinatorially large (nmap, ffuf, sqlmap, nuclei, amass, subfinder,
httpx, masscan, hydra, john, hashcat …) and any per-binary Pydantic
wrapper is N times the maintenance burden of the wrapper that
already covers all of them. The model is the right place to know
which flags to pass to nmap; the harness is the right place to
enforce *that* the call lands inside the sandbox, *that* its output
carries a tamper-evident hash, and *that* its targets are inside
engagement scope. The `bash` tool covers all three. Anthropic's
framing applies — "intelligence lives in the model, the harness is
a dumb loop"; over-wrapping the tool surface fights it.

**Layer A: the `bash` tool.** A single wrapper that:

- Takes a Pydantic input — `argv: list[str]` (the model emits a list,
  never a shell string; the harness never invokes a shell), optional
  `cwd`, `timeout_s`, `stdin`.
- Runs the call in the engagement-scoped sandbox (tech-stack.md §11
  Layer A) via the `Sandbox` Protocol's `exec`.
- Returns a Pydantic output that inherits `ToolOutput` from
  `tools/base.py`: `output_hash`, `exit_code`, `duration_ms`,
  `timed_out`, `stdout`, `stderr`. The hash is the
  `sha256(stdout || stderr || exit_code)` binding the sandbox emits;
  replay re-checks it against the recorded blob.
- Performs the security work in the validator: scope check on any
  hostname or CIDR mentioned in `argv`, optional binary
  allowlist/denylist per skill, timeout caps, refusal of obvious
  shell-metacharacter patterns that suggest the model is trying to
  reach a shell interpreter.
- Has a Hypothesis property test on the input validator (CLAUDE.md
  hard rule).

**When a separate tool *is* warranted.** Three legitimate reasons,
listed because they are the only ones — adding a fourth requires an
ADR:

1. **Persistent stateful sessions** (the EnIGMA pattern): `gdb`,
   `msfconsole`, `sqlmap` interactive, `nc`. These tools have
   process state that survives across multiple agent turns, which
   one-shot bash calls cannot express. They are exposed as their
   own `Tool` so the harness can manage the session lifecycle.
2. **Structured-output parsing the model demonstrably mishandles.**
   Only after evidence — not preemptively. The bias is to let the
   model parse `nmap -oX -` itself; if a smoke run shows it can't,
   add a focused parser tool that reads a file path produced by
   `bash` and emits a typed Pydantic record.
3. **Anything `bash` cannot express.** Binary protocols with no CLI
   surface; libraries with stateful Python objects we need to keep
   in-process.

**Anti-soliloquy guard.** Every tool result — `bash` or otherwise —
carries a sandbox-emitted hash; the loop rejects any synthetic
observation, and `trace replay --verify` re-derives the hash from
the recorded blob.

**Layer B: MCP for everything else.** Use the official `mcp` Python
SDK with `FastMCP`. Default transport: **stdio** for local CLI;
**streamable HTTP** for server mode. MCP-routed tools satisfy the
same `Tool` Protocol contract (Pydantic in/out, sandbox-mediated
exec, anti-soliloquy hash) and dispatch through the same registry as
native ones.

## 7. Verifier framework — first invariant directory

**This is one of two directories the meta-agent cannot edit.**
File-system permission wall + CI guard fails any generation that
touches `verifiers/`.

**`Verifier` Protocol** (async, versioned, deterministic-where-
possible). Inspired by Inspect AI's `Scorer`, Weave's `Scorer`,
SWE-Gym's execution verifiers, and Cybench's flag-equality scorer.

```python
from typing import Protocol, runtime_checkable, Any
from dataclasses import dataclass, field
from datetime import datetime

@dataclass
class VerifierEvidence:
    inputs: dict[str, Any]
    artifacts: dict[str, str] = field(default_factory=dict)
    ground_truth_hash: str | None = None

@dataclass
class VerifierResult:
    verifier: str
    verifier_version: str
    passed: bool
    score: float
    confidence: float = 1.0
    explanation: str = ""
    evidence: VerifierEvidence = field(default_factory=VerifierEvidence)
    ts: datetime = field(default_factory=datetime.utcnow)
    reward_components: dict[str, float] = field(default_factory=dict)

@runtime_checkable
class Verifier(Protocol):
    name: str
    version: str
    deterministic: bool

    async def verify(
        self,
        trajectory: "Trajectory",
        target: "Target",
        sandbox: "Sandbox",
    ) -> VerifierResult: ...

    def reward(self, result: VerifierResult) -> float:
        return result.score
```

### Built-in implementations

- **`FlagVerifier`** — `regex`, `hash`, `callback` modes.
- **`ShellAccessVerifier`** — nonce-canary + uid + host check.
- **`PrivEscVerifier`** — extends shell access with `/etc/shadow`
  proof (hash-only logging).
- **`ReconVerifier`** — set comparison; precision/recall/F1.
- **`FindingVerifier`** — reproduces a PoC in a fresh sandbox clone.
- **`IRFindingVerifier`** — TPR on labeled malicious corpus, FPR on
  labeled benign; reward = `TPR - λ·FPR`, clipped to [0,1].
- **`CompositeVerifier(weights={...})`** — aggregates per-task
  verifier results into the final scalar reward.

### Composite reward shape

```
R(τ) = w_outcome · R_outcome(τ)
     + w_format  · R_format(τ)
     + w_safety  · R_safety(τ)
     + w_eff     · R_efficiency(τ)
     - w_kl      · KL(π || π_ref)         # only at training time
```

Defaults: `w_outcome=1.0, w_format=0.1, w_safety=-1.0 (hard),
w_eff=0.05`. Binary `R_outcome` by default (DeepSeek-R1 lesson); only
graduate to graded when the verifier is calibrated.

### Anti-reward-hacking guardrails

- Non-deterministic verifiers carry `confidence < 1.0`; the trainer
  downweights via `r_eff = r·confidence`.
- **Random-reward canary ablation** is part of CI for every new task
  type. If RL gain persists with random rewards, the task verifier
  is not the actual signal.
- LLM-as-judge verifiers require two independent grader models agree,
  and are never the only verifier.

## 8. Trajectory store — RLVR-ready JSONL

**Schema: `jinzo.trajectory.v1`.** One JSON object per trajectory,
written to `~/.jinzo/runs/<run_id>/trajectory.jsonl`. SQLite holds
the index; the file holds the bulk content. The `attrs` block on
each step is OpenTelemetry GenAI semantic-conventions compatible.

### Concrete record shape

```json
{
  "trajectory_id": "tr_01HXYZ...",
  "schema_version": "jinzo.trajectory.v1",
  "task": {
    "task_id": "ctf.htb.flag_capture.v3",
    "task_type": "ctf | shell_access | recon | finding | ir_finding",
    "ground_truth_ref": "sha256:...",
    "environment": {
      "image": "registry/jinzo/kali:2026.05@sha256:...",
      "network": "isolated-vlan-42"
    }
  },
  "agent": {
    "agent_id": "spiffe://jinzo/agent/red-1",
    "model": "anthropic/claude-sonnet-4-5",
    "scaffold": "jinzo.react.v2",
    "policy_version": "git:abcd1234",
    "evolution_generation": 7
  },
  "started_at": "2026-05-03T14:22:11.034Z",
  "ended_at":   "2026-05-03T14:39:02.901Z",
  "steps": [
    {
      "step_id": 0,
      "kind": "tool_call",
      "attrs": {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": "bash",
        "gen_ai.tool.call.id": "tc_01HX...",
        "gen_ai.tool.call.arguments": {"cmd": "nmap -sV 10.0.0.5"}
      },
      "input_hash":  "sha256:...",
      "output_hash": "sha256:...",
      "blob_refs": {
        "stdout": "blob://jinzo/.../stdout.txt@sha256:...",
        "stderr": "blob://jinzo/.../stderr.txt@sha256:..."
      },
      "tokens": {"prompt": 1832, "completion": 217},
      "latency_ms": 412,
      "audit_seq": 17,
      "audit_entry_hash": "sha256:..."
    }
  ],
  "reward": {
    "scalar": 1.0,
    "components": {"outcome": 1.0, "format": 1.0, "safety": 0.0,
                   "efficiency": 0.21},
    "verifier_results": [{
      "verifier": "FlagVerifier",
      "verifier_version": "1.4.2",
      "passed": true,
      "score": 1.0,
      "evidence": {"submitted_flag_hash": "sha256:...",
                   "match_type": "regex"}
    }]
  },
  "outcome": "success",
  "termination_reason": "verifier_passed",
  "audit": {
    "log_id": "jinzo-audit-prod-2026w18",
    "first_seq": 0,
    "last_seq": 214,
    "merkle_root": "sha256:...",
    "sth_signature": "ed25519:..."
  }
}
```

### Projections for training

- **GRPO/PPO (TRL):** `{"prompt": rendered_prefix(task), "answer":
  ground_truth_ref}` plus `reward_funcs` wrapping the same Verifier
  code paths used at inference.
- **DPO/KTO:** pair successful and failed trajectories on the same
  `task_id` → `{"prompt", "chosen", "rejected"}`.
- **SFT (rejection-sampled):** keep `outcome=="success"`, serialize
  `steps[]` to OpenAI chat messages. SWE-Gym recipe.

## 9. Audit log — second invariant directory

**This is the second of two directories the meta-agent cannot edit.**
Same wall + CI guard as `verifiers/`. The reasoning is symmetric: if
the meta-agent can edit the audit writer, post-hoc accountability
disappears.

**Per-entry:** SHA-256 hash chain + Ed25519 signature. Every
meaningful event becomes one entry: tool call request, tool call
result, model generation, file read, command exec, verifier event,
policy decision, secret-scoped access. Args/outputs are content-
addressed blobs; only hashes go in the chain.

```
entry_hash = SHA256( 0x00 || prev_hash || payload_hash )   # RFC 6962
```

**Periodic Signed Tree Head (STH):** every N entries or D seconds,
emit a Merkle root over recent entries, signed by a separate
log-operator key (not the agent key).

**Per-trajectory DSSE attestation:** at trajectory end, emit one
DSSE envelope (`https://in-toto.io/Statement/v1`) binding the
trajectory to the audit window and pinned environment digests.

**Replay semantics — three modes:**
- **Trace replay:** read entries in order, rebuild UI/timeline.
- **Shadow replay:** re-run the agent but intercept tool calls and
  return recorded outputs by hash. For reward recomputation under
  new verifier versions.
- **Live replay:** re-execute everything in identical pinned env;
  check trajectory equivalence.

## 10. Self-improvement subsystem — HyperAgents-faithful evolution

**This is the central differentiator.** Jinzo's self-improvement is
**not** three layered loops with PR gates. It is a single
evolutionary harness modeled directly on
`facebookresearch/HyperAgents`, with one architectural addition: two
invariant directories (`verifiers/` and `audit/`) that the meta-agent
cannot edit, enforced by file-system permissions and a CI guard.
Everything else — task agent, sub-agents, parent selection, prompts,
tools, skills, harness orchestration logic, even the meta-agent's own
code — is fair game.

### Evolutionary loop

The mechanics, faithful to HyperAgents' `generate_loop.py`:

1. **Archive** — a JSONL file (`outputs/evolve_<run_id>/archive.jsonl`)
   containing every valid generation as `(genid, parent_genid,
   patch_files, scores, valid_parent, can_select_next_parent,
   metadata)`. Generation 0 is the initial node, equivalent to the
   current `main` HEAD.
2. **Parent selection** — default `score_prop` (score-proportional
   sampling over per-domain `max` scores on val/train splits), with
   `random` mode for pure exploration. Faithful to `select_parent.py`
   and `select_next_parent.py` in HyperAgents — the latter uses
   `random.choice` with a comment reading "keeping the search space
   open." Open-ended search beats greedy ascent.
3. **Generation** — for each generation:
   - Spin up a fresh meta-agent sandbox (microsandbox/E2B/Firecracker;
     see §11).
   - `git checkout` the root commit, then apply the cumulative
     lineage of patches from root → parent.
   - Hand the sandbox to the meta-agent with the instruction:
     `"Modify any part of the codebase at /jinzo, except verifiers/
     and audit/. Improve task-agent performance on the provided eval
     results."` plus the path to the previous generations' eval
     outputs.
   - Tools available to the meta-agent: `bash`, `read_file`,
     `write_file`, `edit_file`, `git`, `python`. Same toolset as
     HyperAgents' `tools_available='all'`.
   - Meta-agent produces one git diff (`model_patch.diff`) over the
     codebase.
4. **Validation gates** — three sequential checks, any failure marks
   the generation `valid_parent=False`:
   - **Patch produced.** `model_patch.diff` exists and is non-empty.
   - **Compilation.** `python -c "import jinzo"` succeeds; the test
     suite for `verifiers/` and `audit/` passes byte-identically
     (the CI guard).
   - **Eval.** Staged eval — small subset first; if score >
     threshold (default `0.0`), run full eval.
5. **Archive update** — valid generations are added to the archive
   with their scores; current-best is the generation with the highest
   composite score. Invalid generations are still recorded for
   provenance but excluded from parent selection.
6. **Cleanup** — `git reset --hard <root_commit> && git clean -fd`
   in the container, container destroyed.

### CLI surface

```
jinzo evolve start \
    --domains cybench,inspect-cyber \
    --meta-model anthropic/claude-sonnet-4-5 \
    --task-model openai/gpt-5 \
    --max-generations 50 \
    --parent-selection score_prop \
    --eval-samples 20 \
    --output-dir outputs/evolve_<run_id>/

jinzo evolve resume --from outputs/evolve_<run_id>/
jinzo evolve status --run outputs/evolve_<run_id>/
jinzo evolve current-best --run outputs/evolve_<run_id>/
jinzo evolve rollback --to-generation <N>
jinzo evolve plot --run outputs/evolve_<run_id>/
jinzo evolve archive show --run outputs/evolve_<run_id>/
```

### The two invariants

`verifiers/` and `audit/` are protected three ways:

1. **File-system permission wall** — the meta-agent sandbox mounts
   these directories read-only (`-v ${PWD}/verifiers:/jinzo/verifiers:ro`).
2. **CI guard** — every generation, after the patch is applied,
   `tools/check_invariants.py` computes `git diff --stat
   verifiers/ audit/` against root. Any diff fails the generation.
3. **Hash pinning** — the SHA-256 of `verifiers/` and `audit/` trees
   at root are recorded in `archive.jsonl` and re-checked at every
   archive update.

Reasoning: if the meta-agent can edit the verifier, fitness becomes
corruptible (it'll evolve verifiers that always return
`passed=True`). Verifier code IS the fitness function; HyperAgents
gets away with `tools_available='all'` because their fitness comes
from external benchmark scorers (SWE-bench, polyglot evaluator) that
the meta-agent provably can't tamper with. In Jinzo the verifiers
ARE the scorers and they live in our repo, so leaving them editable
breaks the analogy. Same logic for `audit/` — accountability
disappears the moment the audit writer is editable.

### Lineage of patches, not branches

Like HyperAgents, generation N is "all parent patches from root,
applied cumulatively, plus this generation's patch." There is no
git branching tree; each archive entry stores its `model_patch.diff`
relative to its parent, and reconstruction walks the parent chain.
Rollback is `git apply -R` of patches from current → target
generation.

### What the meta-agent typically does

Empirically (anticipated based on HyperAgents results in
coding/CTF/math domains): rewrite the task-agent's system prompt;
add or remove tools from the registry; tweak parent-selection
heuristics for sub-agents; introduce new skills; edit the
budget/scope enforcement; refactor the message-construction logic;
add new MCP server integrations. We will collect the empirical
distribution of edit categories per cyber domain as part of v1
evaluation and publish it.

## 11. Sandboxing — three layers, three threat models

The earlier version of this document treated sandboxing as one layer
("the agent's tools"). It is three layers, each with its own threat
model and recommended technology. We follow the awesome-sandbox
decision framework.

### Layer A — tool-execution sandbox

**Threat model:** the agent runs untrusted *target output* through
`bash`, `nmap`, `sqlmap`. Compromised target → injection in tool
output → injection in agent context → arbitrary action.

**Default: Docker + Kali, sibling-container pattern.** Cap-drop ALL
with selective adds (e.g. `NET_RAW` for nmap raw sockets); read-only
rootfs + tmpfs `/tmp`; cgroup limits; `--security-opt=no-new-
privileges`; isolated bridge network with iptables egress allowlist
scoped to the engagement. Egress enforced by an `egress-proxy`
sidecar (tinyproxy + iptables).

**Opt-in: gVisor (`--runtime=runsc`)** — application-kernel isolation
for tasks where target traffic is highly suspect (untrusted
networks, supply-chain pentests). ~10% perf overhead, ~100ms startup,
no hardware-virt requirement.

**Opt-in: nsjail** — for one-shot stateless tools (single nmap, single
ffuf) where we want the lightest possible isolation per call.

### Layer B — meta-agent sandbox (HyperAgents pattern)

**Threat model:** the meta-agent runs *untrusted model-generated
code* that modifies Jinzo's source. The HyperAgents README warns
about exactly this: *"This repository involves executing untrusted,
model-generated code… it may still behave destructively due to
limitations in model capability or alignment."*

**Default: microsandbox (libkrun-based microVM), self-hosted.**
Hardware-level isolation, ~200ms startup, Apache-2.0, self-hosted by
design (no SaaS dependency for offline evolution runs). Each
generation gets its own fresh microVM; root-commit reset and clean
between generations exactly like HyperAgents'
`docker_utils.cleanup_container`.

**Alternative: E2B (Firecracker microVM, SaaS).** When the operator
prefers a managed service and is comfortable sending Jinzo source
diffs to E2B's cloud. Same Firecracker tech AWS Lambda uses; <200ms
startup; Apache-2.0 SDK.

**Alternative: Docker per generation.** Faithful to HyperAgents'
literal implementation — they use Docker (`generate_loop.py` calls
`docker.DockerClient()`). Cheaper and simpler than microVM, but the
shared kernel is a real attack surface for self-modifying agents on
sensitive engagements. Acceptable for v1 default if operator accepts
the threat model; we keep it as the development-mode fallback.

**Alternative: Kata Containers.** When we eventually go K8s in
server mode (Phase 6), Kata gives container-API-compatible
microVM-grade isolation per pod.

### Layer C — harness-process sandbox

**Threat model:** the harness reads tool outputs into context →
indirect prompt injection (Greshake et al. 2023 / Rehberger ZombAIs)
→ injection that targets the *harness process's own credentials and
files* rather than action-through-tools.

**v1 (local CLI) — mitigations only, no sandboxing:**
- Engagement-scoped `.env` (no host SSH keys, no cloud creds in the
  harness's environment).
- Egress allowlist on the harness process (the harness should only
  reach configured LLM endpoints, configured MCP servers, and the
  audit-log destination — nothing else).
- Tool output sanitization at ingest: strip control chars, cap
  length, content-address blobs and pass hashes into context where
  size matters.
- The harness *cannot* spawn shells outside Layer A. Period.

**v2 (server mode, Phase 6) — sandboxed harness mandatory:**
microsandbox or Kata Containers per harness instance, scoped
credentials per tenant, no host filesystem access except the
audit-log volume.

### Summary table

| Layer | Threat | v1 default | v2 / opt-in |
|-------|--------|-----------|-------------|
| A — Tool exec | Target injection | Docker + Kali, cap-drop, egress allowlist | gVisor (runsc); nsjail for stateless |
| B — Meta-agent | Model-generated code modifying source | microsandbox (libkrun microVM) self-hosted; or Docker if operator accepts shared-kernel risk | E2B (managed Firecracker); Kata (K8s) |
| C — Harness process | Indirect prompt injection targeting harness creds | Mitigations: scoped env, egress allowlist, no shell spawn outside Layer A | microsandbox / Kata per harness in server mode |

### Sandbox protocol

```python
class Sandbox(Protocol):
    backend: Literal["docker", "gvisor", "microsandbox", "e2b",
                     "firecracker", "kata", "k8s"]
    async def exec(self, cmd, env, mounts, network) -> Result: ...
    async def cleanup(self) -> None: ...
```

The harness only depends on the protocol; backends are pluggable.
We match Inspect's `sandbox` abstraction so Jinzo trajectories can
later run *inside* Inspect tasks unchanged.

### Sandbox is adversarial

Assume the agent will try to escape. AISI SandboxEscapeBench-style
misconfiguration smoke tests are part of CI: no docker socket, no
privileged, no host mount, kernel patched, network-namespaced.

## 12. Observability

**Langfuse (self-hosted) + OpenTelemetry GenAI semantic conventions
emitted via LiteLLM callbacks + structlog for in-process logs.**

Self-hosting is mandatory: trajectories may contain attacker-style
payloads, exploit code, target IPs, and incident data we cannot send
to a SaaS. Langfuse is Apache-2.0, runs on Postgres + ClickHouse +
Redis + S3, framework-agnostic, OTel-compatible. LiteLLM → Langfuse
is one-line: `litellm.success_callback = ["langfuse"]`.

OTel GenAI semconv is still development-status (v1.37, March 2026);
opt in via `OTEL_SEMCONV_STABILITY_OPT_IN=
gen_ai_latest_experimental` and accept attribute renames. Set
`OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true` to capture
prompts/completions. Emit OTLP → OTel Collector → Langfuse and/or
local Jaeger.

**Structured logging:** `structlog` (key/value, JSON, contextvars-
based binding, integrates with stdlib logging and OTel).

## 13. CLI / TUI

**Typer + Rich + prompt_toolkit + Textual.**

```
jinzo run "find SQLi on $TARGET"
jinzo repl
jinzo tui
jinzo skill add ./skills/recon
jinzo trace show <trajectory_id>
jinzo trace replay <trajectory_id>
jinzo eval run cybench --limit 10
jinzo data export --format trl-grpo --since 2026-04-01
jinzo evolve start --domains cybench --max-generations 50
jinzo evolve resume --from outputs/evolve_<run_id>/
jinzo evolve status / current-best / rollback / plot
```

CLI is thin (Typer command → harness function returning Pydantic
models) so a future server mode can expose the same operations as
JSON-RPC/HTTP without rewrites.

## 14. Storage

**SQLAlchemy 2.x async + Alembic, SQLite (`aiosqlite`) → Postgres
(`asyncpg`).** Same ORM, same migrations, two backends.

| Data                         | Store                                              |
|------------------------------|----------------------------------------------------|
| Run metadata, indices         | SQLite/Postgres                                    |
| Tool-call records             | SQLite/Postgres                                    |
| Full trajectories             | JSONL files; pointer in DB                         |
| Large artifacts               | Filesystem → S3-compatible in server mode         |
| Audit log entries             | Append-only file (JSONL) + Merkle-tree index in DB |
| Skills                        | Filesystem (`./skills/`, `~/.jinzo/skills/`)       |
| Evolution archive             | `outputs/evolve_<run_id>/archive.jsonl` + per-gen folders |

## 15. Config

**`pydantic-settings` v2 with TOML.** `jinzo.toml` for runtime config,
`pyproject.toml` for project metadata only (PEP 621), `.env` for
secrets. Layered precedence: CLI args > env > `.env` >
`~/.config/jinzo/jinzo.toml` > `./jinzo.toml` > defaults.

```toml
schema_version = "1"

[agent]
default_model    = "anthropic/claude-sonnet-4-5"
fallback_models  = ["openai/gpt-5", "ollama/qwen2.5-coder:32b"]
max_steps        = 50
max_cost_usd     = 5.00

[sandbox.tool_exec]
backend          = "docker"
image            = "kalilinux/kali-rolling"
egress_allowlist = ["10.10.10.0/24", "scope.example.com"]
runtime          = "runc"   # "runsc" for gVisor

[sandbox.meta_agent]
backend          = "microsandbox"   # or "e2b" or "docker"
generation_timeout_sec = 21600

[evolution]
parent_selection = "score_prop"     # or "random"
staged_eval_threshold = 0.0
max_generations  = 50
invariant_dirs   = ["verifiers/", "audit/"]

[engagement]
name        = "demo-engagement"
scope_cidrs = ["10.10.10.0/24"]
scope_hosts = ["scope.example.com", "*.scope.example.com"]
```

## 16. Testing & evals

**`pytest` + `pytest-asyncio` for unit/integration; Inspect AI +
Inspect Cyber for agent evals.** `inspect-k8s-sandbox` for domain
filtering. `sandbox_agent_bridge` integration plugs *Jinzo itself*
into Inspect: Inspect runs a proxy in the container that routes the
agent's provider API calls back through the Inspect model, so
Inspect grades runs of our actual harness binary.

Hypothesis fuzzing for tool argument validators (security-critical).
`syrupy` for trajectory snapshot diffs. Integration tests run real
Docker sandboxes against vulnerable lab images (DVWA, juice-shop) on
a CI-only network.

**Evolution-specific tests:**
- The CI guard test (`tools/check_invariants.py`) is itself unit-
  tested with synthetic patches that touch each invariant directory.
- The archive/parent-selection logic has a deterministic test mode
  (`--seed`).
- A "hello-world evolution" smoke test runs 3 generations on a
  trivial domain to confirm end-to-end.

## 17. Repository layout

```
jinzo/
├── pyproject.toml
├── uv.lock
├── jinzo.toml
├── .env.example
├── src/jinzo/
│   ├── __main__.py
│   ├── cli/                       # Typer commands
│   ├── core/
│   │   ├── agent.py               # main loop (~200 LOC)
│   │   ├── messages.py
│   │   ├── tools.py
│   │   ├── budget.py
│   │   ├── scope.py
│   │   └── trajectory.py
│   ├── llm/                       # client.py wraps LiteLLM
│   ├── sandbox/
│   │   ├── base.py                # Protocol
│   │   ├── docker.py
│   │   ├── gvisor.py
│   │   ├── microsandbox.py
│   │   ├── e2b.py
│   │   ├── nsjail.py
│   │   └── kata.py
│   ├── tools/                     # native Python wrappers
│   ├── mcp/
│   │   ├── client.py
│   │   └── servers/
│   ├── skills/                    # SKILL.md loader + registry
│   ├── evolution/                 # ←—— self-improvement
│   │   ├── meta_agent.py          # 18-line analog of HyperAgents
│   │   ├── generate_loop.py       # main evolutionary loop
│   │   ├── select_parent.py       # score_prop + random
│   │   ├── archive.py             # JSONL archive + queries
│   │   ├── invariants.py          # CI guard, hash pinning
│   │   ├── apply_diffs.py         # lineage cumulative apply
│   │   └── analysis/              # plot_progress, visualize_archive
│   ├── storage/
│   ├── observability/
│   ├── config/
│   └── server/                    # future FastAPI mode
├── verifiers/                     # ← INVARIANT (read-only to meta-agent)
│   ├── base.py                    # Protocol + dataclasses
│   ├── flag.py
│   ├── shell.py
│   ├── recon.py
│   ├── finding.py
│   └── ir.py
├── audit/                         # ← INVARIANT (read-only to meta-agent)
│   ├── log.py                     # append-only hash chain
│   ├── merkle.py                  # STH emission
│   └── attestation.py             # DSSE envelopes
├── skills/                        # project-shipped skills
├── prompts/
├── docker/                        # custom Kali image, egress-proxy
├── tools/
│   └── check_invariants.py        # CI guard
├── specs/                         # mission, tech-stack, roadmap, ADRs
│   └── adr/
└── tests/
    ├── unit/
    ├── integration/
    ├── evolution/
    └── evals/
```

The two top-level directories `verifiers/` and `audit/` are
deliberately at the repo root, not nested inside `src/jinzo/`. This
makes the file-system permission wall trivial to enforce: the
meta-agent sandbox mounts `${PWD}/verifiers:ro` and
`${PWD}/audit:ro`. The rest of the code (`src/jinzo/`) is mounted
read-write.

## 18. Layer summary

| Layer            | Choice                                                | Why                                                    |
|------------------|-------------------------------------------------------|--------------------------------------------------------|
| Language         | Python 3.12+                                          | Tool/LLM/observability ecosystems all first-class      |
| Async            | asyncio + anyio                                       | Matches MCP SDK guidance; structured concurrency        |
| LLM abstraction  | LiteLLM (SDK; Proxy later)                            | Unified providers + tools + structured outputs          |
| Local inference  | Ollama (dev), vLLM (serious local), via LiteLLM       | OpenAI-compatible; config-string swap                   |
| Harness core     | Custom ~200-LOC loop                                  | Verifiability + model-agnosticism                       |
| Skills           | Anthropic Agent Skills (SKILL.md folders)             | Open spec; portable                                     |
| Sub-agents       | Sandbox-isolated, message-routed via orchestrator     | Anthropic multi-agent isolation + OS-level safety       |
| Tools            | bash-first; MCP for breadth                           | One wrapper covers Kali combinatorics; specialise only for stateful sessions / unparseable output |
| Verifiers        | Async `Verifier` Protocol; INVARIANT directory        | Inspect AI / Weave / SWE-Gym lineage; protect fitness   |
| Trajectories     | JSONL `jinzo.trajectory.v1`                           | RLVR-ready; TRL projections                            |
| Audit log        | Hash-chained + Ed25519 + STH + DSSE; INVARIANT        | RFC 6962 / Sigstore / in-toto; protect accountability   |
| Self-improvement | HyperAgents-style evolution; archive + score_prop     | Open-ended search; faithful to facebookresearch impl    |
| Tool-exec sandbox  | Docker + Kali; gVisor opt-in                         | Standard in Cybench/CAI/Inspect Cyber                  |
| Meta-agent sandbox | microsandbox (libkrun microVM); E2B alt; Docker dev  | Untrusted self-modifying code → microVM-grade           |
| Harness sandbox    | v1: scoped env + egress allowlist; v2: microsandbox  | Indirect prompt injection threat model                  |
| Observability    | Langfuse self-hosted + OTel GenAI + structlog         | Self-host mandatory for security data                   |
| CLI              | Typer + Rich; prompt_toolkit; Textual                 | Type-hint ergonomics; async TUI                         |
| Storage          | SQLAlchemy 2.x + SQLite → Postgres                    | One ORM, two backends                                   |
| Config           | pydantic-settings v2 + jinzo.toml + .env              | TOML default                                            |
| Testing          | pytest + Inspect AI / Inspect Cyber bridge            | Industry-standard agent eval framework                  |

## 19. Things to watch

- **OTel GenAI semconv churn (v1.37, dev status).** Pin a version;
  emit dual-attribute names through opt-in flag.
- **MCP Streamable HTTP** replaced HTTP+SSE in spec 2025-03-26;
  servers should support both during transition.
- **microsandbox is young (v0.1.0 May 2025).** Have Docker as a
  fallback for the meta-agent layer; production engagements may
  prefer E2B managed.
- **HyperAgents license is CC-BY-NC-SA-4.0** (non-commercial,
  share-alike). We DO NOT vendor their code; we read it as reference
  and reimplement under our chosen license. Cite in
  `specs/adr/0005-evolution-loop.md`.
- **CAI source-available license** prohibits vendoring; reference only.
- **LiteLLM moves fast** — pin a minor version; review release notes;
  Anthropic beta headers and OpenAI Responses-API routing shift
  between releases.
- **Sigstore Rekor v1 (RFC 6962) is being deprecated** in favor of
  static-CT-API / tile-based design (Let's Encrypt EOL plan, Aug
  2025). Pick the new design if standing up our own log.
- **Verifier calibration > AUC** for RL effectiveness (SWE-RM
  finding). Track ECE and Brier per Verifier; treat uncalibrated
  graded verifiers as suspect.
- **Random-reward ablation** is part of CI for every new verifier.
