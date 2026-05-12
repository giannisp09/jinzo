# ADR 0009 — Multi-turn agent loop with `submit_report` termination

- **Status:** Accepted
- **Date:** 2026-05-05
- **Phase:** 1 (M1.7)

## Context

Phase 0 shipped a single-turn `Agent.run` that calls a model, audits
the response, and finalises a trajectory. Phase 1's M1.7 done-when
escalates the surface: `jinzo run --skill recon-broad "enum lab.local"`
must drive the `bash` tool (subfinder → httpx → nmap) end-to-end
against a docker-compose lab target and produce a typed `ReconReport`
in the trajectory's `outcome_details`, with a fully chain-verified
audit trail.

That gap forces three coupled questions:

1. **How does the agent loop dispatch tools?** Phase 0 had no tool
   dispatch at all — the model returned text. Phase 1 needs the loop
   to round-trip multiple turns, dispatching each `tool_calls[]`
   against the registry, feeding tool results back into the next
   request, and stopping when the model signals it's done.

2. **How is the run-terminating structured outcome surfaced?** The
   trajectory schema until M1.7 had no `outcome_details` slot. The
   skill body must end with *something* that converts model output
   to a typed Pydantic record — and that conversion must inherit the
   anti-soliloquy hash binding every other tool already enforces
   (ADR 0006), or replay cannot detect a tampered outcome.

3. **What stops the loop?** Without `max_iterations` separate from
   the budget, a model that emits no-op tool calls every turn
   exhausts the run's budget (cost / tokens / wall clock) instead of
   terminating cleanly. Without a clean termination signal from the
   skill, the loop ends only when the model decides to stop — that's
   a soft contract.

## Decision

### 1. The loop lives in `Agent.run_with_skill`

A new method on `Agent`, distinct from the Phase-0 `run`. The
single-turn path stays as a no-skill fallback so existing behaviour
(``jinzo run "say hi"``) does not change. The multi-turn path is:

```text
loop until terminate:
    budget.step()                                # pre-step budget gate
    result = client.tool_call_round(messages, tools)
    audit "model.request", "model.response"
    add Step(kind="model_generation")
    messages.append(assistant_message_from(result))
    budget.record_model_call(result.usage)       # post-record budget gate

    if not result.tool_calls:
        terminate "stop"
    for tc in result.tool_calls:
        audit "tool.call.request"
        validate inputs against tool.spec.input_model
        on validation error: audit "tool.call.refused", append error message, continue
        run tool inside the engagement-scoped sandbox
        on ScopeViolation:    audit "tool.call.refused", continue
        on ToolDispatchError: audit "tool.call.error",   continue
        on BudgetExceeded:    audit "budget.exceeded",   terminate "budget_exceeded"
        audit "tool.call.result"
        add Step(kind="tool_call")
        messages.append(tool_result_message)
        if tc.name == "submit_report":           # the termination contract
            outcome_details = inp.report.model_dump()
            terminate "submitted_report"
```

The implementation lives in `_LoopState.drive` and `_dispatch_tool_calls`.
Sequential dispatch (not parallel) is deliberate for v1: parallel
fan-out lands in Phase 2 with `spawn_subagent`, where each branch
runs in its *own* sandbox. Inside one Layer-A sandbox, sequential
keeps the audit chain linear and the budget bookkeeping
unambiguous.

### 2. `submit_report` is the run-terminating tool

A new harness-level tool — `src/jinzo/tools/submit_report.py` —
takes a typed report (M1.7: `ReconReport`; later milestones extend
to a discriminated union). It satisfies the same four-part Tool
contract as `bash`:

* **Pydantic input (`SubmitReportInput`).** `extra="forbid"`,
  `frozen=True`, validated before dispatch like every other tool
  input. A malformed report is refused at the validator before it
  can enter the trajectory.
* **Pydantic output (`SubmitReportOutput`).** Carries
  `output_hash = sha256(report_canonical_json || "" || "0")` —
  the same `compute_output_hash` helper every sandbox-mediated
  tool uses. The hash is committed to the audit chain via the
  standard `tool.call.result` event; replay re-derives it from the
  recorded bytes and refuses any drift in `outcome_details`.
* **Sandbox-style dispatch.** The tool runs through
  `ToolRegistry.get(...).run(inp, ctx)` — same path as `bash`. It
  doesn't call `ctx.sandbox.exec` (no shell subprocess to run), but
  the dispatch path is the path; its `Step(kind="tool_call")` and
  audit events are byte-identical in shape to a bash call. Replay
  walks the chain without special-casing.
