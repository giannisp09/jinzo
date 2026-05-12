"""Integration smoke for M1.8 — single-target deep enumeration via the
``recon-narrow`` skill.

Mirrors ``test_recon_broad_lab.py`` end-to-end and on purpose: M1.8's
done-when says "the skill loader accepts both shapes (scope-broad and
single-target) without special-casing in ``loader.py``". Running the
*same* multi-turn loop against the *same* sandbox abstraction with
*nothing changed* except the skill name and the scripted turns is the
proof.

As with the broad smoke, the LLM is scripted (deterministic fake) and
the alpine sandbox runs ``echo`` / ``sh -c`` rather than real nmap —
the lab target with real binaries lands when we wire a live model.
The scripted turns reflect the recon-narrow report shape: one host in
``target_scope``, no subdomains, populated ``open_ports`` with
service/version/banner depth.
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


async def test_recon_narrow_loop_runs_against_real_sandbox(
    tmp_path: Path,
    integration_image: str,
) -> None:
    """End-to-end: the recon-narrow skill, two real bash calls, a
    submit_report — the same harness path as recon-broad, exercising
    the single-target ReconReport shape (one host, no subdomains,
    populated open_ports with depth)."""
    skill = find_skill("recon-narrow", search_paths=(REPO_ROOT / "skills",))

    scope = Scope(cidrs=(), hosts=("*",))
    spec = SandboxSpec(
        backend="docker",
        image=integration_image,
        network=NetworkPolicy.deny_all(),
        resources=ResourceLimits(memory_mb=256, cpus=1.0, pids=128, tmpfs_mb=64),
    )

    registry = ToolRegistry()
    # The recon-narrow SKILL.md whitelists nmap/ncat/sh/cat — alpine
    # ships none of those, so the smoke widens locally to echo/sh/cat
    # (the recon-broad smoke does the same; the assertion is on the
    # loop shape, not on the binary set).
    registry.register(BashTool(scope, allowed_binaries=["echo", "cat", "sh"]))  # type: ignore[arg-type]
    registry.register(SubmitReportTool())  # type: ignore[arg-type]

    client = _ScriptedClient(
        turns=[
            # Stage 1 stand-in: pretend nmap returned one open port.
            _turn(
                [
                    _tc(
                        "bash",
                        {
                            "argv": [
                                "sh",
                                "-c",
                                "echo 'PORT 3000/tcp open http Node.js Express'",
                            ]
                        },
                        "t1",
                    )
                ]
            ),
            # Stage 3 stand-in: pretend ncat banner-pulled the port.
            _turn(
                [
                    _tc(
                        "bash",
                        {
                            "argv": [
                                "sh",
                                "-c",
                                "echo 'HTTP/1.1 200 OK\nX-Powered-By: Express'",
                            ]
                        },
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
                                "target_scope": ["juice.lab.local"],
                                "subdomains": [],
                                "live_hosts": [
                                    {
                                        "host": "juice.lab.local",
                                        "url": "http://juice.lab.local:3000/",
                                        "status_code": 200,
                                        "title": "OWASP Juice Shop",
                                        "tech": ["Express"],
                                    }
                                ],
                                "open_ports": [
                                    {
                                        "host": "juice.lab.local",
                                        "port": 3000,
                                        "protocol": "tcp",
                                        "service": "http",
                                        "version": "Node.js Express framework",
                                        "banner": (
                                            "HTTP/1.1 200 OK\n"
                                            "X-Powered-By: Express"
                                        ),
                                    }
                                ],
                                "notes": "http-title: OWASP Juice Shop",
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
            "deep enum juice.lab.local",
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
    # Single-target shape: exactly one entry in target_scope, no
    # subdomains, port depth on the one host.
    assert result.outcome_details["target_scope"] == ["juice.lab.local"]
    assert result.outcome_details["subdomains"] == []
    assert len(result.outcome_details["open_ports"]) == 1
    assert result.outcome_details["open_ports"][0]["version"] == (
        "Node.js Express framework"
    )

    # Audit chain verifies — every entry's hash + signature checks out.
    audit_dir = runs_root / result.trajectory_id / "audit"
    ok, errors = verify_chain(audit_dir)
    assert ok, errors

    # Trajectory record carries the typed outcome.
    traj = read_trajectory(runs_root / result.trajectory_id / "trajectory")
    assert traj.outcome_kind == "recon_report"
    assert traj.outcome_details is not None
    assert traj.outcome_details["open_ports"][0]["host"] == "juice.lab.local"
