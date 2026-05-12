"""Integration smoke for M1.7 — multi-turn agent loop driving real
``bash`` calls inside the Layer-A sandbox, terminating with a
:class:`~jinzo.skills.recon.ReconReport` in ``outcome_details``.

The LLM is scripted (a deterministic fake) — CI cannot rely on a live
model to emit the same tool-call sequence twice. Everything *below*
the LLM is real: the loaded ``recon-broad`` SKILL.md, the
``LocalDockerSandbox`` (alpine for portability — Kali isn't required
to demonstrate the loop), the ``BashTool`` running real ``echo`` /
``sh -c`` commands inside the sandbox, the audit chain, the
``submit_report`` tool, the trajectory finalisation.

The Juice Shop lab target is *not* required for this smoke; the
sandbox runs `echo` / `cat /etc/os-release` to demonstrate the
round-trip. A subsequent live integration with a model + the lab
target lands when M1.4's nmap-against-scanme model is ported to
the agent loop (M1.10 / Phase 2).

Gated on ``JINZO_INTEGRATION=1`` and a reachable docker daemon, per
the existing ``tests/integration/conftest.py`` policy.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from audit.log import verify_chain
from jinzo.core.agent import Agent
from jinzo.core.budget import Budget
from jinzo.core.scope import Scope
from jinzo.core.trajectory import read_trajectory
from jinzo.llm.client import CompletionResult, ToolCall, Usage
from jinzo.sandbox.base import NetworkPolicy, ResourceLimits, SandboxSpec
from jinzo.sandbox.docker import LocalDockerSandbox
from jinzo.skills.loader import find_skill
from jinzo.tools.bash import BashTool
from jinzo.tools.registry import ToolRegistry
from jinzo.tools.submit_report import SubmitReportTool

pytestmark = pytest.mark.integration


# ─── Scripted fake LLM ───────────────────────────────────────────


@dataclass
class _ScriptedClient:
    model: str = "fake/integration"
    fallbacks: list[str] = field(default_factory=list)
    turns: list[CompletionResult] = field(default_factory=list)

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
        if not self.turns:
            raise AssertionError("scripted client exhausted")
        return self.turns.pop(0)

    async def complete(self, *args: Any, **kwargs: Any) -> CompletionResult:
        return await self.tool_call_round(*args, **kwargs)


def _turn(tool_calls: list[ToolCall], finish_reason: str = "tool_calls") -> CompletionResult:
    return CompletionResult(
        content="",
        tool_calls=tool_calls,
        finish_reason=finish_reason,
        usage=Usage(prompt_tokens=10, completion_tokens=20, total_tokens=30),
        cost_usd=0.0,
        model="fake/integration",
        response_id=tool_calls[0].id if tool_calls else "0",
    )


def _tc(name: str, args: dict[str, Any], call_id: str) -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=args, arguments_raw=json.dumps(args))


# ─── The smoke ────────────────────────────────────────────────────


REPO_ROOT = Path(__file__).resolve().parents[2]
"""Resolved at module import time so the fast-path filesystem traversal
doesn't run inside the async test body (ASYNC240)."""


async def test_recon_broad_loop_runs_against_real_sandbox(
    tmp_path: Path,
    integration_image: str,
) -> None:
    """End-to-end: the recon-broad skill, two real bash calls, a
    submit_report — everything below the LLM is the real harness."""
    skill = find_skill("recon-broad", search_paths=(REPO_ROOT / "skills",))

    scope = Scope(cidrs=(), hosts=("*",))
    spec = SandboxSpec(
        backend="docker",
        image=integration_image,
        network=NetworkPolicy.deny_all(),
        resources=ResourceLimits(memory_mb=256, cpus=1.0, pids=128, tmpfs_mb=64),
    )

    registry = ToolRegistry()
    # The recon-broad SKILL.md whitelists subfinder/httpx/nmap/sh/cat — we
    # don't have those in alpine, so the integration smoke uses ``echo``
    # and ``cat`` (already in alpine) by widening the whitelist locally.
    registry.register(BashTool(scope, allowed_binaries=["echo", "cat", "sh"]))  # type: ignore[arg-type]
    registry.register(SubmitReportTool())  # type: ignore[arg-type]

    client = _ScriptedClient(
        turns=[
            _turn([_tc("bash", {"argv": ["echo", "api.lab.local"]}, "t1")]),
            _turn(
                [
                    _tc(
                        "bash",
                        {"argv": ["sh", "-c", "echo http://lab.local/ 200 OWASP_JuiceShop"]},
                        "t2",
                    )
                ]
            ),
            _turn(
                [
                    _tc(
                        "submit_report",
                        {
                            "report": {
                                "target_scope": ["lab.local"],
                                "subdomains": [
                                    {"name": "api.lab.local", "source": "echo"}
                                ],
                                "live_hosts": [
                                    {
                                        "host": "lab.local",
                                        "url": "http://lab.local/",
                                        "status_code": 200,
                                        "title": "OWASP Juice Shop",
                                        "tech": [],
                                    }
                                ],
                                "open_ports": [],
                                "notes": "smoke",
                            }
                        },
                        "t3",
                    )
                ]
            ),
        ]
    )

    runs_root = tmp_path / "runs"
    a = Agent(client, runs_root=runs_root)  # type: ignore[arg-type]

    async with LocalDockerSandbox(spec) as sandbox:
        result = await a.run_with_skill(
            "enumerate lab.local",
            skill=skill,
            sandbox=sandbox,
            tool_registry=registry,
            budget=Budget(max_steps=10, max_cost_usd=1.00),
            max_iterations=8,
        )

    assert result.outcome == "success"
    assert result.termination_reason == "submitted_report"
    assert result.outcome_kind == "recon_report"
    assert result.outcome_details is not None
    assert result.outcome_details["target_scope"] == ["lab.local"]
    assert result.outcome_details["subdomains"][0]["name"] == "api.lab.local"

    # Audit chain verifies — every entry's hash + signature checks out.
    audit_dir = runs_root / result.trajectory_id / "audit"
    ok, errors = verify_chain(audit_dir)
    assert ok, errors

    # Trajectory record carries the typed outcome.
    traj = read_trajectory(runs_root / result.trajectory_id / "trajectory")
    assert traj.outcome_kind == "recon_report"
    assert traj.outcome_details is not None
    assert traj.outcome_details["live_hosts"][0]["title"] == "OWASP Juice Shop"
