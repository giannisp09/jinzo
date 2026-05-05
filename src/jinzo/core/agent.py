"""Main agent loop — Phase 0 minimum (no tools yet).

A "dumb loop" per Anthropic's framing: assemble prompt → call model →
emit observations → finalize. Phase 0 does not yet dispatch tools;
Phase 1 (tech-stack.md §3, §6) adds the tool-call round and sandbox
dispatch, slotting into the same control flow without changing the
audit/trajectory contract this module establishes.

A run produces three durable artefacts under ``runs_root/<trajectory_id>/``::

    audit/log.jsonl         hash-chained audit trail (RFC 6962 leaf hash + Ed25519)
    audit/blobs/<sha>       content-addressed payloads
    trajectory/steps.jsonl  every loop step (crash-recovery)
    trajectory/trajectory.jsonl  the canonical jinzo.trajectory.v1 record

The :class:`AuditWindow` embedded in the trajectory binds it to the
exact range of audit entries produced by this run.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from audit.log import AuditLog
from jinzo.core.trajectory import (
    AgentMeta,
    AuditWindow,
    Step,
    StepTokens,
    TaskMeta,
    TrajectoryWriter,
    make_trajectory_id,
)
from jinzo.observability import bind_run_context, clear_run_context, get_tracer

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from jinzo.llm.client import Client, Usage

SCAFFOLD_VERSION = "jinzo.harness.v0"
DEFAULT_SIGNER_ID = "spiffe://jinzo.local/agent/local"
DEFAULT_LOG_ID = "jinzo-audit-local"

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
    """The result of one :meth:`Agent.run` invocation."""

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


class Agent:
    """The Phase-0 harness loop.

    Construction is cheap. One :class:`Agent` per process is the
    expected pattern; :meth:`run` is fully self-contained and can be
    called repeatedly from the CLI / a test / a future server.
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

    async def run(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        task_id: str = "cli.adhoc",
        task_type: str = "chat",
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> RunResult:
        """One model turn with full audit + trajectory provenance."""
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
                span.set_attribute("jinzo.outcome", outcome)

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
            )
        finally:
            clear_run_context()


__all__ = [
    "DEFAULT_LOG_ID",
    "DEFAULT_SIGNER_ID",
    "SCAFFOLD_VERSION",
    "Agent",
    "RunResult",
    "default_runs_root",
]
