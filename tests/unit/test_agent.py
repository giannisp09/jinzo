"""Unit tests for ``jinzo.core.agent`` — full audit + trajectory wiring."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import litellm
import pytest

from audit.log import read_blob, read_entries, verify_chain
from jinzo.core.agent import Agent, default_runs_root
from jinzo.core.budget import Budget
from jinzo.core.trajectory import read_trajectory
from jinzo.llm.client import Client

if TYPE_CHECKING:
    from pathlib import Path


def _fake_response(
    *,
    content: str = "hello",
    finish_reason: str = "stop",
    prompt_tokens: int = 12,
    completion_tokens: int = 7,
    model: str = "ollama_chat/test-model",
) -> SimpleNamespace:
    msg = SimpleNamespace(content=content, role="assistant", tool_calls=[])
    choice = SimpleNamespace(message=msg, finish_reason=finish_reason)
    usage = SimpleNamespace(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
    )
    return SimpleNamespace(
        choices=[choice], usage=usage, model=model, id="resp_test"
    )


@pytest.fixture
def patch_litellm(monkeypatch: pytest.MonkeyPatch):
    """Yield (set_response, captured) — same pattern as test_llm_client."""
    captured: dict[str, Any] = {}

    def install(factory):
        async def fake_acompletion(**kwargs: Any) -> Any:
            captured.clear()
            captured.update(kwargs)
            return factory()

        monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    monkeypatch.setattr(litellm, "completion_cost", lambda **_: 0.0)
    return install, captured


@pytest.fixture
def runs_root(tmp_path: Path) -> Path:
    return tmp_path / "runs"


def _make_agent(runs_root: Path) -> Agent:
    return Agent(
        Client("ollama_chat/test-model"),
        runs_root=runs_root,
    )


# ─── End-to-end run shape ─────────────────────────────────────────


async def test_run_creates_full_run_dir(patch_litellm, runs_root: Path) -> None:
    install, _ = patch_litellm
    install(_fake_response)

    agent = _make_agent(runs_root)
    result = await agent.run("hello world")

    assert result.run_dir.is_dir()
    assert (result.run_dir / "audit" / "log.jsonl").is_file()
    assert (result.run_dir / "audit" / "signer.pub").is_file()
    assert (result.run_dir / "audit" / "blobs").is_dir()
    assert (result.run_dir / "trajectory" / "trajectory.jsonl").is_file()
    assert (result.run_dir / "trajectory" / "steps.jsonl").is_file()


async def test_run_result_fields(patch_litellm, runs_root: Path) -> None:
    install, _ = patch_litellm
    install(lambda: _fake_response(content="ok", prompt_tokens=10, completion_tokens=5))

    agent = _make_agent(runs_root)
    result = await agent.run("hi")

    assert result.content == "ok"
    assert result.usage.prompt_tokens == 10
    assert result.usage.completion_tokens == 5
    assert result.outcome == "success"
    assert result.finish_reason == "stop"
    assert result.audit_first_seq == 0
    assert result.audit_last_seq == 4  # session.start, prompt, request, response, end
    assert result.audit_head.startswith("sha256:")


# ─── Trajectory shape ─────────────────────────────────────────────


async def test_trajectory_has_one_model_step(patch_litellm, runs_root: Path) -> None:
    install, _ = patch_litellm
    install(_fake_response)

    agent = _make_agent(runs_root)
    result = await agent.run("hi")
    traj = read_trajectory(result.run_dir / "trajectory")

    assert len(traj.steps) == 1
    step = traj.steps[0]
    assert step.kind == "model_generation"
    assert step.tokens is not None
    assert step.tokens.prompt == 12
    assert step.tokens.completion == 7
    assert step.audit_seq == 3  # model.response is the 4th entry (0-indexed)
    assert step.audit_entry_hash is not None
    assert step.audit_entry_hash.startswith("sha256:")
    # OTel GenAI semconv attrs.
    assert step.attrs["gen_ai.operation.name"] == "chat"
    assert step.attrs["gen_ai.usage.input_tokens"] == 12


async def test_trajectory_audit_window_matches_chain(
    patch_litellm, runs_root: Path
) -> None:
    install, _ = patch_litellm
    install(_fake_response)

    agent = _make_agent(runs_root)
    result = await agent.run("hi")
    traj = read_trajectory(result.run_dir / "trajectory")

    assert traj.audit is not None
    assert traj.audit.first_seq == 0
    assert traj.audit.last_seq == 4
    assert traj.audit.log_id == "jinzo-audit-local"


async def test_trajectory_metadata(patch_litellm, runs_root: Path) -> None:
    install, _ = patch_litellm
    install(_fake_response)

    agent = _make_agent(runs_root)
    result = await agent.run("hi", task_id="ctf.test", task_type="ctf")
    traj = read_trajectory(result.run_dir / "trajectory")

    assert traj.task.task_id == "ctf.test"
    assert traj.task.task_type == "ctf"
    assert traj.agent.model == "ollama_chat/test-model"
    assert traj.agent.scaffold == "jinzo.harness.v0"
    assert traj.agent.evolution_generation == 0
    assert traj.outcome == "success"
    assert traj.ended_at is not None


# ─── Audit chain shape ────────────────────────────────────────────


async def test_audit_event_sequence(patch_litellm, runs_root: Path) -> None:
    install, _ = patch_litellm
    install(_fake_response)

    agent = _make_agent(runs_root)
    result = await agent.run("hi")
    entries = read_entries(result.run_dir / "audit")

    assert [e.event_type for e in entries] == [
        "session.start",
        "user.prompt.submit",
        "model.request",
        "model.response",
        "session.end",
    ]
    assert [e.seq for e in entries] == [0, 1, 2, 3, 4]


async def test_audit_chain_verifies(patch_litellm, runs_root: Path) -> None:
    install, _ = patch_litellm
    install(_fake_response)

    agent = _make_agent(runs_root)
    result = await agent.run("hi")

    ok, errors = verify_chain(result.run_dir / "audit")
    assert ok, errors


async def test_payload_blobs_are_recoverable(patch_litellm, runs_root: Path) -> None:
    install, _ = patch_litellm
    install(_fake_response)

    agent = _make_agent(runs_root)
    result = await agent.run("a unique prompt 12345")

    entries = read_entries(result.run_dir / "audit")
    prompt_entry = next(e for e in entries if e.event_type == "user.prompt.submit")
    blob = read_blob(result.run_dir / "audit", prompt_entry.payload_hash)
    assert json.loads(blob)["prompt"] == "a unique prompt 12345"


async def test_step_audit_entry_hash_links_to_chain(
    patch_litellm, runs_root: Path
) -> None:
    install, _ = patch_litellm
    install(_fake_response)

    agent = _make_agent(runs_root)
    result = await agent.run("hi")
    traj = read_trajectory(result.run_dir / "trajectory")
    entries = read_entries(result.run_dir / "audit")

    step = traj.steps[0]
    matched = [e for e in entries if e.entry_hash == step.audit_entry_hash]
    assert len(matched) == 1
    assert matched[0].event_type == "model.response"
    assert matched[0].seq == step.audit_seq


# ─── Multiple runs ────────────────────────────────────────────────


async def test_multiple_runs_isolated(patch_litellm, runs_root: Path) -> None:
    install, _ = patch_litellm
    install(_fake_response)

    agent = _make_agent(runs_root)
    r1 = await agent.run("first")
    r2 = await agent.run("second")

    assert r1.trajectory_id != r2.trajectory_id
    assert r1.run_dir != r2.run_dir
    # Each chain restarts from genesis.
    assert r1.audit_first_seq == 0
    assert r2.audit_first_seq == 0
    # And each verifies independently.
    ok1, _ = verify_chain(r1.run_dir / "audit")
    ok2, _ = verify_chain(r2.run_dir / "audit")
    assert ok1 and ok2


# ─── System prompt + outcome variants ─────────────────────────────


async def test_system_prompt_appears_in_messages(patch_litellm, runs_root: Path) -> None:
    install, captured = patch_litellm
    install(_fake_response)

    agent = _make_agent(runs_root)
    await agent.run("user prompt", system_prompt="you are jinzo")

    assert captured["messages"] == [
        {"role": "system", "content": "you are jinzo"},
        {"role": "user", "content": "user prompt"},
    ]


async def test_history_is_prepended_to_messages(patch_litellm, runs_root: Path) -> None:
    """``history`` lets a REPL feed prior turns to the model. Order
    must be: optional system → history (in order) → current prompt."""
    install, captured = patch_litellm
    install(_fake_response)

    agent = _make_agent(runs_root)
    history = [
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": "reply 1"},
    ]
    await agent.run(
        "turn 2",
        system_prompt="you are jinzo",
        history=history,
    )

    assert captured["messages"] == [
        {"role": "system", "content": "you are jinzo"},
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": "reply 1"},
        {"role": "user", "content": "turn 2"},
    ]


async def test_history_none_is_equivalent_to_no_history(
    patch_litellm, runs_root: Path
) -> None:
    """``history=None`` is the default and must behave exactly like the
    pre-change single-turn call — no extra messages slipped in."""
    install, captured = patch_litellm
    install(_fake_response)

    agent = _make_agent(runs_root)
    await agent.run("user prompt", history=None)

    assert captured["messages"] == [
        {"role": "user", "content": "user prompt"},
    ]


async def test_empty_response_marked_as_empty_outcome(
    patch_litellm, runs_root: Path
) -> None:
    install, _ = patch_litellm
    install(lambda: _fake_response(content="   ", finish_reason="length"))

    agent = _make_agent(runs_root)
    result = await agent.run("hi")
    assert result.outcome == "empty"
    traj = read_trajectory(result.run_dir / "trajectory")
    assert traj.outcome == "empty"
    assert traj.termination_reason == "length"


# ─── Budget integration (M1.3) ────────────────────────────────────


async def test_run_records_into_provided_budget(patch_litellm, runs_root: Path) -> None:
    install, _ = patch_litellm
    install(lambda: _fake_response(prompt_tokens=20, completion_tokens=15))

    agent = _make_agent(runs_root)
    budget = Budget()
    result = await agent.run("hi", budget=budget)

    assert result.budget is not None
    assert result.budget.prompt_tokens == 20
    assert result.budget.completion_tokens == 15
    assert result.outcome == "success"
    assert result.termination_reason == "stop"


async def test_run_finalises_cleanly_on_budget_exceeded(
    patch_litellm, runs_root: Path
) -> None:
    """A budget cap tripped during ``record_model_call`` must NOT
    crash the run — the agent finalises with ``outcome=
    "budget_exceeded"`` and writes a ``budget.exceeded`` audit
    entry so the operator can tell which axis fired."""
    install, _ = patch_litellm
    install(lambda: _fake_response(prompt_tokens=200, completion_tokens=100))

    agent = _make_agent(runs_root)
    budget = Budget(max_cost_usd=5.00, max_prompt_tokens=50)
    result = await agent.run("hi", budget=budget)

    assert result.outcome == "budget_exceeded"
    assert result.termination_reason == "budget_exceeded"
    assert result.budget is not None
    assert result.budget.prompt_tokens == 200

    entries = read_entries(result.run_dir / "audit")
    types = [e.event_type for e in entries]
    assert "budget.exceeded" in types
    # Find the matching payload.
    exceeded = next(e for e in entries if e.event_type == "budget.exceeded")
    payload = json.loads(read_blob(result.run_dir / "audit", exceeded.payload_hash))
    assert payload["axis"] == "prompt_tokens"
    assert payload["limit"] == 50


async def test_run_without_budget_keeps_legacy_behaviour(
    patch_litellm, runs_root: Path
) -> None:
    install, _ = patch_litellm
    install(_fake_response)

    agent = _make_agent(runs_root)
    result = await agent.run("hi")

    assert result.budget is None
    assert result.termination_reason == "stop"


# ─── Misc ─────────────────────────────────────────────────────────


def test_default_runs_root_is_under_home() -> None:
    root = default_runs_root()
    assert root.name == "runs"
    assert root.parent.name == ".jinzo"
