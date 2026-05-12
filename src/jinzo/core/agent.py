"""Main agent loop — Phase 0 single-turn + Phase 1 multi-turn.

A "dumb loop" per Anthropic's framing: assemble prompt → call model →
parse output → execute tool calls in sandbox → append observations →
repeat until ``stop`` condition.

Phase 0 (:meth:`Agent.run`) ships a single-turn shape with no tools —
it is what ``jinzo run "say hi"`` exercises.

Phase 1 (:meth:`Agent.run_with_skill`, M1.7) adds multi-turn tool
dispatch driven by a loaded :class:`~jinzo.skills.loader.Skill`. The
skill's body becomes the system prompt; the registered tools (``bash``
+ ``submit_report`` for M1.7's recon-broad) drive sandbox-mediated
work; the model ends the run by calling ``submit_report`` with a typed
:class:`~jinzo.skills.recon.ReconReport`. The audit chain captures
every model turn and tool call; ``trace replay --verify`` re-derives
each tool's ``output_hash`` from the recorded blobs.

A run produces three durable artefacts under ``runs_root/<trajectory_id>/``::

    audit/log.jsonl         hash-chained audit trail (RFC 6962 leaf hash + Ed25519)
    audit/blobs/<sha>       content-addressed payloads
    trajectory/steps.jsonl  every loop step (crash-recovery)
    trajectory/trajectory.jsonl  the canonical jinzo.trajectory.v1 record

The :class:`AuditWindow` embedded in the trajectory binds it to the
exact range of audit entries produced by this run.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import ValidationError

from audit.log import AuditLog
from jinzo.core.budget import Budget, BudgetExceeded, BudgetSnapshot
from jinzo.core.trajectory import (
    AgentMeta,
    AuditWindow,
    Step,
    StepTokens,
    TaskMeta,
    TrajectoryWriter,
    make_trajectory_id,
)
from jinzo.llm.client import Usage  # runtime import — _LoopOutcome carries it
from jinzo.observability import bind_run_context, clear_run_context, get_tracer
from jinzo.sandbox.base import ScopeViolation
from jinzo.tools.base import (
    ToolCallContext,
    ToolDispatchError,
    ToolError,
    ToolValidationError,
)
from jinzo.tools.submit_report import SubmitReportInput, SubmitReportTool

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from jinzo.llm.client import Client, CompletionResult, ToolCall
    from jinzo.sandbox.base import Sandbox
    from jinzo.skills.loader import Skill
    from jinzo.tools.registry import ToolRegistry

SCAFFOLD_VERSION = "jinzo.harness.v0"
DEFAULT_SIGNER_ID = "spiffe://jinzo.local/agent/local"
DEFAULT_LOG_ID = "jinzo-audit-local"

DEFAULT_MAX_ITERATIONS = 20
"""Hard ceiling on multi-turn iterations independent of any budget cap.

