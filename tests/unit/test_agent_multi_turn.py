"""Tests for the M1.7 multi-turn tool-dispatch agent loop.

Drives :meth:`Agent.run_with_skill` end-to-end with a scripted fake
LLM client + a stub sandbox. Asserts:

* the audit chain captures every model turn and tool call and verifies
  via :func:`audit.log.verify_chain`;
* the trajectory finalises with the typed ``outcome_kind`` /
  ``outcome_details`` derived from the ``submit_report`` call;
* tool errors (validation, scope, dispatch) are audited cleanly and
  do *not* terminate the loop;
* termination rules — ``submit_report``, budget cap, max iterations,
  empty tool calls — each fire as documented.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from audit.log import read_entries, verify_chain
from jinzo.core.agent import Agent
from jinzo.core.budget import Budget
from jinzo.core.scope import Scope
from jinzo.core.trajectory import read_trajectory
from jinzo.llm.client import CompletionResult, ToolCall, Usage
from jinzo.sandbox.base import (
    NetworkPolicy,
    ProcessResult,
    SandboxSpec,
    ScopeViolation,
)
from jinzo.sandbox.docker import compute_output_hash
from jinzo.skills.loader import load_skill
from jinzo.tools.bash import BashTool
from jinzo.tools.registry import ToolRegistry
from jinzo.tools.submit_report import SubmitReportTool

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path

    from jinzo.skills.loader import Skill

pytestmark = pytest.mark.asyncio


# ─── Fakes ────────────────────────────────────────────────────────


@dataclass
class FakeClient:
    """Scripted LLM client — returns the next pre-built CompletionResult.

    Tests write a list of canned turns; the client pops them in order.
    Exhausting the script raises so a runaway loop is loud, not silent.
    """

    model: str = "fake/test"
    fallbacks: list[str] = field(default_factory=list)
    script: list[CompletionResult] = field(default_factory=list)
    seen_message_lengths: list[int] = field(default_factory=list)
    seen_tools_per_call: list[int] = field(default_factory=list)

    async def tool_call_round(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        model: str | None = None,
        **_: Any,
    ) -> CompletionResult:
        if not self.script:
            raise AssertionError("fake client exhausted its script")
        self.seen_message_lengths.append(len(messages))
        self.seen_tools_per_call.append(len(tools))
        return self.script.pop(0)

    async def complete(self, *args: Any, **kwargs: Any) -> CompletionResult:
        return await self.tool_call_round(*args, **kwargs)


@dataclass
class FakeSandbox:
    """Stub sandbox — returns canned outputs for known argv prefixes.

    Sequencing keeps the test focused: the test asserts argv shapes
    via ``calls`` after the run completes."""

    backend: str = "docker"
    spec: SandboxSpec | None = None
    canned: list[ProcessResult] = field(default_factory=list)
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = field(default_factory=list)
    raise_on_call: bool = False

    async def __aenter__(self) -> FakeSandbox:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def exec(
        self,
        cmd: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        timeout_s: float | None = None,
        stdin: bytes | None = None,
    ) -> ProcessResult:
        if self.raise_on_call:
            raise RuntimeError("sandbox.exec called when the test forbade it")
        self.calls.append(
            (
                tuple(cmd),
                {
                    "env": dict(env) if env else None,
                    "cwd": cwd,
                    "timeout_s": timeout_s,
                    "stdin": stdin,
                },
            )
        )
        if not self.canned:
            return _ok_process_result(cmd, b"", b"", 0)
        return self.canned.pop(0)


def _ok_process_result(
    cmd: Iterable[str],
    stdout: bytes,
    stderr: bytes,
    exit_code: int,
) -> ProcessResult:
    return ProcessResult(
        cmd=tuple(cmd),
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_ms=10,
        timed_out=False,
        output_hash=compute_output_hash(stdout, stderr, exit_code),
    )


def _model_turn(
    *,
    content: str = "",
    tool_calls: list[ToolCall] | None = None,
    finish_reason: str = "tool_calls",
    prompt_tokens: int = 5,
    completion_tokens: int = 10,
) -> CompletionResult:
    return CompletionResult(
        content=content,
        tool_calls=tool_calls or [],
        finish_reason=finish_reason,
        usage=Usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
        cost_usd=0.0,
        model="fake/test",
        response_id="resp_" + (tool_calls[0].id if tool_calls else "0"),
    )


def _tool_call(name: str, args: dict[str, Any], call_id: str = "tc1") -> ToolCall:
    raw = json.dumps(args)
    return ToolCall(id=call_id, name=name, arguments=args, arguments_raw=raw)


# ─── Fixtures ─────────────────────────────────────────────────────


@pytest.fixture
def skill_dir(tmp_path: Path) -> Path:
    """A SKILL.md valid for the loader: minimal frontmatter + body."""
    d = tmp_path / "skills" / "recon-broad"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        "---\n"
        "name: recon-broad\n"
        "description: Wide recon across the engagement scope.\n"
        "allowed-tools: [\"echo\", \"true\"]\n"
        "sandbox-profile: default\n"
        "---\n"
        "# Recon (broad)\n\n"
        "Run echo, then call submit_report.\n",
        encoding="utf-8",
    )
    return d


@pytest.fixture
def skill(skill_dir: Path) -> Skill:
    return load_skill(skill_dir)


@pytest.fixture
def scope() -> Scope:
    return Scope(cidrs=(), hosts=("*",))


@pytest.fixture
def registry(scope: Scope, skill: Skill) -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(BashTool(scope, allowed_binaries=list(skill.frontmatter.allowed_tools)))
    reg.register(SubmitReportTool())
    return reg


@pytest.fixture
def runs_root(tmp_path: Path) -> Path:
    return tmp_path / "runs"


@pytest.fixture
def agent(runs_root: Path) -> tuple[Agent, FakeClient]:
    client = FakeClient()
    a = Agent(client, runs_root=runs_root)  # type: ignore[arg-type]
    return a, client


# ─── Happy path — bash → submit_report ─────────────────────────────


async def test_full_recon_flow_terminates_with_recon_report(
    agent: tuple[Agent, FakeClient],
    skill: Skill,
    registry: ToolRegistry,
    runs_root: Path,
) -> None:
    a, client = agent
    sandbox = FakeSandbox(
        spec=SandboxSpec(backend="docker", image="fake"),
        canned=[
            _ok_process_result(["echo", "found"], b"api.lab.local\n", b"", 0),
        ],
    )
    client.script = [
        _model_turn(
            tool_calls=[_tool_call("bash", {"argv": ["echo", "found"]}, call_id="t1")]
        ),
        _model_turn(
            tool_calls=[
                _tool_call(
                    "submit_report",
                    {
                        "report": {
                            "target_scope": ["lab.local"],
                            "subdomains": [{"name": "api.lab.local", "source": "echo"}],
                            "live_hosts": [],
                            "open_ports": [],
                            "notes": "smoke",
                        }
                    },
                    call_id="t2",
                )
            ],
        ),
    ]

    result = await a.run_with_skill(
        "enumerate lab.local",
        skill=skill,
        sandbox=sandbox,  # type: ignore[arg-type]
        tool_registry=registry,
    )

    assert result.outcome == "success"
    assert result.termination_reason == "submitted_report"
    assert result.outcome_kind == "recon_report"
    assert result.outcome_details is not None
    assert result.outcome_details["target_scope"] == ["lab.local"]
    assert result.outcome_details["subdomains"][0]["name"] == "api.lab.local"
    assert result.iterations == 2

    # Sandbox saw the bash call once.
    assert len(sandbox.calls) == 1
    assert sandbox.calls[0][0] == ("echo", "found")

    # Audit chain verifies under our signing key.
    audit_dir = runs_root / result.trajectory_id / "audit"
    ok, errors = verify_chain(audit_dir)
    assert ok, errors

    entries = read_entries(audit_dir)
    types = [e.event_type for e in entries]
    assert types[0] == "session.start"
    assert types[1] == "user.prompt.submit"
    assert "model.request" in types
    assert "model.response" in types
    assert "tool.call.request" in types
    assert "tool.call.result" in types
    assert types[-1] == "session.end"

    # Trajectory record carries the typed outcome.
    traj = read_trajectory(runs_root / result.trajectory_id / "trajectory")
    assert traj.outcome == "success"
    assert traj.outcome_kind == "recon_report"
    assert traj.outcome_details is not None
    assert traj.outcome_details["subdomains"][0]["name"] == "api.lab.local"

    # Two model_generation steps + two tool_call steps.
    kinds = [s.kind for s in traj.steps]
    assert kinds.count("model_generation") == 2
    assert kinds.count("tool_call") == 2


async def test_natural_stop_when_model_emits_no_tool_calls(
    agent: tuple[Agent, FakeClient],
    skill: Skill,
    registry: ToolRegistry,
) -> None:
    a, client = agent
    sandbox = FakeSandbox(spec=SandboxSpec(backend="docker", image="fake"))
    client.script = [
        _model_turn(content="I have nothing to do.", tool_calls=[], finish_reason="stop")
    ]

    result = await a.run_with_skill(
        "say hi",
        skill=skill,
        sandbox=sandbox,  # type: ignore[arg-type]
        tool_registry=registry,
    )

    assert result.outcome == "success"
    assert result.termination_reason == "stop"
    assert result.outcome_kind is None
    assert result.outcome_details is None
    assert result.iterations == 1


# ─── Error paths — keep the loop alive ────────────────────────────


async def test_unknown_tool_is_audited_and_loop_continues(
    agent: tuple[Agent, FakeClient],
    skill: Skill,
    registry: ToolRegistry,
    runs_root: Path,
) -> None:
    a, client = agent
    sandbox = FakeSandbox(spec=SandboxSpec(backend="docker", image="fake"))
    client.script = [
        _model_turn(
            tool_calls=[_tool_call("does_not_exist", {"foo": 1}, call_id="bad")]
        ),
        _model_turn(
            tool_calls=[
                _tool_call(
                    "submit_report",
                    {"report": {"target_scope": ["lab.local"]}},
                    call_id="ok",
                )
            ]
        ),
    ]

    result = await a.run_with_skill(
        "go",
        skill=skill,
        sandbox=sandbox,  # type: ignore[arg-type]
        tool_registry=registry,
    )

    assert result.outcome == "success"
    assert result.termination_reason == "submitted_report"

    audit_dir = runs_root / result.trajectory_id / "audit"
    ok, _ = verify_chain(audit_dir)
    assert ok
    types = [e.event_type for e in read_entries(audit_dir)]
    assert "tool.call.refused" in types


async def test_invalid_tool_arguments_audited_as_refused(
    agent: tuple[Agent, FakeClient],
    skill: Skill,
    registry: ToolRegistry,
    runs_root: Path,
) -> None:
    a, client = agent
    sandbox = FakeSandbox(spec=SandboxSpec(backend="docker", image="fake"))
    # Bash needs ``argv`` (a list of strings); pass a string instead.
    client.script = [
        _model_turn(
            tool_calls=[_tool_call("bash", {"argv": "echo hi"}, call_id="bad")]
        ),
        _model_turn(
            tool_calls=[
                _tool_call(
                    "submit_report",
                    {"report": {"target_scope": ["lab.local"]}},
                    call_id="ok",
                )
            ]
        ),
    ]

    result = await a.run_with_skill(
        "go",
        skill=skill,
        sandbox=sandbox,  # type: ignore[arg-type]
        tool_registry=registry,
    )

    assert result.outcome == "success"
    types = [e.event_type for e in read_entries(runs_root / result.trajectory_id / "audit")]
    assert "tool.call.refused" in types
    # Sandbox never saw the bad call.
    assert sandbox.calls == []


async def test_scope_violation_audited_and_loop_continues(
    runs_root: Path,
    skill: Skill,
) -> None:
    # Build a strict scope so an out-of-scope target is refused at the
    # validator before it can hit the (fake) sandbox.
    scope = Scope.parse(cidrs=[], hosts=["lab.local"])
    registry = ToolRegistry()
    registry.register(
        BashTool(scope, allowed_binaries=list(skill.frontmatter.allowed_tools))
    )
    registry.register(SubmitReportTool())
    client = FakeClient()
    a = Agent(client, runs_root=runs_root)  # type: ignore[arg-type]
    sandbox = FakeSandbox(
        spec=SandboxSpec(
            backend="docker",
            image="fake",
            network=NetworkPolicy.allow(hosts=["lab.local"]),
        )
    )

    client.script = [
        _model_turn(
            tool_calls=[
                _tool_call(
                    "bash",
                    {"argv": ["echo", "evil.example.com"]},
                    call_id="bad",
                )
            ]
        ),
        _model_turn(
            tool_calls=[
                _tool_call(
                    "submit_report",
                    {"report": {"target_scope": ["lab.local"]}},
                    call_id="ok",
                )
            ]
        ),
    ]

    result = await a.run_with_skill(
        "scan",
        skill=skill,
        sandbox=sandbox,  # type: ignore[arg-type]
        tool_registry=registry,
    )

    assert result.outcome == "success"
    types = [e.event_type for e in read_entries(runs_root / result.trajectory_id / "audit")]
    assert "tool.call.refused" in types
    # The bash tool refused before sandbox dispatch — calls list is empty.
    assert sandbox.calls == []


# ─── Budget + iteration ceilings ──────────────────────────────────


async def test_budget_steps_cap_terminates_run(
    agent: tuple[Agent, FakeClient],
    skill: Skill,
    registry: ToolRegistry,
    runs_root: Path,
) -> None:
    a, client = agent
    sandbox = FakeSandbox(spec=SandboxSpec(backend="docker", image="fake"))
    # Budget allows exactly one model turn — the second pre-step check fires.
    budget = Budget(max_steps=1, max_cost_usd=99.0)
    client.script = [
        _model_turn(
            tool_calls=[_tool_call("bash", {"argv": ["echo", "x"]}, call_id="t1")]
        ),
        _model_turn(
            tool_calls=[
                _tool_call(
                    "submit_report",
                    {"report": {"target_scope": ["lab.local"]}},
                    call_id="t2",
                )
            ]
        ),
    ]
    sandbox.canned = [_ok_process_result(["echo", "x"], b"x\n", b"", 0)]

    result = await a.run_with_skill(
        "go",
        skill=skill,
        sandbox=sandbox,  # type: ignore[arg-type]
        tool_registry=registry,
        budget=budget,
    )

    assert result.outcome == "budget_exceeded"
    assert result.termination_reason == "budget_exceeded"
    types = [e.event_type for e in read_entries(runs_root / result.trajectory_id / "audit")]
    assert "budget.exceeded" in types


async def test_max_iterations_caps_runaway_loops(
    agent: tuple[Agent, FakeClient],
    skill: Skill,
    registry: ToolRegistry,
) -> None:
    a, client = agent
    sandbox = FakeSandbox(spec=SandboxSpec(backend="docker", image="fake"))
    sandbox.canned = [_ok_process_result(["echo", "x"], b"", b"", 0) for _ in range(10)]
    # Model never calls submit_report — just keeps spamming bash.
    client.script = [
        _model_turn(
            tool_calls=[_tool_call("bash", {"argv": ["echo", "x"]}, call_id=f"t{i}")]
        )
        for i in range(10)
    ]

    result = await a.run_with_skill(
        "go",
        skill=skill,
        sandbox=sandbox,  # type: ignore[arg-type]
        tool_registry=registry,
        max_iterations=3,
    )

    assert result.termination_reason == "max_iterations"
    assert result.outcome == "incomplete"
    assert result.iterations == 3


# ─── Sanity: sandbox is called for legitimate bash calls ──────────


async def test_budget_cost_cap_during_model_recording_terminates(
    agent: tuple[Agent, FakeClient],
    skill: Skill,
    registry: ToolRegistry,
    runs_root: Path,
) -> None:
    """The cost cap fires inside ``record_model_call`` (post-step),
    not on the next ``budget.step()``. The loop must catch it cleanly
    and finalise the trajectory with ``budget_exceeded``."""
    a, client = agent
    sandbox = FakeSandbox(spec=SandboxSpec(backend="docker", image="fake"))
    budget = Budget(max_steps=20, max_cost_usd=0.001)
    # First model turn returns a $1 cost — way over the $0.001 cap.
    client.script = [
        CompletionResult(
            content="",
            tool_calls=[_tool_call("bash", {"argv": ["echo", "x"]}, call_id="t1")],
            finish_reason="tool_calls",
            usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            cost_usd=1.0,
            model="fake/test",
            response_id="r1",
        )
    ]

    result = await a.run_with_skill(
        "go",
        skill=skill,
        sandbox=sandbox,  # type: ignore[arg-type]
        tool_registry=registry,
        budget=budget,
    )

    assert result.outcome == "budget_exceeded"
    assert result.termination_reason == "budget_exceeded"
    types = [e.event_type for e in read_entries(runs_root / result.trajectory_id / "audit")]
    assert "budget.exceeded" in types


async def test_budget_tool_calls_cap_during_dispatch_terminates(
    skill: Skill,
    runs_root: Path,
) -> None:
    """The tool-call cap fires *inside* ``BashTool.run`` via
    ``budget.record_tool_call``. The dispatcher catches the
    BudgetExceeded that escapes the tool and finalises the run."""
    scope = Scope(cidrs=(), hosts=("*",))
    registry = ToolRegistry()
    registry.register(
        BashTool(scope, allowed_binaries=list(skill.frontmatter.allowed_tools))
    )
    registry.register(SubmitReportTool())
    client = FakeClient()
    a = Agent(client, runs_root=runs_root)  # type: ignore[arg-type]
    sandbox = FakeSandbox(
        spec=SandboxSpec(backend="docker", image="fake"),
        canned=[_ok_process_result(["echo", "x"], b"x", b"", 0)],
    )
    # Tool-call cap = 0 → the (1)-st tool call trips it post-record.
    budget = Budget(max_steps=20, max_cost_usd=99.0, max_tool_calls=0)

    client.script = [
        _model_turn(
            tool_calls=[_tool_call("bash", {"argv": ["echo", "x"]}, call_id="t1")]
        )
    ]

    result = await a.run_with_skill(
        "go",
        skill=skill,
        sandbox=sandbox,  # type: ignore[arg-type]
        tool_registry=registry,
        budget=budget,
    )

    assert result.outcome == "budget_exceeded"
    assert result.termination_reason == "budget_exceeded"


async def test_tool_dispatch_error_keeps_loop_alive(
    skill: Skill,
    runs_root: Path,
) -> None:
    """A ToolDispatchError raised from inside a tool's ``run`` is
    audited as ``tool.call.error`` and the loop continues — the
    error message is fed back to the model so it can recover."""
    from jinzo.tools.base import (  # noqa: PLC0415 - inner import keeps top-level surface tight
        SandboxProfile,
        ToolCallContext,
        ToolDispatchError,
        ToolInput,
        ToolOutput,
        ToolSpec,
    )

    class _FailingInput(ToolInput):
        argv: list[str]

    class _FailingOutput(ToolOutput):
        pass

    class FailingTool:
        spec = ToolSpec(
            name="bash",
            description="always fails",
            input_model=_FailingInput,
            output_model=_FailingOutput,
            sandbox_profile=SandboxProfile.DEFAULT,
        )

        async def run(
            self,
            inp: _FailingInput,
            ctx: ToolCallContext,
        ) -> _FailingOutput:
            raise ToolDispatchError("simulated dispatch failure")

    registry = ToolRegistry()
    registry.register(FailingTool())  # type: ignore[arg-type]
    registry.register(SubmitReportTool())
    client = FakeClient()
    a = Agent(client, runs_root=runs_root)  # type: ignore[arg-type]
    sandbox = FakeSandbox(spec=SandboxSpec(backend="docker", image="fake"))

    client.script = [
        _model_turn(
            tool_calls=[_tool_call("bash", {"argv": ["x"]}, call_id="t1")]
        ),
        _model_turn(
            tool_calls=[
                _tool_call(
                    "submit_report",
                    {"report": {"target_scope": ["lab.local"]}},
                    call_id="t2",
                )
            ]
        ),
    ]

    result = await a.run_with_skill(
        "go",
        skill=skill,
        sandbox=sandbox,  # type: ignore[arg-type]
        tool_registry=registry,
    )

    assert result.outcome == "success"
    types = [e.event_type for e in read_entries(runs_root / result.trajectory_id / "audit")]
    assert "tool.call.error" in types


async def test_sandbox_receives_validated_argv(
    agent: tuple[Agent, FakeClient],
    skill: Skill,
    registry: ToolRegistry,
) -> None:
    a, client = agent
    sandbox = FakeSandbox(
        spec=SandboxSpec(backend="docker", image="fake"),
        canned=[_ok_process_result(["echo", "ok"], b"ok\n", b"", 0)],
    )
    client.script = [
        _model_turn(
            tool_calls=[
                _tool_call("bash", {"argv": ["echo", "ok"], "timeout_s": 5}, call_id="t1")
            ]
        ),
        _model_turn(
            tool_calls=[
                _tool_call(
                    "submit_report",
                    {"report": {"target_scope": ["lab.local"]}},
                    call_id="t2",
                )
            ]
        ),
    ]

    await a.run_with_skill(
        "go",
        skill=skill,
        sandbox=sandbox,  # type: ignore[arg-type]
        tool_registry=registry,
    )

    assert sandbox.calls[0][0] == ("echo", "ok")
    # ScopeViolation is raised lazily by Scope.assert_argv_in_scope —
    # ``echo ok`` has no network targets so it passes.
    _ = ScopeViolation  # keep the import live for the static checker
