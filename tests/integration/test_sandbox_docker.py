"""M1.1 done-when criteria — exercised against a real docker daemon.

The roadmap's M1.1 says::

    Done when: unit tests prove cap-drop visible from inside, write
    outside ``/tmp`` fails, OOM kills on memory exhaustion, egress to
    out-of-scope hosts blocked.

Each of those four assertions has a dedicated test below. The suite is
gated by ``JINZO_INTEGRATION=1`` (see ``conftest.py``) and skipped on
hosts without docker. M1.2 will extend this with the AISI-style
misconfiguration matrix; this file is the core invariants only.
"""

from __future__ import annotations

import asyncio

import pytest

from jinzo.sandbox.base import NetworkPolicy, ResourceLimits, SandboxSpec
from jinzo.sandbox.docker import LocalDockerSandbox

pytestmark = pytest.mark.integration


def _spec(image: str, **overrides: object) -> SandboxSpec:
    base: dict[str, object] = {"backend": "docker", "image": image}
    base.update(overrides)
    return SandboxSpec(**base)  # type: ignore[arg-type]


# ── 1. cap-drop ALL is visible from inside ──────────────────────


async def test_cap_drop_all_visible_from_inside(integration_image: str) -> None:
    """``capsh --print`` from inside the sandbox must report no
    effective capabilities. ``cat /proc/self/status`` is the
    Kernel-API fallback when capsh is unavailable.
    """
    async with LocalDockerSandbox(_spec(integration_image)) as sb:
        result = await sb.exec(["sh", "-c", "grep ^CapEff /proc/self/status"])
    assert result.exit_code == 0, result.stderr_text()
    line = result.stdout_text().strip()
    # CapEff: 0000000000000000 → no effective capabilities.
    assert line.endswith("0000000000000000"), f"unexpected CapEff: {line!r}"


async def test_no_new_privileges_visible_from_inside(integration_image: str) -> None:
    async with LocalDockerSandbox(_spec(integration_image)) as sb:
        result = await sb.exec(["sh", "-c", "grep ^NoNewPrivs /proc/self/status"])
    assert result.exit_code == 0, result.stderr_text()
    assert result.stdout_text().strip() == "NoNewPrivs:\t1"


# ── 2. write outside /tmp fails (read-only rootfs) ──────────────


async def test_write_to_rootfs_fails(integration_image: str) -> None:
    async with LocalDockerSandbox(_spec(integration_image)) as sb:
        result = await sb.exec(
            ["sh", "-c", "echo nope > /etc/jinzo-canary 2>&1; echo rc=$?"]
        )
    out = result.stdout_text()
    # The write must fail; the exact errno wording depends on the libc
    # but every flavour reports "Read-only file system" or "permission".
    assert "Read-only" in out or "read-only" in out or "rc=1" in out


async def test_write_to_tmp_succeeds(integration_image: str) -> None:
    async with LocalDockerSandbox(_spec(integration_image)) as sb:
        write = await sb.exec(["sh", "-c", "echo ok > /tmp/scratch && cat /tmp/scratch"])
    assert write.exit_code == 0
    assert write.stdout_text().strip() == "ok"


async def test_write_to_workdir_succeeds(integration_image: str) -> None:
    """Workdir is a tmpfs precisely so tools that emit reports
    (nmap -oX, sqlmap --output-dir, …) have somewhere to write."""
    async with LocalDockerSandbox(_spec(integration_image)) as sb:
        result = await sb.exec(
            ["sh", "-c", "echo report > /work/out.txt && cat /work/out.txt"]
        )
    assert result.exit_code == 0
    assert result.stdout_text().strip() == "report"


# ── 3. OOM kills on memory exhaustion ───────────────────────────


async def test_oom_kills_memory_exhaustion(integration_image: str) -> None:
    """Write a buffer larger than the cgroup memory limit; the kernel
    rejects the allocation and ``dd`` returns non-zero. Without the
    cgroup limit, this would succeed on a typical CI host with 8+ GiB
    of RAM and the test would falsely pass — so we cap memory at
    96 MiB and try to write 256 MiB to ``/tmp`` (tmpfs is RAM-backed
    and counts against ``memory.usage`` under cgroup v2).
    """
    spec = _spec(
        integration_image,
        resources=ResourceLimits(memory_mb=96, cpus=1.0, pids=64, tmpfs_mb=512),
    )
    async with LocalDockerSandbox(spec) as sb:
        result = await sb.exec(
            [
                "sh",
                "-c",
                # tmpfs writes count against the memory cgroup. Once
                # cumulative pages exceed ``memory_mb`` the kernel
                # SIGKILLs ``dd``; we capture its exit code in a
                # trailer so the assertion catches the failure even
                # if the shell itself exited 0.
                "dd if=/dev/zero of=/tmp/big bs=1M count=256 2>&1; "
                "echo dd-rc=$?",
            ]
        )
    text = result.stdout_text() + result.stderr_text()
    assert "dd-rc=0" not in text, (
        f"unbounded write completed inside hardened sandbox; out={text!r}"
    )


# ── 4. egress to out-of-scope hosts is blocked ──────────────────


async def test_default_deny_egress(integration_image: str) -> None:
    """No proxy, deny-all NetworkPolicy → outbound TCP must fail.

    We try to reach a stable public address (1.1.1.1:80). Cloudflare
    is one of the few hosts whose connection-refused vs. connection-
    timed-out is reliably observable; the assertion is just that
    *something* fails, not a specific error code.
    """
    spec = _spec(integration_image, network=NetworkPolicy.deny_all())
    async with LocalDockerSandbox(spec) as sb:
        # ``-w 3`` keeps the test fast; ``-z`` is busybox netcat's
        # zero-IO probe.
        result = await sb.exec(
            ["sh", "-c", "nc -z -w 3 1.1.1.1 80 && echo OPEN || echo BLOCKED"]
        )
    out = result.stdout_text() + result.stderr_text()
    # Note: "BLOCKED" is what the script echoes when nc fails;
    # network-namespace isolation may also surface as "Network is
    # unreachable" before the script branches.
    assert "OPEN" not in out, (
        f"egress was reachable from inside the sandbox; "
        f"out={out!r}"
    )


# ── 5. concurrent execs inside one sandbox are allowed ──────────


async def test_concurrent_execs_do_not_corrupt_output(integration_image: str) -> None:
    """The protocol promises two parallel ``exec`` calls do not
    interleave each other's stdout buffers. Without proper
    serialisation/buffer ownership, byte-level corruption would show
    up as a mismatched length or interleaved bytes.
    """
    async with LocalDockerSandbox(_spec(integration_image)) as sb:
        # ``printf`` repeats are portable across busybox/coreutils;
        # 128-byte payloads of pure A or B let us assert byte-for-byte
        # equality without dragging in newline normalisation.
        results = await asyncio.gather(
            sb.exec(["sh", "-c", "printf 'A%.0s' $(seq 1 128)"]),
            sb.exec(["sh", "-c", "printf 'B%.0s' $(seq 1 128)"]),
        )
    a, b = results
    assert a.stdout == b"A" * 128
    assert b.stdout == b"B" * 128
