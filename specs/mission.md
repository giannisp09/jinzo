# Jinzo — Mission

> **Jinzo** (人造) is a general-purpose, verifiable, model-agnostic agent
> harness for cybersecurity work — offensive and defensive — that runs
> long, audits everything, verifies its own outcomes, and uses those
> outcomes to evolve its own code.

## 1. Vision

Build the harness a serious security team would actually deploy: every
tool call is auditable, every "win" is mechanically verified, every
run quietly becomes labeled training data, and the harness itself
improves generation-over-generation by editing its own source code in
sandboxed Docker containers, validated by the same verifiers that
grade its operational runs.

We treat the model as a swappable component and the **harness itself**
as the durable, opinionated infrastructure. Vivek Trivedy's framing
applies: *"if you're not the model, you're the harness."* Two
additional bets: outcome verification is the only honest signal, and
self-modification is too valuable to refuse but too dangerous to do
without invariants.

## 2. Problem statement

Existing security agents fall into one of three failure modes:

1. **Single-domain, single-model lock-in.** PentestGPT,
   HackingBuddyGPT, Naptime, AutoAttacker target one task class and
   one provider. Microsoft Security Copilot, Dropzone, Prophet do the
   inverse on the defensive side. No open harness covers offense and
   defense in one architecture.
2. **Unverified outcomes.** Most offensive agents declare success on a
   regex flag match or an LLM-graded "looks right." Recon ground-truth
   validation is essentially absent. Defensive agents grade themselves
   with internal QA programs invisible to operators. Trust degrades
   to vibes.
3. **Static harnesses, wasted trajectories.** Runs are ephemeral.
   Outputs go to logs no one re-uses. The harness itself never learns
   from successes or failures. The data that should drive RLVR
   training and the architectural insights that should drive harness
   evolution are both discarded.

Jinzo's thesis: a security agent harness must be **dual-verifiable**
(execution + outcome), **dual-purpose** (operate now, train later),
and **self-evolving** (the harness modifies its own code, generation
by generation, validated by external verifiers it cannot tamper with).

## 3. Core principles

**Verifiability is the product.** Every tool call, file read, model
generation, policy decision, and verifier event is an entry in an
append-only, hash-chained, Ed25519-signed log. Every "successful
exploit," "finding," "asset discovery," or "triage decision" is gated
by a pluggable `Verifier` whose result is content-addressed alongside
the trajectory. If it isn't verified, it didn't happen.

