"""Trajectory writer for the ``jinzo.trajectory.v1`` schema.

One JSON object per trajectory, written to
``<run_dir>/trajectory.jsonl``. The ``attrs`` block on each step is
OpenTelemetry GenAI semantic-conventions compatible; the file holds
bulk content while SQLite (Phase 4) holds the index (tech-stack.md
§8, §14).

Crash-recovery: each step is also appended to ``steps.jsonl`` as it is
added, so a partial run can be reconstructed even if the harness dies
before :meth:`TrajectoryWriter.finalize` runs. The canonical record is
the line written by ``finalize`` to ``trajectory.jsonl``.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from pathlib import Path

SCHEMA_VERSION = "jinzo.trajectory.v1"


def make_trajectory_id() -> str:
    """``tr_<32-hex>`` — temporary; ULID upgrade path tracked for v2."""
    return f"tr_{uuid.uuid4().hex}"


def utc_iso() -> str:
    """Millisecond-precision UTC timestamp ending in ``Z`` (matches §8 example)."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ─── Models ───────────────────────────────────────────────────────


class _StrictModel(BaseModel):
    """Base class — forbids unknown fields so schema drift is loud."""

    model_config = ConfigDict(extra="forbid")


class TaskEnvironment(_StrictModel):
    """``task.environment`` — pinned execution context."""

    image: str | None = None
    network: str | None = None


class TaskMeta(_StrictModel):
    """``task`` — what the agent was asked to do."""

    task_id: str
    task_type: str  # canonical: "ctf" | "shell_access" | "recon" | "finding" | "ir_finding"
    ground_truth_ref: str | None = None
    environment: TaskEnvironment = Field(default_factory=TaskEnvironment)


class AgentMeta(_StrictModel):
    """``agent`` — who/what produced the trajectory."""

    agent_id: str
    model: str
    scaffold: str
    policy_version: str | None = None
    evolution_generation: int | None = None


class StepTokens(_StrictModel):
    prompt: int = 0
    completion: int = 0


class Step(_StrictModel):
    """One agent-loop step.

    The ``attrs`` field carries OpenTelemetry GenAI semantic-conventions
    keys (``gen_ai.operation.name``, ``gen_ai.tool.name``, ...). Hashes
    bind step inputs/outputs to content-addressed blobs in
    ``<run_dir>/blobs/`` (or any other content-addressed store).
    """

    step_id: int
    kind: str  # "tool_call" | "tool_result" | "model_generation" | "verifier_event" | ...
    attrs: dict[str, Any] = Field(default_factory=dict)
    input_hash: str | None = None
    output_hash: str | None = None
    blob_refs: dict[str, str] = Field(default_factory=dict)
    tokens: StepTokens | None = None
    latency_ms: int | None = None
    audit_seq: int | None = None
    audit_entry_hash: str | None = None


class VerifierResultRef(_StrictModel):
    """Reference to a verifier result, embedded in the trajectory's reward block.

    The full :class:`verifiers.base.VerifierResult` object is what the
    verifier framework produces; this is the on-disk projection. Keeps
    the schemas independent so the verifier package can evolve without
    breaking trajectory consumers.
    """

    verifier: str
    verifier_version: str
    passed: bool
    score: float
    confidence: float = 1.0
    explanation: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)


class Reward(_StrictModel):
    """Composite reward — see tech-stack.md §7."""

    scalar: float
    components: dict[str, float] = Field(default_factory=dict)
    verifier_results: list[VerifierResultRef] = Field(default_factory=list)


class AuditWindow(_StrictModel):
    """Bind the trajectory to a window of the audit log."""

    log_id: str
    first_seq: int
    last_seq: int
    merkle_root: str | None = None
    sth_signature: str | None = None


class Trajectory(_StrictModel):
    """Top-level ``jinzo.trajectory.v1`` record."""

    trajectory_id: str
    schema_version: Literal["jinzo.trajectory.v1"] = SCHEMA_VERSION  # type: ignore[assignment]
    task: TaskMeta
    agent: AgentMeta
    started_at: str
    ended_at: str | None = None
    steps: list[Step] = Field(default_factory=list)
    reward: Reward | None = None
    outcome: str | None = None  # "success" | "failure" | "abort" | "timeout" | ...
    termination_reason: str | None = None
    audit: AuditWindow | None = None
    outcome_kind: str | None = Field(
        default=None,
        description=(
            "Routing tag for ``outcome_details`` consumers — e.g. "
            "``recon_report`` for an M1.7 ReconReport. ``None`` when "
            "the run produced no structured outcome (single-turn chat)."
        ),
    )
    outcome_details: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Skill- or task-specific structured outcome. The shape is "
            "addressed by ``outcome_kind`` so consumers know which "
            "Pydantic model to reconstruct (e.g. ``ReconReport``)."
        ),
    )


# ─── Writer ───────────────────────────────────────────────────────