The budget covers cost-shaped axes (tokens, dollars, wall-clock, tool
calls); ``max_iterations`` covers the loop-shape axis specifically so a
model that emits a no-op tool call every turn cannot infinite-loop
inside one budget cycle. M1.7 needs roughly 4-6 turns; 20 leaves slack
without inviting drift."""

_log = structlog.get_logger("jinzo.agent")
_tracer = get_tracer("jinzo.agent")


def default_runs_root() -> Path:
    """``~/.jinzo/runs`` per tech-stack.md §8."""
    return Path.home() / ".jinzo" / "runs"


def _resolve_policy_version() -> str:
    """``git:<sha12>`` if the CWD is a git repo, else ``"untracked"``."""
    git = shutil.which("git")
    if git is None:
        return "untracked"
    try:
        proc = subprocess.run(
            [git, "rev-parse", "--short=12", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return "untracked"
    return f"git:{proc.stdout.strip()}"


@dataclass
class RunResult:
    """The result of one :meth:`Agent.run` (or :meth:`run_with_skill`) invocation."""

    trajectory_id: str
    run_dir: Path
    content: str
    finish_reason: str | None
    usage: Usage
    audit_head: str
    audit_first_seq: int
    audit_last_seq: int
    cost_usd: float | None
    latency_ms: int
    model: str
    outcome: str
    budget: BudgetSnapshot | None = None
    """Budget accumulators at finalisation. ``None`` when the caller
    did not pass a :class:`Budget` to :meth:`Agent.run`."""
    termination_reason: str = "stop"
    outcome_kind: str | None = None
    """Routing tag for ``outcome_details`` (e.g. ``recon_report``).
    ``None`` for single-turn runs that produced no structured outcome."""
    outcome_details: dict[str, Any] | None = None
    """Skill-specific structured outcome, e.g. a serialised
    :class:`~jinzo.skills.recon.ReconReport` dict."""
    iterations: int = 1
    """Number of model turns executed. ``1`` for single-turn runs;
    ``≥1`` for multi-turn skill runs."""


class Agent:
    """The Phase-0/Phase-1 harness loop.

    Construction is cheap. One :class:`Agent` per process is the
    expected pattern; :meth:`run` and :meth:`run_with_skill` are fully
    self-contained and can be called repeatedly from the CLI / a test /
    a future server.
    """

    def __init__(
        self,
        client: Client,
        *,
        runs_root: Path | None = None,
        signing_key: Ed25519PrivateKey | None = None,
        signer_id: str = DEFAULT_SIGNER_ID,
        log_id: str = DEFAULT_LOG_ID,
        evolution_generation: int = 0,
    ) -> None:
        self._client = client
        self._runs_root = runs_root or default_runs_root()
        self._signing_key = signing_key or AuditLog.generate_signing_key()
        self._signer_id = signer_id
        self._log_id = log_id
        self._evolution_generation = evolution_generation

    @property
    def runs_root(self) -> Path:
        return self._runs_root

    # ─── Phase-0 single-turn ─────────────────────────────────────────

    async def run(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        task_id: str = "cli.adhoc",
        task_type: str = "chat",
        max_tokens: int | None = None,
        temperature: float | None = None,
        budget: Budget | None = None,
        history: Sequence[Mapping[str, Any]] | None = None,
    ) -> RunResult:
        """One model turn with full audit + trajectory provenance.

        ``budget`` is optional in M1.3 because the loop is still
        single-turn — there is no second model call to prevent. When
        passed, the agent records the model usage into it; if a cap
        was already over the line at construction time, or the
        recorded usage trips a cap, the agent finalises the
        trajectory with ``termination_reason="budget_exceeded"`` and
        the failed axis bound on the result.

        ``history``, when supplied, is prepended to the user prompt as
        prior conversational turns (after any ``system_prompt``). It
        lets a REPL feed transcript context into a single-turn call
        without changing the trajectory model — the chain still records
        only this turn, and the prior messages are visible in the
        ``model.request`` audit entry.
        """
        trajectory_id = make_trajectory_id()
        run_dir = self._runs_root / trajectory_id
        audit_dir = run_dir / "audit"
        traj_dir = run_dir / "trajectory"

        audit = AuditLog(audit_dir, self._signing_key, self._signer_id)
        first_seq = audit.length

        agent_meta = AgentMeta(
            agent_id=self._signer_id,
            model=self._client.model,
            scaffold=SCAFFOLD_VERSION,
            policy_version=_resolve_policy_version(),
            evolution_generation=self._evolution_generation,
        )
        task_meta = TaskMeta(task_id=task_id, task_type=task_type)
        writer = TrajectoryWriter(
            traj_dir, task_meta, agent_meta, trajectory_id=trajectory_id
        )

        bind_run_context(
            trajectory_id=trajectory_id,
            model=agent_meta.model,
            task_id=task_id,
        )
        _log.info("session.start", scaffold=agent_meta.scaffold)
        try:
            with _tracer.start_as_current_span("jinzo.agent.run") as span:
                span.set_attribute("jinzo.trajectory_id", trajectory_id)
                span.set_attribute("jinzo.task.id", task_id)
                span.set_attribute("jinzo.task.type", task_type)
                span.set_attribute("gen_ai.operation.name", "chat")
                span.set_attribute("gen_ai.request.model", agent_meta.model)

                # Session start (audit only — not a trajectory step).
                await audit.append(
                    "session.start",
                    {
                        "trajectory_id": trajectory_id,
                        "agent_id": agent_meta.agent_id,
                        "model": agent_meta.model,
                        "scaffold": agent_meta.scaffold,
                        "policy_version": agent_meta.policy_version,
                        "task_id": task_id,
                        "task_type": task_type,
                        "scaffold_version": SCAFFOLD_VERSION,
                    },
                )

                # User prompt.
                await audit.append("user.prompt.submit", {"prompt": prompt})

                # Build messages.
                messages: list[dict[str, Any]] = []
                if system_prompt:
                    messages.append({"role": "system", "content": system_prompt})
                if history:
                    messages.extend(dict(m) for m in history)
                messages.append({"role": "user", "content": prompt})

                # Model request.
                request_entry = await audit.append(
                    "model.request",
                    {
                        "model": agent_meta.model,
                        "messages": messages,
                        "max_tokens": max_tokens,
                        "temperature": temperature,
                    },
                )

                # Call. Time it.
                t0 = time.perf_counter()
                result = await self._client.complete(
                    messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                latency_ms = int((time.perf_counter() - t0) * 1000)

                # Annotate the span with response semconv.
                span.set_attribute("gen_ai.response.model", result.model)
                span.set_attribute(
                    "gen_ai.usage.input_tokens", result.usage.prompt_tokens
                )
                span.set_attribute(
                    "gen_ai.usage.output_tokens", result.usage.completion_tokens
                )
                if result.finish_reason:
                    span.set_attribute(
                        "gen_ai.response.finish_reasons", [result.finish_reason]
                    )
                if result.response_id:
                    span.set_attribute("gen_ai.response.id", result.response_id)

                # Model response.
                response_entry = await audit.append(
                    "model.response",
                    {
                        "content": result.content,
                        "finish_reason": result.finish_reason,
                        "tool_calls": [tc.model_dump() for tc in result.tool_calls],
                        "usage": result.usage.model_dump(),
                        "model": result.model,
                        "response_id": result.response_id,
                        "cost_usd": result.cost_usd,
                        "latency_ms": latency_ms,
                    },
                )

                # Trajectory step linked to the audit entry.
                step = Step(
                    step_id=writer.next_step_id,
                    kind="model_generation",
                    attrs={
                        "gen_ai.operation.name": "chat",
                        "gen_ai.request.model": agent_meta.model,
                        "gen_ai.response.model": result.model,
                        "gen_ai.response.finish_reasons": (
                            [result.finish_reason] if result.finish_reason else []
                        ),
                        "gen_ai.response.id": result.response_id,
                        "gen_ai.usage.input_tokens": result.usage.prompt_tokens,
                        "gen_ai.usage.output_tokens": result.usage.completion_tokens,
                    },
                    input_hash=request_entry.payload_hash,
                    output_hash=response_entry.payload_hash,
                    tokens=StepTokens(
                        prompt=result.usage.prompt_tokens,
                        completion=result.usage.completion_tokens,
                    ),
                    latency_ms=latency_ms,
                    audit_seq=response_entry.seq,
                    audit_entry_hash=response_entry.entry_hash,
                )
                await writer.add_step(step)

                # Outcome.
                outcome = "success" if result.content.strip() else "empty"
                termination_reason = result.finish_reason or "stop"

                # Budget bookkeeping. Catching here (rather than
                # letting BudgetExceeded escape) keeps trajectory
                # finalisation deterministic — the run becomes a
                # clean ``budget_exceeded`` outcome instead of an
                # uncaught exception.
                budget_axis: str | None = None
                if budget is not None:
                    try:
                        budget.record_model_call(
                            prompt_tokens=result.usage.prompt_tokens,
                            completion_tokens=result.usage.completion_tokens,
                            cost_usd=result.cost_usd,
                        )
                    except BudgetExceeded as exc:
                        budget_axis = exc.axis
                        outcome = "budget_exceeded"
                        termination_reason = "budget_exceeded"
                        await audit.append(
                            "budget.exceeded",
                            {
                                "axis": exc.axis,
                                "used": exc.used,
                                "limit": exc.limit,
                            },
                        )

                span.set_attribute("jinzo.outcome", outcome)
                if budget_axis:
                    span.set_attribute("jinzo.budget.exceeded_axis", budget_axis)

                end_entry = await audit.append(
                    "session.end",
                    {
                        "trajectory_id": trajectory_id,
                        "outcome": outcome,
                        "termination_reason": termination_reason,
                    },
                )

                audit_window = AuditWindow(
                    log_id=self._log_id,
                    first_seq=first_seq,
                    last_seq=end_entry.seq,
                )

                await writer.finalize(
                    outcome=outcome,
                    termination_reason=termination_reason,
                    audit=audit_window,
                )

            _log.info(
                "session.end",
                outcome=outcome,
                latency_ms=latency_ms,
                input_tokens=result.usage.prompt_tokens,
                output_tokens=result.usage.completion_tokens,
                budget_exceeded_axis=budget_axis,
            )

            return RunResult(
                trajectory_id=trajectory_id,
                run_dir=run_dir,
                content=result.content,
                finish_reason=result.finish_reason,
                usage=result.usage,
                audit_head=audit.head,
                audit_first_seq=first_seq,
                audit_last_seq=end_entry.seq,
                cost_usd=result.cost_usd,
                latency_ms=latency_ms,
                model=result.model or agent_meta.model,
                outcome=outcome,
                budget=budget.snapshot() if budget is not None else None,
                termination_reason=termination_reason,
            )
        finally:
            clear_run_context()

    # ─── Phase-1 multi-turn (M1.7) ──────────────────────────────────

    async def run_with_skill(
        self,
        prompt: str,
        *,
        skill: Skill,
        sandbox: Sandbox,
        tool_registry: ToolRegistry,
        task_id: str = "cli.adhoc",
        task_type: str = "recon",
        max_tokens: int | None = None,
        temperature: float | None = None,
        budget: Budget | None = None,
        max_iterations: int = DEFAULT_MAX_ITERATIONS,
        proxy_url: str | None = None,
    ) -> RunResult:
        """Multi-turn tool-dispatch loop driven by a loaded skill.

        The skill's body is injected as the system prompt; the
        registered tools (the agent does not own a registry — the
        caller hands one in restricted to the skill's allowed
        surface) are exposed to the model via ``tool_call_round``;
        each tool call is dispatched against ``sandbox`` and audited
        on a hash-chained trail.

        Termination conditions, in evaluation order:

        1. **submit_report called.** The model has produced its final
           structured report. ``outcome_details`` is set to the
           validated report dict, ``outcome_kind`` to the tool's
           returned routing tag.
        2. **Budget exceeded.** Any axis (steps, cost, tokens, tool
           calls, wall clock) trips its cap. Trajectory finalises with
           ``termination_reason="budget_exceeded"``.
        3. **Max iterations.** The hard ceiling on loop turns
           independent of budget — protects against pathological
           no-op tool-call loops. Trajectory finalises with
           ``termination_reason="max_iterations"``.
        4. **Empty tool calls.** The model produced a normal
           completion with no tool calls — interpreted as the model
           electing not to continue. Trajectory finalises with
           ``termination_reason="stop"``.

        Tool dispatch errors (validation, scope violation, sandbox
        failure) do *not* terminate the loop — they are audited
        cleanly and the failure message is returned to the model so
        it can recover. A separate ``max_iterations`` cap covers the
        edge case of the model not converging.
        """
        trajectory_id = make_trajectory_id()
        run_dir = self._runs_root / trajectory_id
        audit_dir = run_dir / "audit"
        traj_dir = run_dir / "trajectory"

        audit = AuditLog(audit_dir, self._signing_key, self._signer_id)
        first_seq = audit.length

        agent_meta = AgentMeta(
            agent_id=self._signer_id,
            model=self._client.model,
            scaffold=SCAFFOLD_VERSION,
            policy_version=_resolve_policy_version(),
            evolution_generation=self._evolution_generation,
        )
        task_meta = TaskMeta(task_id=task_id, task_type=task_type)
        writer = TrajectoryWriter(
            traj_dir, task_meta, agent_meta, trajectory_id=trajectory_id
        )

        # Effective budget: the agent owns one even if the caller
        # didn't pass one. Multi-turn loops without a budget would be
        # a footgun — the agent_loop ceiling on iterations is not the
        # same as a token/cost cap.
        eff_budget = budget if budget is not None else Budget()

        bind_run_context(
            trajectory_id=trajectory_id,
            model=agent_meta.model,
            task_id=task_id,
        )
        _log.info(
            "session.start",
            scaffold=agent_meta.scaffold,
            skill=skill.frontmatter.name,
        )

        # Build initial messages: system = skill body, user = prompt.
        system_text = _build_system_prompt(skill)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_text},
            {"role": "user", "content": prompt},
        ]

        tool_schemas = tool_registry.to_llm_schema()

        try:
            with _tracer.start_as_current_span("jinzo.agent.run_with_skill") as span:
                span.set_attribute("jinzo.trajectory_id", trajectory_id)
                span.set_attribute("jinzo.task.id", task_id)
                span.set_attribute("jinzo.task.type", task_type)
                span.set_attribute("jinzo.skill", skill.frontmatter.name)
                span.set_attribute("gen_ai.operation.name", "chat")
                span.set_attribute("gen_ai.request.model", agent_meta.model)

                await audit.append(
                    "session.start",
                    {
                        "trajectory_id": trajectory_id,
                        "agent_id": agent_meta.agent_id,
                        "model": agent_meta.model,
                        "scaffold": agent_meta.scaffold,
                        "policy_version": agent_meta.policy_version,
                        "task_id": task_id,
                        "task_type": task_type,
                        "scaffold_version": SCAFFOLD_VERSION,
                        "skill": skill.frontmatter.name,
                        "skill_path": str(skill.path),
                        "tools": list(tool_registry.names()),
                    },
                )
                await audit.append("user.prompt.submit", {"prompt": prompt})

                state = _LoopState(
                    audit=audit,
                    writer=writer,
                    sandbox=sandbox,
                    tool_registry=tool_registry,
                    proxy_url=proxy_url,
                    budget=eff_budget,
                    agent_meta=agent_meta,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    max_iterations=max_iterations,
                    client=self._client,
                )

                outcome_state = await state.drive(messages, tool_schemas)

                span.set_attribute("jinzo.outcome", outcome_state.outcome)
                span.set_attribute("jinzo.iterations", outcome_state.iterations)
                if outcome_state.budget_axis:
                    span.set_attribute(
                        "jinzo.budget.exceeded_axis", outcome_state.budget_axis
                    )

                end_entry = await audit.append(
                    "session.end",
                    {
                        "trajectory_id": trajectory_id,
                        "outcome": outcome_state.outcome,
                        "termination_reason": outcome_state.termination_reason,
                        "iterations": outcome_state.iterations,
                    },
                )

                audit_window = AuditWindow(
                    log_id=self._log_id,
                    first_seq=first_seq,
                    last_seq=end_entry.seq,
                )

                await writer.finalize(
                    outcome=outcome_state.outcome,
                    termination_reason=outcome_state.termination_reason,
                    audit=audit_window,
                    outcome_kind=outcome_state.outcome_kind,
                    outcome_details=outcome_state.outcome_details,
                )

            _log.info(
                "session.end",
                outcome=outcome_state.outcome,
                iterations=outcome_state.iterations,
                input_tokens=outcome_state.usage.prompt_tokens,
                output_tokens=outcome_state.usage.completion_tokens,
                budget_exceeded_axis=outcome_state.budget_axis,
                outcome_kind=outcome_state.outcome_kind,
            )

            return RunResult(
                trajectory_id=trajectory_id,
                run_dir=run_dir,
                content=outcome_state.last_content,
                finish_reason=outcome_state.last_finish_reason,
                usage=outcome_state.usage,
                audit_head=audit.head,
                audit_first_seq=first_seq,
                audit_last_seq=end_entry.seq,
                cost_usd=outcome_state.cost_usd,
                latency_ms=outcome_state.total_latency_ms,
                model=outcome_state.last_model or agent_meta.model,
                outcome=outcome_state.outcome,
                budget=eff_budget.snapshot(),
                termination_reason=outcome_state.termination_reason,
                outcome_kind=outcome_state.outcome_kind,
                outcome_details=outcome_state.outcome_details,
                iterations=outcome_state.iterations,
            )
        finally:
            clear_run_context()


# ─── Multi-turn loop driver ─────────────────────────────────────────


@dataclass
class _LoopOutcome:
    """Carrier for the post-loop state the agent needs to finalise."""

    outcome: str = "success"
    termination_reason: str = "stop"
    iterations: int = 0
    budget_axis: str | None = None
    outcome_kind: str | None = None
    outcome_details: dict[str, Any] | None = None
    last_content: str = ""
    last_finish_reason: str | None = None
    last_model: str = ""
    usage: Usage = field(default_factory=Usage)
    cost_usd: float | None = None
    total_latency_ms: int = 0


@dataclass
class _LoopState:
    """Per-run mutable state for the multi-turn driver.

    Held as a dataclass rather than a long parameter list so the
    helper methods stay readable and the audit/budget plumbing
    threads through one object instead of N positional args."""

    audit: AuditLog
    writer: TrajectoryWriter
    sandbox: Sandbox
    tool_registry: ToolRegistry
    proxy_url: str | None
    budget: Budget
    agent_meta: AgentMeta
    max_tokens: int | None
    temperature: float | None
    max_iterations: int
    client: Client

    async def drive(
        self,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]],
    ) -> _LoopOutcome:
        out = _LoopOutcome()

        for iteration in range(self.max_iterations):
            out.iterations = iteration + 1

            # Pre-step budget check — raises if we are out of step
            # budget *before* the next model turn lands. Catching here
            # keeps trajectory finalisation clean.
            try:
                self.budget.step()
            except BudgetExceeded as exc:
                await self._emit_budget_exceeded(exc)
                out.outcome = "budget_exceeded"
                out.termination_reason = "budget_exceeded"
                out.budget_axis = exc.axis
                return out

            result = await self._one_model_turn(messages, tool_schemas, out)
            out.last_content = result.content
            out.last_finish_reason = result.finish_reason
            out.last_model = result.model

            # Append the assistant's turn to messages so the model sees
            # its own prior output on the next iteration. Tool calls go
            # through verbatim — providers expect the same shape they
            # emitted to be echoed back when we ship the tool results.
            messages.append(_assistant_message_from_result(result))

            # Charge the budget for the model turn. Catch here so we
            # finalise cleanly rather than letting BudgetExceeded
            # escape mid-loop.
            try:
                self.budget.record_model_call(
                    prompt_tokens=result.usage.prompt_tokens,
                    completion_tokens=result.usage.completion_tokens,
                    cost_usd=result.cost_usd,
                )
            except BudgetExceeded as exc:
                await self._emit_budget_exceeded(exc)
                out.outcome = "budget_exceeded"
                out.termination_reason = "budget_exceeded"
                out.budget_axis = exc.axis
                return out

            if not result.tool_calls:
                # The model finished naturally — no tool to dispatch.
                out.outcome = "success" if result.content.strip() else "empty"
                out.termination_reason = result.finish_reason or "stop"
                return out

            # Dispatch every tool call, in order. ``submit_report``
            # short-circuits the rest.
            terminate, budget_axis = await self._dispatch_tool_calls(
                result.tool_calls, messages, out
            )
            if budget_axis is not None:
                out.outcome = "budget_exceeded"
                out.termination_reason = "budget_exceeded"
                out.budget_axis = budget_axis
                return out
            if terminate:
                out.outcome = "success"
                out.termination_reason = "submitted_report"
                return out

        # Fell off the end of max_iterations.
        out.outcome = "incomplete"
        out.termination_reason = "max_iterations"
        return out

    # ── One model turn ───────────────────────────────────────────────

    async def _one_model_turn(
        self,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]],
        out: _LoopOutcome,
    ) -> CompletionResult:
        request_entry = await self.audit.append(
            "model.request",
            {
                "model": self.agent_meta.model,
                "messages": messages,
                "tools": tool_schemas,
                "max_tokens": self.max_tokens,
                "temperature": self.temperature,
            },
        )
        t0 = time.perf_counter()
        result = await self.client.tool_call_round(
            messages,
            tools=tool_schemas,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
        )
        latency_ms = int((time.perf_counter() - t0) * 1000)

        response_entry = await self.audit.append(
            "model.response",
            {
                "content": result.content,
                "finish_reason": result.finish_reason,
                "tool_calls": [tc.model_dump() for tc in result.tool_calls],
                "usage": result.usage.model_dump(),
                "model": result.model,
                "response_id": result.response_id,
                "cost_usd": result.cost_usd,
                "latency_ms": latency_ms,
            },
        )
        await self.writer.add_step(
            Step(
                step_id=self.writer.next_step_id,
                kind="model_generation",
                attrs={
                    "gen_ai.operation.name": "chat",
                    "gen_ai.request.model": self.agent_meta.model,
                    "gen_ai.response.model": result.model,
                    "gen_ai.response.finish_reasons": (
                        [result.finish_reason] if result.finish_reason else []
                    ),
                    "gen_ai.response.id": result.response_id,
                    "gen_ai.usage.input_tokens": result.usage.prompt_tokens,
                    "gen_ai.usage.output_tokens": result.usage.completion_tokens,
                    "jinzo.iteration": out.iterations,
                },
                input_hash=request_entry.payload_hash,
                output_hash=response_entry.payload_hash,
                tokens=StepTokens(
                    prompt=result.usage.prompt_tokens,
                    completion=result.usage.completion_tokens,
                ),
                latency_ms=latency_ms,
                audit_seq=response_entry.seq,
                audit_entry_hash=response_entry.entry_hash,
            )
        )

        # Roll up usage / cost across iterations so the RunResult
        # reflects the whole run, not just the last turn.
        out.usage = out.usage.model_copy(
            update={
                "prompt_tokens": out.usage.prompt_tokens + result.usage.prompt_tokens,
                "completion_tokens": (
                    out.usage.completion_tokens + result.usage.completion_tokens
                ),
                "total_tokens": out.usage.total_tokens + result.usage.total_tokens,
            }
        )
        if result.cost_usd is not None:
            out.cost_usd = (out.cost_usd or 0.0) + result.cost_usd
        out.total_latency_ms += latency_ms
        return result

    # ── Tool dispatch ───────────────────────────────────────────────

    async def _dispatch_tool_calls(
        self,
        tool_calls: list[ToolCall],
        messages: list[dict[str, Any]],
        out: _LoopOutcome,
    ) -> tuple[bool, str | None]:
        """Dispatch each call sequentially. Returns ``(terminate,
        budget_axis)`` — ``terminate`` is ``True`` after a successful
        ``submit_report``; ``budget_axis`` is non-None iff the budget
        tripped during a tool call."""
        terminate = False
        for tc in tool_calls:
            request_entry = await self.audit.append(
                "tool.call.request",
                {
                    "tool": tc.name,
                    "tool_call_id": tc.id,
                    "arguments": tc.arguments,
                    "arguments_raw": tc.arguments_raw,
                },
            )

            try:
                tool = self.tool_registry.get(tc.name)
            except ToolValidationError as exc:
                await self._emit_tool_refused(tc, str(exc), reason="unknown_tool")
                messages.append(_tool_error_message(tc, f"unknown tool: {exc}"))
                continue

            try:
                inp = tool.spec.input_model.model_validate(tc.arguments)
            except ValidationError as exc:
                await self._emit_tool_refused(
                    tc, _summarise_validation_error(exc), reason="invalid_arguments"
                )
                messages.append(
                    _tool_error_message(tc, f"invalid arguments: {exc}")
                )
                continue

            ctx = ToolCallContext(
                sandbox=self.sandbox,
                budget=self.budget,
                audit_step_id=self.writer.next_step_id,
                proxy_url=self.proxy_url,
            )

            try:
                tool_out = await tool.run(inp, ctx)
            except ScopeViolation as exc:
                await self._emit_tool_refused(tc, str(exc), reason="scope_violation")
                messages.append(_tool_error_message(tc, f"scope violation: {exc}"))
                continue
            except BudgetExceeded as exc:
                await self._emit_budget_exceeded(exc)
                return False, exc.axis
            except ToolDispatchError as exc:
                await self._emit_tool_error(tc, str(exc))
                messages.append(_tool_error_message(tc, f"dispatch error: {exc}"))
                continue
            except ToolError as exc:  # pragma: no cover - defensive catch-all
                await self._emit_tool_error(tc, str(exc))
                messages.append(_tool_error_message(tc, f"tool error: {exc}"))
                continue

            result_payload = tool_out.model_dump()
            result_entry = await self.audit.append(
                "tool.call.result",
                {
                    "tool": tc.name,
                    "tool_call_id": tc.id,
                    "output_hash": tool_out.output_hash,
                    "exit_code": tool_out.exit_code,
                    "duration_ms": tool_out.duration_ms,
                    "timed_out": tool_out.timed_out,
                    "result": result_payload,
                },
            )
            await self.writer.add_step(
                Step(
                    step_id=self.writer.next_step_id,
                    kind="tool_call",
                    attrs={
                        "gen_ai.tool.name": tc.name,
                        "gen_ai.tool.call.id": tc.id,
                        "jinzo.iteration": out.iterations,
                    },
                    input_hash=request_entry.payload_hash,
                    output_hash=tool_out.output_hash,
                    latency_ms=tool_out.duration_ms,
                    audit_seq=result_entry.seq,
                    audit_entry_hash=result_entry.entry_hash,
                )
            )
            messages.append(_tool_result_message(tc, result_payload))

            # ``submit_report`` is the run-terminating tool.
            if isinstance(inp, SubmitReportInput):
                out.outcome_kind = result_payload.get("outcome_kind") or None
                out.outcome_details = inp.report.model_dump(mode="json")
                terminate = True
                break

        return terminate, None

    # ── Audit emission helpers ──────────────────────────────────────

    async def _emit_tool_refused(
        self, tc: ToolCall, reason_text: str, *, reason: str
    ) -> None:
        await self.audit.append(
            "tool.call.refused",
            {
                "tool": tc.name,
                "tool_call_id": tc.id,
                "reason": reason,
                "message": reason_text,
            },
        )

    async def _emit_tool_error(self, tc: ToolCall, message: str) -> None:
        await self.audit.append(
            "tool.call.error",
            {
                "tool": tc.name,
                "tool_call_id": tc.id,
                "message": message,
            },
        )

    async def _emit_budget_exceeded(self, exc: BudgetExceeded) -> None:
        await self.audit.append(
            "budget.exceeded",
            {"axis": exc.axis, "used": exc.used, "limit": exc.limit},
        )


# ─── Message helpers ────────────────────────────────────────────────


def _build_system_prompt(skill: Skill) -> str:
    """Compose the system prompt from a loaded skill.

    The skill body is the operator-authored playbook; we prepend a
    short reminder that ``submit_report`` ends the run so the model
    knows when to stop emitting tool calls.
    """
    body = skill.load_body()
    preamble = (
        f"You are running the {skill.frontmatter.name!r} skill: "
        f"{skill.frontmatter.description}\n\n"
        "Use the available tools to carry out the skill's procedure. "
        "When you have collected enough information to fill the report, "
        "call the ``submit_report`` tool with the structured report — "
        "that ends the run.\n\n"
        "---\n"
    )
    return preamble + body


def _assistant_message_from_result(result: CompletionResult) -> dict[str, Any]:
    """Serialise a :class:`CompletionResult` back to OpenAI message shape.

    The provider expects the same wire shape it emitted to be present
    in the next request's ``messages`` array — content, role, and
    ``tool_calls`` (with their original IDs) all need to round-trip
    so the tool-result messages we append link back correctly.
    """
    msg: dict[str, Any] = {"role": "assistant", "content": result.content or ""}
    if result.tool_calls:
        msg["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.name, "arguments": tc.arguments_raw},
            }
            for tc in result.tool_calls
        ]
    return msg


def _tool_result_message(tc: ToolCall, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": tc.id,
        "content": json.dumps(payload, ensure_ascii=False, default=str),
    }


def _tool_error_message(tc: ToolCall, error: str) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": tc.id,
        "content": json.dumps({"error": error}, ensure_ascii=False),
    }


def _summarise_validation_error(exc: ValidationError) -> str:
    """Compact one-line error rendering for audit purposes — full
    details still live in the model's response message via
    :func:`_tool_error_message`."""
    errors = exc.errors(include_url=False)
    if not errors:
        return "validation failed"
    first = errors[0]
    loc = ".".join(str(p) for p in first.get("loc", ()))
    return f"{first.get('msg', 'invalid')} (at {loc})" if loc else first.get("msg", "invalid")


# Convenience re-export — callers building a registry from scratch use
# this to avoid juggling submit_report in three places.
DEFAULT_SUBMIT_REPORT_TOOL = SubmitReportTool


__all__ = [
    "DEFAULT_LOG_ID",
    "DEFAULT_MAX_ITERATIONS",
    "DEFAULT_SIGNER_ID",
    "DEFAULT_SUBMIT_REPORT_TOOL",
    "SCAFFOLD_VERSION",
    "Agent",
    "RunResult",
    "default_runs_root",
]