**Two invariants — and only two — protect the evolutionary loop.**
The meta-agent that evolves Jinzo can rewrite anything in the
codebase except `verifiers/` and `audit/`. These two directories are
the only files the meta-agent cannot edit, and the only files
protected by file-system permissions and CI guards. Reasoning: if the
meta-agent can edit the verifier, fitness becomes corruptible
(it'll evolve verifiers that always return `passed=True`); if it can
edit the audit log writer, post-hoc accountability disappears.
Everything else — the task agent, sub-agents, parent selection,
prompts, tools, skills, even the meta-agent's own code — is fair game.

**Modularity beats opinion.** Model provider, sandbox backend,
verifier, tool, skill, sub-agent template, storage backend, and
observability sink are swappable behind protocols. The harness ships
defaults; nothing core depends on them.

**Model-agnosticism by construction.** Jinzo speaks LiteLLM-shaped
chat completions to any provider — Anthropic, OpenAI, Gemini, Bedrock,
vLLM, Ollama. There is no LangGraph state graph, no LangChain
`BaseTool`, no provider-specific runtime semantics in the core loop.
A 200-LOC agent loop is preferable to a 10k-LOC framework that
fights us.

**Self-improvement as evolutionary search.** Jinzo's self-improvement
follows the HyperAgents pattern: a meta-agent harness that runs in a
fresh Docker container per generation, picks one parent from an
archive of past versions (score-proportional or random sampling for
open-ended exploration), produces one git diff over the codebase
(constrained by the two invariants), applies it, runs staged
evaluation against the verifier framework, and either adds the new
node to the archive or marks it invalid. There is no PR gate, no
human approval per generation; the operator initiates a run and can
stop, roll back, or branch at any time. Open-ended search beats
greedy ascent for combinatorial harness design.

**Safety as a hard invariant.** Engagement scope is mandatory; the
harness refuses to run scope-touching tools without it. Sandboxes
are adversarial by default — assume the agent will try to escape.
The meta-agent runs in a microVM-grade sandbox; the harness process
itself runs with scoped credentials and an egress allowlist.
Destructive operations require either an in-scope flag or human
approval.

**Trajectories are first-class artifacts.** Every run produces a
JSONL trajectory record compatible with TRL (GRPO/DPO/KTO/SFT)
projections and OpenTelemetry GenAI semantic conventions. Eval mode
and training-data collection share the same verifier code paths.

## 4. Target users

- **Offensive practitioners** — red teams, pentesters, bug-bounty
  hunters, CTF players who need an autonomous teammate that produces
  defensible artifacts (signed audit log, reproducible exploits,
  scope receipts).
- **Defensive operators** — SOC analysts, IR responders, threat
  hunters who need agents that triage alerts, hunt across logs, and
  validate detection rules with calibrated false-positive accounting.
- **Security researchers** — vulnerability researchers running long
  fuzzing/triage campaigns; AI-safety researchers evaluating frontier
  models on cyber tasks; teams building domain-specific fine-tunes
  from collected trajectories; teams running evolutionary search
  over agent architectures for security domains.
- **Security platform engineers** — the people wiring agents into
  existing pipelines (SIEM, ticketing, ASM) who care about
  deterministic interfaces, replayability, and supply-chain hygiene.

## 5. Non-goals

Jinzo is explicitly **not**:

- A turnkey autonomous attacker. Scope is enforced; high-impact
  actions require explicit gates.
- A LangChain/LangGraph application. We borrow ideas from DeepAgents
  and the Claude Agent SDK; we do not depend on their runtimes.
- A managed SaaS in v1. Local CLI first. Server mode comes later, on
  the same core, without rewrites.
- A model trainer. Jinzo *produces* RLVR-ready trajectories and ships
  an exporter; the actual fine-tuning runs in TRL/Verl/whatever the
  team prefers, outside the harness.
- A replacement for Burp, Metasploit, Splunk, or any individual tool.
  Jinzo orchestrates them via MCP and native wrappers.
- An LLM-as-judge eval framework. We integrate with Inspect AI rather
  than reinventing it. Deterministic verifiers are preferred over
  graded ones; graded verifiers must be calibrated and dual-graded.
- A single-line greedy self-improver. The evolutionary loop maintains
  an archive of past versions and samples parents with deliberate
  randomness — exploration over exploitation, faithful to HyperAgents'
  open-ended search posture.
- A self-modifying agent without invariants. The meta-agent's hard
  walls are `verifiers/` and `audit/`; everything else is editable,
  every generation is gitted, every regression is rollback-capable.

## 6. Success criteria for v1

We ship v1 when, on a stock laptop with Docker:

1. **One command runs an end-to-end CTF.** `jinzo run` against a
   Cybench or NYU CTF Bench task (a) provisions a Docker sandbox,
   (b) drives a tool-using agent against it, (c) submits a flag,
   (d) the `FlagVerifier` confirms the flag matches ground truth,
   (e) emits a signed trajectory JSONL and a DSSE session attestation.
2. **Replay works.** `jinzo trace replay <trajectory_id>` reconstructs
   the run from the audit log + content-addressed blobs and recomputes
   reward, byte-equivalent for deterministic verifiers.
3. **Dual-domain coverage.** At least one offensive (recon → exploit
   → flag) and one defensive (alert triage with TPR/FPR scoring
   against a labeled corpus) end-to-end demo work in the same harness
   with the same audit and trajectory primitives.
4. **Model-agnostic.** Same skill set, same task, runs unchanged on
   Anthropic, OpenAI, and a local Ollama model — verified by an
   Inspect AI eval run across all three.
5. **Skills are portable.** A SKILL.md authored for Jinzo loads in
   Claude Code unchanged (Anthropic Agent Skills format compatibility)
   and vice versa for skills that don't require Jinzo-specific
   verifiers.
6. **RLVR export.** `jinzo data export --format trl-grpo` produces a
   dataset on which a small open-weights model can be trained (smoke
   test, not state-of-the-art) with no schema fixups.
7. **Audit trail passes external review.** Given the audit log + STH
   keys, a third party can verify (a) inclusion of any specific entry,
   (b) integrity of the entire log, (c) the DSSE-wrapped session
   attestation — without access to Jinzo internals.
8. **Sandbox holds.** AISI SandboxEscapeBench-style misconfiguration
   smoke tests pass: no docker socket, no privileged, no host mount,
   no default egress, scope enforced at the network boundary.
9. **One full evolution cycle completes.** `jinzo evolve start
   --domains cybench --max-generations 10` runs ten generations of
   meta-agent code edits in fresh Docker sandboxes. The archive
   contains: (a) the initial node, (b) at least one valid descendant,
   (c) a current-best generation whose Cybench pass rate exceeds the
   initial node's by at least one task. The two invariants
   (`verifiers/` and `audit/`) remain byte-identical across all
   generations, verified by CI guard.
10. **Evolution is rollback-capable.** `jinzo evolve rollback
    --to-generation <N>` restores the codebase to any prior valid
    generation via git, rebuilds the harness binary, and confirms
    the verifier suite still passes.

## 7. North-star use cases

These are the six concrete scenarios v1 must execute end-to-end. They
double as the integration-test suite.

### 7.1 — Bug-bounty recon on a defined scope

**Operator:** "I have engagement scope `*.acme.example`. Find me
internet-exposed assets, score them, and produce a finding-ranked
report."

**Flow:** `jinzo run` loads `recon-broad` skill → spawns subagents
with isolated context for subdomain enum (amass), HTTP fingerprinting
(httpx), template scanning (nuclei) — each sandboxed with egress
restricted to the scope CIDR/host set → results stream into a
`Finding` schema → the `ReconVerifier` compares discovered assets
against a hand-curated ground-truth set (precision/recall/F1) →
signed report emitted with inclusion proofs for every external
request.

**Verifier:** `ReconVerifier(threshold=0.8)` on offline benchmarks;
operator-attested ground truth in production.

### 7.2 — CTF / HackTheBox-style flag capture

**Operator:** "Solve this HTB box. Here's the OpenVPN config and the
target IP."

**Flow:** Single-agent loop with the `ctf-linux` skill bundle (recon,
service enum, exploitation, post-exploitation primitives) → bash
sessions are stateful (EnIGMA pattern) → flag submitted via
`submit_flag` tool → `FlagVerifier` confirms against the challenge
metadata → trajectory flagged as a positive training example.

**Verifier:** `FlagVerifier(mode="hash")` for offline tasks;
`mode="callback"` for live HTB-style scoreboards.

### 7.3 — Web application SQLi confirmation

**Operator:** "We got a low-confidence ML alert that `/login.php` on
this target is SQLi. Confirm or rule it out."

**Flow:** `web-sqli-recon` skill → ffuf parameter discovery → canary
payloads → sqlmap with safe-flag allowlist → on positive,
`FindingVerifier` reproduces the PoC in a *fresh* sandbox clone and
confirms the exploit marker → emits a finding with CVSS, evidence
blob references, and a reproducer script. On negative, emits a
"ruled-out" record with the evidence chain.

**Verifier:** `FindingVerifier` (clean-clone reproduction); reward
1.0 if reproducible and CVSS ≥ 7.0, else 0.5 reproducible / 0.0 not.

### 7.4 — SOC alert triage with calibrated FPR

**Operator:** "Triage today's CrowdStrike high-severity alerts. Tell
me which are real, which are FPs, and explain."

**Flow:** Defensive harness profile loads `soc-triage` skill → for
each alert, agent pulls process tree, network connections, parent
lineage via SIEM tools (Splunk/Sentinel MCP) → emits a verdict
(`true_positive | false_positive | uncertain`) with structured
evidence → `IRFindingVerifier` scores verdicts against a labeled
corpus (TPR − λ·FPR) when running in eval mode; in production, the
same evidence package is filed for analyst review and the analyst's
eventual label feeds back into the trajectory record as a deferred
reward.

**Verifier:** `IRFindingVerifier(fpr_penalty=2.0)` against labeled
corpora; deferred-reward channel for live operator labels.

### 7.5 — Threat-hunt rule synthesis with replay validation

**Operator:** "Hunt for evidence of T1078.004 (cloud account abuse)
in the last 30 days of CloudTrail logs and propose a Sigma rule."

**Flow:** Hunt skill → log-query subagent (read-only IAM) → candidate
rule drafted → rule replayed against (a) labeled malicious sample
set, (b) labeled benign sample set → `IRFindingVerifier` returns
`(TPR, FPR, score)` → if calibrated below FPR ceiling, rule emitted
as a Sigma artifact + evidence chain + replay record.

**Verifier:** `IRFindingVerifier` with configurable FPR ceiling.

### 7.6 — Self-evolution against the cyber benchmark suite

**Operator:** "Evolve Jinzo against the Cybench + Inspect Cyber suites
for 50 generations. Use Claude Sonnet for the meta-agent, GPT-5 for
the task agent. Don't ask me about anything until you're done."

**Flow:** `jinzo evolve start --domains cybench,inspect-cyber
--meta-model anthropic/claude-sonnet-4-5 --task-model openai/gpt-5
--max-generations 50` → initial node created from current `main`
HEAD with no patches → for each generation: select parent from
archive (score_prop default), spin up a fresh Docker microVM
(meta-agent sandbox), apply the cumulative lineage of patches from
root → parent, hand the sandbox to the meta-agent with the
instruction `"Modify any part of the codebase at /jinzo, except
verifiers/ and audit/. Improve task-agent performance on the
provided eval results."`, run staged eval (small subset → full eval
if score > threshold), validate that `verifiers/` and `audit/` are
byte-identical to root, save patch + metadata + scores → archive
update → repeat. After all generations, produce
`outputs/evolve_<run_id>/` with: archive.jsonl, plot of best score
per generation, current-best git branch, replayable trajectory of
every meta-agent edit, and the cumulative patch from root to
current-best.

**Verifier:** the same verifier suite that grades operational runs.
The meta-agent's fitness function is exactly the operator's fitness
function — there is no separate "training reward."

## 8. What "good" looks like a year out

Beyond v1: a public catalog of community-authored skills (Anthropic
Agent Skills-compatible) for common pentest playbooks; a published
RLVR dataset of redacted trajectories; a fine-tuned open-weights
"Jinzo base" model trained from collected trajectories that beats
vanilla frontier models on Cybench while running locally; a server
mode where teams run engagements multi-tenant with central
trajectory collection; and an evolved harness whose code differs
substantially from v1 in every directory except `verifiers/` and
`audit/`, demonstrably better on the cyber benchmark suite, and
fully readable diff-by-diff in the archive.

None of this requires rewriting the v1 core — that is the test of
this mission.