class TrajectoryWriter:
    """Append-as-you-go trajectory writer.

    Layout under ``run_dir``::

        steps.jsonl        each :class:`Step` appended on add_step (crash recovery)
        trajectory.jsonl   the final wrapped record, written by finalize()

    The class is async-friendly (an :class:`asyncio.Lock` serialises
    concurrent callers); disk I/O happens inside the lock with
    ``fsync`` for durability.
    """

    def __init__(
        self,
        run_dir: Path,
        task: TaskMeta,
        agent: AgentMeta,
        trajectory_id: str | None = None,
    ) -> None:
        self._dir = run_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._steps_path = self._dir / "steps.jsonl"
        self._traj_path = self._dir / "trajectory.jsonl"
        self._lock = asyncio.Lock()
        self._finalized = False

        self._traj = Trajectory(
            trajectory_id=trajectory_id or make_trajectory_id(),
            task=task,
            agent=agent,
            started_at=utc_iso(),
        )

    @property
    def trajectory_id(self) -> str:
        return self._traj.trajectory_id

    @property
    def next_step_id(self) -> int:
        return len(self._traj.steps)

    @property
    def finalized(self) -> bool:
        return self._finalized

    async def add_step(self, step: Step) -> None:
        """Append a step; persists to ``steps.jsonl`` immediately."""
        if self._finalized:
            raise RuntimeError("cannot add steps after finalize()")
        async with self._lock:
            await asyncio.to_thread(self._add_step_sync, step)

    def _add_step_sync(self, step: Step) -> None:
        self._traj.steps.append(step)
        with self._steps_path.open("a", encoding="utf-8") as f:
            f.write(step.model_dump_json() + "\n")
            f.flush()
            os.fsync(f.fileno())

    async def finalize(
        self,
        *,
        outcome: str | None = None,
        termination_reason: str | None = None,
        reward: Reward | None = None,
        audit: AuditWindow | None = None,
        outcome_kind: str | None = None,
        outcome_details: dict[str, Any] | None = None,
    ) -> Trajectory:
        """Emit the canonical ``trajectory.jsonl`` line and return the record."""
        if self._finalized:
            raise RuntimeError("trajectory already finalized")
        async with self._lock:
            return await asyncio.to_thread(
                self._finalize_sync,
                outcome,
                termination_reason,
                reward,
                audit,
                outcome_kind,
                outcome_details,
            )

    def _finalize_sync(
        self,
        outcome: str | None,
        termination_reason: str | None,
        reward: Reward | None,
        audit: AuditWindow | None,
        outcome_kind: str | None,
        outcome_details: dict[str, Any] | None,
    ) -> Trajectory:
        self._traj.ended_at = utc_iso()
        self._traj.outcome = outcome
        self._traj.termination_reason = termination_reason
        self._traj.reward = reward
        self._traj.audit = audit
        self._traj.outcome_kind = outcome_kind
        self._traj.outcome_details = outcome_details

        with self._traj_path.open("a", encoding="utf-8") as f:
            f.write(self._traj.model_dump_json() + "\n")
            f.flush()
            os.fsync(f.fileno())

        self._finalized = True
        return self._traj


# ─── Reader ───────────────────────────────────────────────────────


def read_trajectory(run_dir: Path) -> Trajectory:
    """Load the canonical trajectory record from a run directory.

    If multiple trajectories are present in the file (segmented runs,
    Phase 2+), the **last** record is returned — that's the most
    recent finalize() call.
    """
    path = run_dir / "trajectory.jsonl"
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"empty trajectory file: {path}")
    last_line = text.splitlines()[-1]
    return Trajectory.model_validate_json(last_line)


def read_steps(run_dir: Path) -> list[Step]:
    """Recover the partial step list from ``steps.jsonl``.

    Useful when the trajectory was not finalised — e.g. crash recovery.
    Returns an empty list if no steps were ever written.
    """
    path = run_dir / "steps.jsonl"
    if not path.is_file():
        return []
    out: list[Step] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(Step.model_validate_json(line))
    return out


def parse_trajectory(json_str: str) -> Trajectory:
    """Validate a single JSON string against the v1 schema."""
    return Trajectory.model_validate_json(json_str)


def parse_trajectory_dict(data: dict[str, Any]) -> Trajectory:
    """Validate a Python dict against the v1 schema."""
    return Trajectory.model_validate(data)


__all__ = [
    "SCHEMA_VERSION",
    "AgentMeta",
    "AuditWindow",
    "Reward",
    "Step",
    "StepTokens",
    "TaskEnvironment",
    "TaskMeta",
    "Trajectory",
    "TrajectoryWriter",
    "VerifierResultRef",
    "make_trajectory_id",
    "parse_trajectory",
    "parse_trajectory_dict",
    "read_steps",
    "read_trajectory",
    "utc_iso",
]
