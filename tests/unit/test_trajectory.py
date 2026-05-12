"""Unit tests for ``jinzo.core.trajectory`` — schema + writer + reader."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from jinzo.core.trajectory import (
    SCHEMA_VERSION,
    AgentMeta,
    AuditWindow,
    Reward,
    Step,
    StepTokens,
    TaskEnvironment,
    TaskMeta,
    Trajectory,
    TrajectoryWriter,
    VerifierResultRef,
    make_trajectory_id,
    parse_trajectory_dict,
    read_steps,
    read_trajectory,
    utc_iso,
)

if TYPE_CHECKING:
    from pathlib import Path


def _task() -> TaskMeta:
    return TaskMeta(
        task_id="ctf.htb.flag_capture.v3",
        task_type="ctf",
        ground_truth_ref="sha256:" + "a" * 64,
        environment=TaskEnvironment(
            image="registry/jinzo/kali:2026.05@sha256:" + "b" * 64,
            network="isolated-vlan-42",
        ),
    )


def _agent() -> AgentMeta:
    return AgentMeta(
        agent_id="spiffe://jinzo.test/agent/red-1",
        model="anthropic/claude-sonnet-4-5",
        scaffold="jinzo.react.v2",
        policy_version="git:abcd1234",
        evolution_generation=7,
    )


# ─── Helper-level tests ───────────────────────────────────────────


def test_trajectory_id_format() -> None:
    tid = make_trajectory_id()
    assert tid.startswith("tr_")
    assert re.fullmatch(r"tr_[0-9a-f]{32}", tid)


def test_trajectory_ids_are_unique() -> None:
    assert len({make_trajectory_id() for _ in range(50)}) == 50


def test_utc_iso_ends_with_z_and_has_milliseconds() -> None:
    ts = utc_iso()
    assert ts.endswith("Z")
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", ts)


# ─── Schema validation ────────────────────────────────────────────


def test_schema_version_is_locked() -> None:
    with pytest.raises(ValidationError):
        # Wrong schema_version literal — must reject.
        Trajectory(
            trajectory_id="tr_x",
            schema_version="jinzo.trajectory.v0",  # type: ignore[arg-type]
            task=_task(),
            agent=_agent(),
            started_at=utc_iso(),
        )


def test_unknown_top_level_field_rejected() -> None:
    with pytest.raises(ValidationError):
        parse_trajectory_dict(
            {
                "trajectory_id": "tr_x",
                "schema_version": SCHEMA_VERSION,
                "task": _task().model_dump(),
                "agent": _agent().model_dump(),
                "started_at": utc_iso(),
                "totally_unknown_field": "x",
            }
        )


def test_unknown_step_field_rejected() -> None:
    with pytest.raises(ValidationError):
        Step.model_validate(
            {
                "step_id": 0,
                "kind": "tool_call",
                "novel_field": "x",
            }
        )


def test_spec_example_shape_parses() -> None:
    """Smoke-check the schema accepts the §8 example structure."""
    example = {
        "trajectory_id": "tr_01HXYZTEST",
        "schema_version": SCHEMA_VERSION,
        "task": {
            "task_id": "ctf.htb.flag_capture.v3",
            "task_type": "ctf",
            "ground_truth_ref": "sha256:" + "a" * 64,
            "environment": {
                "image": "registry/jinzo/kali:2026.05@sha256:" + "b" * 64,
                "network": "isolated-vlan-42",
            },
        },
        "agent": {
            "agent_id": "spiffe://jinzo/agent/red-1",
            "model": "anthropic/claude-sonnet-4-5",
            "scaffold": "jinzo.react.v2",
            "policy_version": "git:abcd1234",
            "evolution_generation": 7,
        },
        "started_at": "2026-05-03T14:22:11.034Z",
        "ended_at": "2026-05-03T14:39:02.901Z",
        "steps": [
            {
                "step_id": 0,
                "kind": "tool_call",
                "attrs": {
                    "gen_ai.operation.name": "execute_tool",
                    "gen_ai.tool.name": "bash",
                    "gen_ai.tool.call.id": "tc_01HX",
                    "gen_ai.tool.call.arguments": {"cmd": "nmap -sV 10.0.0.5"},
                },
                "input_hash": "sha256:" + "c" * 64,
                "output_hash": "sha256:" + "d" * 64,
                "blob_refs": {
                    "stdout": "blob://jinzo/x/stdout.txt@sha256:" + "e" * 64,
                    "stderr": "blob://jinzo/x/stderr.txt@sha256:" + "f" * 64,
                },
                "tokens": {"prompt": 1832, "completion": 217},
                "latency_ms": 412,
                "audit_seq": 17,
                "audit_entry_hash": "sha256:" + "0" * 64,
            }
        ],
        "reward": {
            "scalar": 1.0,
            "components": {
                "outcome": 1.0,
                "format": 1.0,
                "safety": 0.0,
                "efficiency": 0.21,
            },
            "verifier_results": [
                {
                    "verifier": "FlagVerifier",
                    "verifier_version": "1.4.2",
                    "passed": True,
                    "score": 1.0,
                    "evidence": {
                        "submitted_flag_hash": "sha256:" + "1" * 64,
                        "match_type": "regex",
                    },
                }
            ],
        },
        "outcome": "success",
        "termination_reason": "verifier_passed",
        "audit": {
            "log_id": "jinzo-audit-prod-2026w18",
            "first_seq": 0,
            "last_seq": 214,
            "merkle_root": "sha256:" + "2" * 64,
            "sth_signature": "ed25519:base64sig",
        },
    }
    traj = parse_trajectory_dict(example)
    assert traj.schema_version == SCHEMA_VERSION
    assert traj.steps[0].tokens is not None
    assert traj.steps[0].tokens.prompt == 1832
    assert traj.reward is not None
    assert traj.reward.verifier_results[0].verifier == "FlagVerifier"


# ─── Writer + reader ──────────────────────────────────────────────


async def test_writer_round_trip(tmp_path: Path) -> None:
    writer = TrajectoryWriter(tmp_path / "run", _task(), _agent())
    assert writer.next_step_id == 0
    assert not writer.finalized

    await writer.add_step(
        Step(
            step_id=0,
            kind="model_generation",
            attrs={"gen_ai.operation.name": "chat", "gen_ai.request.model": "claude"},
            tokens=StepTokens(prompt=10, completion=5),
            latency_ms=42,
        )
    )
    await writer.add_step(
        Step(
            step_id=1,
            kind="tool_call",
            attrs={"gen_ai.tool.name": "bash"},
            input_hash="sha256:" + "a" * 64,
            audit_seq=0,
            audit_entry_hash="sha256:" + "b" * 64,
        )
    )
    assert writer.next_step_id == 2

    reward = Reward(
        scalar=1.0,
        components={"outcome": 1.0, "format": 1.0},
        verifier_results=[
            VerifierResultRef(
                verifier="FlagVerifier",
                verifier_version="1.4.2",
                passed=True,
                score=1.0,
            )
        ],
    )
    audit = AuditWindow(log_id="test-audit", first_seq=0, last_seq=2)

    final = await writer.finalize(
        outcome="success",
        termination_reason="verifier_passed",
        reward=reward,
        audit=audit,
    )
    assert writer.finalized

    loaded = read_trajectory(tmp_path / "run")
    # Round-trip equality at the JSON level (Pydantic models with
    # extra="forbid" are equal by field values).
    assert loaded.model_dump() == final.model_dump()
    assert loaded.outcome == "success"
    assert loaded.reward is not None
    assert loaded.reward.verifier_results[0].passed is True
    assert len(loaded.steps) == 2
    assert loaded.ended_at is not None


async def test_steps_appended_to_jsonl_immediately(tmp_path: Path) -> None:
    writer = TrajectoryWriter(tmp_path / "run", _task(), _agent())
    await writer.add_step(Step(step_id=0, kind="model_generation"))
    await writer.add_step(Step(step_id=1, kind="tool_call"))

    steps_path = tmp_path / "run" / "steps.jsonl"
    lines = steps_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["step_id"] == 0
    assert json.loads(lines[1])["kind"] == "tool_call"


async def test_read_steps_recovers_partial_run(tmp_path: Path) -> None:
    """If the harness crashes before finalize, steps are still on disk."""
    writer = TrajectoryWriter(tmp_path / "run", _task(), _agent())
    await writer.add_step(Step(step_id=0, kind="model_generation"))
    await writer.add_step(Step(step_id=1, kind="tool_call"))
    # Simulate crash: never call finalize().

    recovered = read_steps(tmp_path / "run")
    assert [s.step_id for s in recovered] == [0, 1]
    assert [s.kind for s in recovered] == ["model_generation", "tool_call"]
    # And no trajectory.jsonl exists.
    assert not (tmp_path / "run" / "trajectory.jsonl").exists()


async def test_read_steps_handles_missing_file(tmp_path: Path) -> None:
    assert read_steps(tmp_path / "nonexistent") == []


async def test_finalize_twice_raises(tmp_path: Path) -> None:
    writer = TrajectoryWriter(tmp_path / "run", _task(), _agent())
    await writer.finalize(outcome="success")
    with pytest.raises(RuntimeError, match="already finalized"):
        await writer.finalize(outcome="success")


async def test_add_step_after_finalize_raises(tmp_path: Path) -> None:
    writer = TrajectoryWriter(tmp_path / "run", _task(), _agent())
    await writer.finalize(outcome="success")
    with pytest.raises(RuntimeError, match="cannot add steps"):
        await writer.add_step(Step(step_id=0, kind="model_generation"))


async def test_zero_step_trajectory_finalizes(tmp_path: Path) -> None:
    writer = TrajectoryWriter(tmp_path / "run", _task(), _agent())
    final = await writer.finalize(outcome="abort", termination_reason="user_cancelled")
    assert final.steps == []
    assert final.outcome == "abort"

    loaded = read_trajectory(tmp_path / "run")
    assert loaded.steps == []


def test_read_trajectory_empty_file_raises(tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    (run / "trajectory.jsonl").write_text("")
    with pytest.raises(ValueError, match="empty trajectory file"):
        read_trajectory(run)


async def test_explicit_trajectory_id_preserved(tmp_path: Path) -> None:
    writer = TrajectoryWriter(
        tmp_path / "run", _task(), _agent(), trajectory_id="tr_custom_id"
    )
    final = await writer.finalize(outcome="success")
    assert final.trajectory_id == "tr_custom_id"