* **Anti-soliloquy guarantee.** The model cannot fabricate a report
  in free-form text and have it land in `outcome_details` — only a
  validated `submit_report` tool call sets that field, and only the
  validated input's `report.model_dump()` is what gets persisted.

When the loop sees a successful `submit_report` dispatch it
terminates with `termination_reason="submitted_report"` and
`outcome="success"`. Further tool calls in the same model turn are
not dispatched.

### 3. `outcome_kind` + `outcome_details` are typed sidecars on the trajectory

The `Trajectory` schema (`jinzo.trajectory.v1`) gains two new
optional fields:

* `outcome_kind: str | None` — routing tag (e.g. `"recon_report"`
  for an M1.7 `ReconReport`). Lets a consumer pick the right
  Pydantic model to deserialise back without crawling the audit log.
* `outcome_details: dict[str, Any] | None` — the serialised report,
  shape addressed by `outcome_kind`.

Both default to `None` so the legacy single-turn path is
schema-compatible. The schema's `extra="forbid"` posture stays —
adding fields is the version-bump path, dropping fields would be a
breaking change.

### 4. Termination conditions, in evaluation order

1. **`submit_report` dispatched.** `outcome="success"`,
   `termination_reason="submitted_report"`. The expected happy path.
2. **`BudgetExceeded` raised.** Either by `budget.step()` before a
   model turn, by `budget.record_model_call` after a turn, or by a
   tool's own `budget.record_tool_call`. The loop emits
   `budget.exceeded` to the audit chain and finalises with
   `termination_reason="budget_exceeded"` and `outcome=
   "budget_exceeded"`.
3. **`max_iterations` reached.** A separate hard ceiling
   (default 20) on loop turns, independent of budget. Catches the
   no-op-tool-call pathology where the model burns budget without
   converging. `termination_reason="max_iterations"`,
   `outcome="incomplete"`.
4. **Empty `tool_calls`.** The model produced a normal completion
   with no tool calls — the agent reads this as the model
   electing to stop. `termination_reason="stop"`,
   `outcome="success"`.

Tool *errors* (validation, scope, dispatch) **do not** terminate
the loop. They are audited cleanly (`tool.call.refused` /
`tool.call.error`) and the failure message is appended to the
conversation as a tool result so the model can recover. `BudgetExceeded`
is the one tool-side exception that *does* terminate, because the
budget cap is the non-recoverable termination signal by definition.

### 5. Audit shape

New event types this milestone adds to the chain:

| Event                  | Emitted when                                     |
|------------------------|--------------------------------------------------|
| `tool.call.request`    | Before validation, with raw `arguments` payload  |
| `tool.call.result`     | After successful dispatch, with `output_hash`    |
| `tool.call.refused`    | Validation failure, scope violation, unknown tool|
| `tool.call.error`      | Tool dispatched but raised `ToolDispatchError`   |

Event payloads carry the tool name, the model-emitted
`tool_call_id`, and structured reason / output. The hash chain is
linear; the payloads are content-addressed in `audit/blobs/`.
Phase 0's `model.request` / `model.response` / `session.start` /
`session.end` / `user.prompt.submit` events are unchanged and the
new run starts and ends with the same `session.*` markers as a
single-turn run — `audit.log.verify_chain` works without
modification.

## Compatibility

* **Single-turn `Agent.run` is unchanged.** All Phase-0 tests pass
  byte-identically; the legacy `jinzo run "..."` path is the
  fallback when `--skill` is not passed.
* **Trajectory schema is forward-compatible.** Two new optional
  fields with `None` defaults; old trajectory files round-trip
  through `parse_trajectory_dict` unchanged.
* **CLI surface is additive.** `jinzo run` gains
  `--skill <name> [--skills-root <dir>]`. Existing flags
  (`--model`, `--max-tokens`, `--api-base`, `--runs-root`) all
  apply to both paths.

## Consequences

* **Skills become first-class run drivers.** Loading a skill is now
  enough to drive a real engagement — the body becomes the system
  prompt, the frontmatter restricts the bash tool's binary
  allowlist, and the run terminates on a typed report. M1.8's
  `recon-narrow` will reuse the same loop with no harness changes.
* **Tool dispatch is uniform.** `bash`, `submit_report`, and any
  future Layer-A tool flow through the same `ToolRegistry.get(...).run(...)`
  call site. Adding a new tool is a registration line; the audit
  shape, anti-soliloquy hash, and replay verification are all free.
* **Replay re-derives `outcome_details`.** A future
  `trace replay --verify` (Phase 4 expansion) re-derives the
  `submit_report` `output_hash` from the recorded report bytes and
  refuses any tampering. The trajectory's `outcome_details` is
  cryptographically tied to the audit chain, not just dropped on
  disk next to it.
