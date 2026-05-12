"""Live integration tests for :class:`jinzo.tools.bash.BashTool`.

Two scenarios:

1. **No-network smoke** — a ``bash`` call inside the M1.1 hardened
   sandbox (``--network=none``). Verifies the round trip:
   :class:`BashTool` → sandbox → :class:`BashOutput` carrying the
   sandbox-emitted ``output_hash``. Re-derives the hash from the
   recorded bytes to prove the binding is meaningful.

2. **Network smoke (M1.4 done-when)** — runs
   ``nmap -sV -oX - scanme.nmap.org`` *through ``bash``* inside a
   sandbox with ``NetworkPolicy.allow(hosts=["scanme.nmap.org"])``
   and the ``NET_RAW`` capability. Skipped when the host has no
   outbound TCP to scanme.nmap.org or when ``nmap`` is not present
   in the integration image.

Both tests are gated on ``JINZO_INTEGRATION=1`` and a reachable
docker daemon.
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import subprocess

import pytest

from jinzo.core.budget import Budget
from jinzo.core.scope import Scope
from jinzo.sandbox.base import (
    NetworkPolicy,
    ResourceLimits,
    SandboxSpec,
    ScopeViolation,
)
from jinzo.sandbox.docker import LocalDockerSandbox
from jinzo.tools.base import ToolCallContext
from jinzo.tools.bash import BashInput, BashTool

pytestmark = pytest.mark.integration

NMAP_IMAGE = "instrumentisto/nmap:7.94"
"""Tiny nmap-only image (~30 MB) for the network smoke. Avoids
pulling all of Kali for what is fundamentally one tool exec."""


# ─── No-network smoke ──────────────────────────────────────────


async def test_bash_echo_round_trips_through_sandbox(
    integration_image: str,
) -> None:
    spec = SandboxSpec(backend="docker", image=integration_image)
    scope = Scope(cidrs=(), hosts=("*",))
    tool = BashTool(scope)
    budget = Budget()

    async with LocalDockerSandbox(spec) as sb:
        ctx = ToolCallContext(sandbox=sb, budget=budget, audit_step_id=0)
        out = await tool.run(BashInput(argv=["echo", "jinzo"]), ctx)

    assert out.exit_code == 0
    assert "jinzo" in out.stdout
    assert out.timed_out is False
    assert out.cmd == ("echo", "jinzo")
    assert budget.tool_calls == 1


async def test_bash_output_hash_re_derives_from_recorded_bytes(
    integration_image: str,
) -> None:
    """The anti-soliloquy contract: the sandbox-emitted hash equals
    ``sha256(stdout || stderr || str(exit_code))`` over the bytes
    the kernel saw. A replay verifier re-derives this from recorded
    blobs to reject any fabricated observation."""
    spec = SandboxSpec(backend="docker", image=integration_image)
    tool = BashTool(Scope(cidrs=(), hosts=("*",)))
    budget = Budget()

    async with LocalDockerSandbox(spec) as sb:
        ctx = ToolCallContext(sandbox=sb, budget=budget, audit_step_id=0)
        out = await tool.run(
            BashInput(argv=["sh", "-c", "echo out; echo err >&2; exit 7"]),
            ctx,
        )

    # We don't have the *bytes* on the BashOutput (they're decoded);
    # for this assertion we re-run the same exec and rebuild from
    # the ProcessResult's raw bytes. That's the path replay takes.
    async with LocalDockerSandbox(spec) as sb:
        raw = await sb.exec(["sh", "-c", "echo out; echo err >&2; exit 7"])

    h = hashlib.sha256()
    h.update(raw.stdout)
    h.update(raw.stderr)
    h.update(str(raw.exit_code).encode("ascii"))
    assert raw.output_hash == "sha256:" + h.hexdigest()
    assert out.exit_code == raw.exit_code  # 7
    assert out.exit_code == 7


# ─── Network smoke — nmap → scanme.nmap.org ──────────────────


def _scanme_reachable_from_host() -> bool:
    """Quick host-side probe before pulling the nmap image."""
    return (
        subprocess.run(
            ["sh", "-c", "nc -z -w 3 scanme.nmap.org 80"],
            check=False,
            capture_output=True,
            timeout=10,
        ).returncode
        == 0
    )


@pytest.fixture(scope="module")
def nmap_image_pulled() -> str:
    if not shutil.which("docker"):
        pytest.skip("docker not available")
    if not _scanme_reachable_from_host():
        pytest.skip("scanme.nmap.org not reachable from this host")
    pull = subprocess.run(
        ["docker", "pull", NMAP_IMAGE],
        check=False,
        capture_output=True,
        timeout=300,
    )
    if pull.returncode != 0:
        pytest.skip(f"could not pull {NMAP_IMAGE}: {pull.stderr.decode(errors='replace')[:200]}")
    return NMAP_IMAGE


async def test_bash_runs_nmap_against_scanme(nmap_image_pulled: str) -> None:
    """M1.4 done-when: live nmap -sV -oX - scanme.nmap.org through
    the bash tool, inside the hardened sandbox, with engagement
    scope set to scanme.nmap.org and only that host.
    """
    spec = SandboxSpec(
        backend="docker",
        image=nmap_image_pulled,
        capabilities=("NET_RAW",),
        network=NetworkPolicy.allow(hosts=["scanme.nmap.org"]),
        # nmap is fine on tight resources, but bump pids since it
        # spawns a worker pool.
        resources=ResourceLimits(memory_mb=512, cpus=2.0, pids=512, tmpfs_mb=128),
    )
    scope = Scope.parse(cidrs=[], hosts=["scanme.nmap.org"])
    tool = BashTool(scope)
    budget = Budget(max_cost_usd=0.0, max_tool_calls=4)
    # ``max_cost_usd=0`` is fine here — bash doesn't charge cost.

    async with LocalDockerSandbox(spec) as sb:
        ctx = ToolCallContext(sandbox=sb, budget=budget, audit_step_id=0)
        # Scan two well-known ports only — keeps the test fast and
        # gentle on scanme.
        out = await asyncio.wait_for(
            tool.run(
                BashInput(
                    argv=[
                        "nmap",
                        "-Pn",
                        "-sV",
                        "-p",
                        "22,80",
                        "-oX",
                        "-",
                        "scanme.nmap.org",
                    ],
                    timeout_s=120,
                ),
                ctx,
            ),
            timeout=180,
        )

    text = out.stdout
    # nmap -oX emits XML; we don't parse, just assert structural
    # markers that prove the call actually reached the target and
    # produced the canonical output.
    assert "<nmaprun" in text, f"nmap XML missing; out={text[:500]!r}"
    assert "scanme.nmap.org" in text, f"target host not in nmap report: {text[:500]!r}"
    assert out.exit_code == 0
    assert out.output_hash.startswith("sha256:")
    assert budget.tool_calls == 1


async def test_bash_refuses_out_of_scope_nmap_target(integration_image: str) -> None:
    """If the model tries to nmap a host outside engagement scope,
    the bash tool refuses *before* hitting the sandbox — proving the
    scope gate is the first line of defence even when the sandbox
    is configured permissively (``NetworkPolicy.allow``).
    """
    spec = SandboxSpec(
        backend="docker",
        image=integration_image,
        capabilities=("NET_RAW",),
        network=NetworkPolicy.allow(hosts=["scanme.nmap.org"]),
    )
    scope = Scope.parse(cidrs=[], hosts=["scanme.nmap.org"])
    tool = BashTool(scope)
    budget = Budget()

    async with LocalDockerSandbox(spec) as sb:
        ctx = ToolCallContext(sandbox=sb, budget=budget, audit_step_id=0)
        with pytest.raises(ScopeViolation, match=r"evil\.example\.com"):
            await tool.run(
                BashInput(argv=["nmap", "-sV", "evil.example.com"]),
                ctx,
            )
    # Sandbox stayed clean — no calls to charge against the budget.
    assert budget.tool_calls == 0
