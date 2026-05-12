# ADR 0004 — Invariant directories at the repo root

- **Status:** Accepted
- **Date:** 2026-05-05
- **Phase:** 0 (locks in Phase 3, programmatically enforced from Phase 5.1)

## Context

Phase 5 introduces an evolutionary meta-agent that edits Jinzo's own
codebase generation by generation, modelled on
`facebookresearch/HyperAgents`. HyperAgents grants its meta-agent
`tools_available='all'` because their fitness signal comes from
external benchmark scorers (SWE-bench, polyglot evaluator) that the
meta-agent provably cannot tamper with.

Our fitness signal lives in this repo: the verifier framework is what
turns trajectories into reward, and the audit log is what makes
post-hoc accountability possible. If the meta-agent can edit either,
the whole self-improvement story collapses:

- **Editable verifiers** → fitness becomes "verifier always returns
  `passed=True`," which trivially maximises reward without solving
  any task.
- **Editable audit writer** → a generation can rewrite history to
  hide bad behaviour, breaking accountability.

So we need *some* part of the codebase that the meta-agent demonstrably
cannot edit, and that boundary must be enforceable in three independent
ways (defence in depth) — anything weaker is one bug away from
failure.

## Decision

Two top-level directories at the **repo root** — `verifiers/` and
`audit/` — are **INVARIANT**: read-only to the evolutionary
meta-agent. They live next to `src/jinzo/` (not under it) so the
filesystem boundary is trivial to express.

Three independent gates protect them:

1. **Filesystem permission wall.** The meta-agent sandbox mounts both
   directories read-only:
   `-v ${PWD}/verifiers:/jinzo/verifiers:ro` and the same for
   `audit/`. A write attempt by the meta-agent fails at the kernel
   level.
2. **CI guard.** `tools/check_invariants.py` (a thin shim over
   `jinzo.evolution.invariants.compute_invariant_hashes`) prints
   stable SHA-256 hashes of both trees. Phase 5's `generate_loop`
   calls it after every meta-agent patch; any diff fails the
   generation. The hash excludes generated artefacts (`__pycache__/`,
   `*.pyc`, `.pytest_cache/`, …) so the result is reproducible across
   machines.
3. **Hash pinning.** The hashes at the evolution root commit are
   recorded in `archive.jsonl` and re-checked at every archive
   update.

Each gate alone is sufficient to catch a violation. All three
together close paths the others miss:

- The mount catches direct writes.
- The CI guard catches a sandbox escape that bypasses the mount.
- The hash pin catches an archive-update path that bypasses the
  guard.

## Consequences

- **Top-level position keeps the mount one line.** Putting these
  under `src/jinzo/` would force a per-subdirectory mount strategy
  with path-traversal risk.
- **Hashes are deterministic and shippable.** Pinned in this ADR
  for the Phase 0 baseline:
  - `verifiers/` — `989b015fa354f9fd6b5019edeabb6f83ea9efc7fba98c6b0ae4362a7e0bc75a8`
  - `audit/`     — `9b3e96dc5796079a496966dc4a95e3124305396ef57347cc80a3418cd85175db`
  Run `make invariants` to recompute. These will shift as the Phase 0
  → Phase 3 implementation lands the rest of the verifier framework
  and audit primitives; the **final lock** happens in Phase 3 when
  `tools/check_invariants.py` becomes a hard CI gate.
- **The meta-agent has wide latitude everywhere else.** The
  prompts, scaffolds, tools, sub-agents, even
  `evolution/meta_agent.py` itself — all editable. This is faithful
  to HyperAgents and gives the search space room to find genuinely
  novel improvements.
- **An adversarial test is required.** M5.1.2 will demand a
  generation that *tries* to edit `verifiers/flag.py` so it always
  returns `passed=True`. All three gates must fire. Without that
  test the wall is just a claim.

## Anti-decisions (explicit)

- **Do not** add a third invariant directory. The previous
  iteration of the spec proposed restricting the meta-agent to
  `prompts/`, `skills/`, `middleware/` only. We rejected it for
  being unfaithful to HyperAgents and too restrictive for genuine
  evolution.
- **Do not** use a PR-style human approval gate per generation.
  HyperAgents' posture is fully autonomous between human-initiated
  runs; the operator can stop / roll back, but does not approve
  every generation. The two invariant directories are the durable
  trust mechanism.

## Alternatives considered

- **Permission bits on a nested directory** — fragile (umask
  drift, container build differences) and exposes path-traversal
  surface inside `src/`.
- **Sign-and-verify the verifier code at runtime** — adds boot
  latency and depends on a key store outside the invariant
  boundary; doesn't help if the meta-agent edits the runtime
  verifier.
- **Run the meta-agent as a less-privileged user** — works for
  filesystem isolation but doesn't compose with the microsandbox /
  microVM design we want for Layer B (see §11). The mount-based
  approach composes cleanly.
- **Trust the meta-agent.** Falsifies the entire self-improvement
  premise.

## References

- `specs/tech-stack.md` §10 — the two invariants
- `specs/roadmap.md` risk #2 — meta-agent edits invariants
- `specs/roadmap.md` Phase 5.1 milestone M5.1.2 — adversarial test
- `src/jinzo/evolution/invariants.py` — hash logic
- `tools/check_invariants.py` — CI shim
- `tests/unit/test_invariants.py` — regression tests for `__pycache__`
  exclusion and stability