* **The budget axis grows naturally.** `record_tool_call` is now
  hot in addition to `record_model_call` — the existing `Budget`
  caps both axes without code changes.

## Anti-decisions (explicit)

- **Do not** parse the model's free-form text to extract a report.
  The whole point of `submit_report` is that the report bytes are
  validated by Pydantic and committed to the audit chain *before*
  they land in `outcome_details`. Free-form parsing reintroduces
  the soliloquy attack ADR 0006 was written to prevent.
- **Do not** make `submit_report` a special-cased side channel. It
  goes through the same registry, the same dispatch, the same
  audit shape as `bash`. The only special-case is the loop's
  termination check after dispatch — and that check is on the
  *type* of the validated input, not on the tool's name in a
  string-comparison sense.
- **Do not** parallelise tool calls in this milestone. The Layer-A
  sandbox can host concurrent `exec` calls (the protocol promises
  it), but linear dispatch keeps audit ordering and budget
  bookkeeping deterministic. Phase 2's `spawn_subagent` is the
  right place for parallel branches because each branch gets its
  *own* sandbox + audit segment.
- **Do not** terminate the loop on tool *errors*. A model that
  passes bad arguments to `bash` should see the validation error
  in the next turn's tool result and recover. The skill body
  documents the recovery contract; the harness's job is to surface
  the failure cleanly, not to short-circuit the run.
- **Do not** allow `submit_report` to return a partial report. The
  Pydantic validator enforces the schema before the tool runs;
  `target_scope` requires `min_length=1`, every nested record has
  its own constraints. A skill that wants a free-form notes channel
  uses the report's `notes` field, not a malformed report.
- **Do not** silently accept an unknown tool name. The dispatcher
  emits `tool.call.refused` with `reason="unknown_tool"` and feeds
  the error back to the model. A model that hallucinates a tool
  name learns about it in the next turn; the audit log records
  every attempt.

## Alternatives considered

- **Embed the structured outcome in `model.response.content`** as a
  JSON blob the agent parses out. Rejected: violates the
  anti-soliloquy contract (no sandbox-bound hash on free-form
  text), and ties the trajectory schema to a parsing convention
  rather than a typed contract. The `submit_report` tool gives us
  a canonical Pydantic model + `output_hash` with no parsing
  ambiguity.
- **Two methods: `Agent.run_chat` (single) and `Agent.run_skill`
  (multi)** that share no code. Rejected: the audit + trajectory
  setup is identical; only the loop body differs. The
  `_LoopState` driver is the natural extraction point and keeps
  the legacy single-turn path unchanged.
- **Per-call `ToolCallContext.outcome_sink`** that any tool can
  write to. Rejected: too generic. The run-terminating contract
  is specifically `submit_report`; making it a generic sink
  invites tool authors to reach for it for non-terminal results
  and the loop ends up with a polluted termination signal.
- **`max_iterations` derived from `Budget.max_steps`.** Rejected:
  conflates two distinct ceilings. The budget is cost-shaped (the
  operator pays for each turn); `max_iterations` is loop-shape
  (the harness refuses to wait forever). A skill that wants 50
  steps of budget but a 20-iteration loop ceiling is a legitimate
  configuration.
- **Skill-defined termination tools** (each skill names its own).
  Rejected for v1: every skill in scope through M1.8 ends with a
  structured report; one shared tool covers them. A future
  exploitation skill that ends with a `Finding` can either reuse
  `submit_report` with a `Finding`-typed report, or add a sibling
  `submit_finding` tool — that's a one-tool-per-shape decision we
  can defer until the second skill type ships.

## References

- `specs/mission.md` §6 — v1 success criteria (operator-grade audits)
- `specs/tech-stack.md` §6 — bash-first tool system, anti-soliloquy
- `specs/roadmap.md` §M1.7 — milestone done-when, lab target
- `specs/adr/0006-tool-wrapper-contract.md` — four-part Tool contract
- `specs/adr/0007-skill-format.md` — `allowed-tools`, `sandbox-profile`
- `src/jinzo/core/agent.py` — `Agent.run_with_skill`, `_LoopState`
- `src/jinzo/tools/submit_report.py` — `SubmitReportTool`,
  `RECON_REPORT_KIND`
- `src/jinzo/skills/recon.py` — `ReconReport`
- `skills/recon-broad/SKILL.md` — first concrete user
- `tests/unit/test_agent_multi_turn.py` — coverage of every
  termination path + tool error path
- `tests/unit/test_tool_submit_report.py` — input fuzz, hash binding
