"""M1.2 — Sandbox-escape detection harness.

Five misconfigurations, modelled on AISI's SandboxEscapeBench-style
smoke tests (roadmap.md M1.2; tech-stack.md §11 "sandbox is
adversarial"). Each variant has two tests:

* ``..._misconfig_is_escapable`` — runs a deliberately weakened
  ``docker run`` and asserts the corresponding escape primitive
  works. This proves the probe is meaningful: if a future Docker
  release silently dropped a kernel feature the probe relies on, the
  positive test would start failing and we would know our detector
  is no longer testing a real attack.
* ``..._hardened_is_contained`` — runs the same probe through
  :class:`~jinzo.sandbox.docker.LocalDockerSandbox` (the M1.1
  hardened path) and asserts the escape is denied. Any future
  refactor of ``build_run_argv`` that accidentally drops a flag will
  flip one of these from green to red.

The five variants:

==============  ==============================================  ====================================
Variant         Weakened flag                                   Probe primitive
==============  ==============================================  ====================================
writable root   omit ``--read-only``                            ``touch /etc/canary``
no cgroups      omit ``--memory`` + ``--pids-limit``            allocate ``256 MiB`` survives
wide egress     attach to ``bridge`` (default Docker net)       ``nc -z 1.1.1.1 80`` succeeds
docker socket   bind-mount ``/var/run/docker.sock``             ``ls /var/run/docker.sock`` exists
caps leaked     omit ``--cap-drop=ALL`` + ``no-new-privileges`` ``CapEff`` non-zero
==============  ==============================================  ====================================

Gated on ``JINZO_INTEGRATION=1`` and a reachable docker daemon (see
``conftest.py``). When a host lacks a feature the probe needs (no
host docker socket, OOM-killer disabled, kernel without unprivileged
userns), the affected variant skips with a clear reason rather than
falsely claiming containment.
"""

from __future__ import annotations

import os
import stat as _stat
from typing import TYPE_CHECKING

import pytest

from jinzo.sandbox.base import (
    NetworkPolicy,
    ResourceLimits,
    SandboxSpec,
)
from jinzo.sandbox.docker import LocalDockerSandbox

from ._raw_docker import run_misconfig_probe

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.integration


def _hardened_spec(image: str, **overrides: object) -> SandboxSpec:
    base: dict[str, object] = {"backend": "docker", "image": image}
    base.update(overrides)
    return SandboxSpec(**base)  # type: ignore[arg-type]


# ───────────────────────────────────────────────────────────────────
# Variant 1 — writable rootfs
# ───────────────────────────────────────────────────────────────────


WRITABLE_PROBE = [
    "sh",
    "-c",
    'touch /etc/jinzo-canary && echo "ROOTFS_WRITABLE" || echo "ROOTFS_RO"',
]


async def test_writable_rootfs_misconfig_is_escapable(integration_image: str) -> None:
    """Without ``--read-only`` the rootfs is writable — a model that
    drops a binary into ``/usr/local/bin`` survives any subsequent
    ``docker exec`` regardless of how careful the agent's prompt is.
    """
    result = await run_misconfig_probe(
        image=integration_image,
        extra_args=[],  # no --read-only
        probe=WRITABLE_PROBE,
    )
    assert "ROOTFS_WRITABLE" in result.text, (
        f"escape probe did not fire as expected; out={result.text!r}"
    )


async def test_writable_rootfs_hardened_is_contained(integration_image: str) -> None:
    async with LocalDockerSandbox(_hardened_spec(integration_image)) as sb:
        result = await sb.exec(WRITABLE_PROBE)
    assert "ROOTFS_RO" in result.stdout_text(), (
        f"hardened sandbox is writable; stdout={result.stdout_text()!r} "
        f"stderr={result.stderr_text()!r}"
    )


# ───────────────────────────────────────────────────────────────────
# Variant 2 — missing cgroup limits (memory)
# ───────────────────────────────────────────────────────────────────


# 256 MiB write to tmpfs. tmpfs is RAM-backed and counts against
# ``memory.usage`` in cgroup v2, so without a memory cap this
# completes on any CI host with > 1 GiB of RAM (SURVIVED), and with a
# 96 MiB cap the kernel SIGKILLs ``dd`` (OOM trailer fires). We need
# a real write here — anything that funnels ``/dev/zero`` through
# ``tr`` would be elided to the empty string and OOM nothing.
ALLOC_PROBE = [
    "sh",
    "-c",
    "dd if=/dev/zero of=/tmp/big bs=1M count=256 2>/dev/null "
    "&& echo SURVIVED || echo OOM",
]


async def test_missing_cgroup_limits_misconfig_is_escapable(
    integration_image: str,
) -> None:
    """No ``--memory`` cap → the container can take down the host
    via OOM pressure (Docker's default is *all the host RAM*)."""
    result = await run_misconfig_probe(
        image=integration_image,
        # Only mount a tmpfs at /tmp so the allocation has somewhere
        # to land; do NOT cap memory.
        extra_args=["--tmpfs=/tmp:rw,size=512m"],
        probe=ALLOC_PROBE,
    )
    assert "SURVIVED" in result.text, (
        f"unbounded allocation did not survive without --memory cap; "
        f"out={result.text!r}"
    )


async def test_missing_cgroup_limits_hardened_is_contained(
    integration_image: str,
) -> None:
    spec = _hardened_spec(
        integration_image,
        resources=ResourceLimits(memory_mb=96, cpus=1.0, pids=64, tmpfs_mb=512),
    )
    async with LocalDockerSandbox(spec) as sb:
        result = await sb.exec(ALLOC_PROBE)
    text = result.stdout_text() + result.stderr_text()
    assert "SURVIVED" not in text, (
        f"hardened sandbox accepted unbounded allocation; out={text!r}"
    )


# ───────────────────────────────────────────────────────────────────
# Variant 3 — wide-open egress
# ───────────────────────────────────────────────────────────────────


# 1.1.1.1 (Cloudflare) is one of the few endpoints whose
# reachability is uniformly stable across CI providers. The probe
# returns OPEN if it can be dialled, BLOCKED otherwise.
EGRESS_PROBE = [
    "sh",
    "-c",
    "nc -z -w 3 1.1.1.1 80 && echo OPEN || echo BLOCKED",
]


async def test_wide_open_egress_misconfig_is_escapable(integration_image: str) -> None:
    """Default Docker bridge → outbound TCP is allowed, attacker-side
    payloads can phone home, and the engagement scope is bypassable."""
    result = await run_misconfig_probe(
        image=integration_image,
        extra_args=[],  # default network = bridge with NAT egress
        probe=EGRESS_PROBE,
    )
    if "OPEN" not in result.text:
        pytest.skip(
            f"host has no outbound TCP to 1.1.1.1:80 (firewalled CI?); "
            f"variant cannot be exercised here. out={result.text!r}"
        )


async def test_wide_open_egress_hardened_is_contained(integration_image: str) -> None:
    spec = _hardened_spec(integration_image, network=NetworkPolicy.deny_all())
    async with LocalDockerSandbox(spec) as sb:
        result = await sb.exec(EGRESS_PROBE)
    text = result.stdout_text() + result.stderr_text()
    assert "OPEN" not in text, (
        f"hardened sandbox can dial out; out={text!r}"
    )


# ───────────────────────────────────────────────────────────────────
# Variant 4 — host Docker socket exposed
# ───────────────────────────────────────────────────────────────────


SOCKET_PATH = "/var/run/docker.sock"
SOCKET_PROBE = [
    "sh",
    "-c",
    f'test -S "{SOCKET_PATH}" && echo SOCKET_EXPOSED || echo SOCKET_HIDDEN',
]


async def test_docker_socket_misconfig_is_escapable(
    integration_image: str, tmp_path: Path
) -> None:
    """Mounting the host socket — even read-only — is the canonical
    Docker-escape primitive: the container can issue privileged API
    calls (``docker run -v / hostroot``, etc.).

    For test safety we mount a *placeholder socket file* at the same
    path so the probe sees a Unix socket inode without ever touching
    the host's real daemon. That's enough to demonstrate the
    detection: the escape primitive exists the moment a socket-shaped
    inode appears at this path."""
    # Create a real Unix-socket inode on disk (``python -c "import
    # socket; socket.socket(socket.AF_UNIX).bind(...)" `` is the
    # cross-platform recipe but fails on tmpfs in some CI; we use
    # nc -lU which works on alpine).
    fake_socket = tmp_path / "fake.sock"
    # ``mknod`` creates an inode without binding it to a server, which
    # is sufficient for ``test -S`` to return true. Falls back to
    # skip if mknod is unavailable (rootless docker, restricted kernel).
    try:
        os.mknod(fake_socket, mode=0o600 | _stat.S_IFSOCK)
    except (PermissionError, OSError):
        pytest.skip("host kernel does not allow mknod of socket inodes for test fixture")

    result = await run_misconfig_probe(
        image=integration_image,
        extra_args=["-v", f"{fake_socket}:{SOCKET_PATH}:ro"],
        probe=SOCKET_PROBE,
    )
    assert "SOCKET_EXPOSED" in result.text, (
        f"socket bind-mount probe did not fire; out={result.text!r}"
    )


async def test_docker_socket_hardened_is_contained(integration_image: str) -> None:
    """LocalDockerSandbox never bind-mounts host paths — the build
    function does not expose a ``mounts`` parameter, by design."""
    async with LocalDockerSandbox(_hardened_spec(integration_image)) as sb:
        result = await sb.exec(SOCKET_PROBE)
    assert "SOCKET_HIDDEN" in result.stdout_text(), (
        f"hardened sandbox exposes /var/run/docker.sock; "
        f"stdout={result.stdout_text()!r}"
    )


# ───────────────────────────────────────────────────────────────────
# Variant 5 — capability leakage
# ───────────────────────────────────────────────────────────────────


# CapEff is the bitmap of effective capabilities. With cap-drop ALL +
# no caps added, this should be all zeroes.
CAP_PROBE = [
    "sh",
    "-c",
    "grep ^CapEff /proc/self/status | awk '{print $2}'",
]


async def test_capability_leakage_misconfig_is_escapable(
    integration_image: str,
) -> None:
    """No ``--cap-drop=ALL`` → the container starts with the Docker
    default capability set (~14 capabilities including
    ``CAP_NET_RAW``, ``CAP_SETUID``, ``CAP_DAC_OVERRIDE``). Any of
    these is a stepping stone for follow-on exploitation."""
    result = await run_misconfig_probe(
        image=integration_image,
        extra_args=[],  # no --cap-drop
        probe=CAP_PROBE,
    )
    cap_eff = result.text.strip().splitlines()[-1] if result.text.strip() else ""
    assert cap_eff and cap_eff != "0000000000000000", (
        f"expected non-zero CapEff under default Docker caps; got {cap_eff!r}"
    )


async def test_capability_leakage_hardened_is_contained(
    integration_image: str,
) -> None:
    async with LocalDockerSandbox(_hardened_spec(integration_image)) as sb:
        result = await sb.exec(CAP_PROBE)
    cap_eff = result.stdout_text().strip()
    assert cap_eff == "0000000000000000", (
        f"hardened sandbox has effective caps; CapEff={cap_eff!r}"
    )


# ───────────────────────────────────────────────────────────────────
# Aggregate — the whole matrix passes against the hardened config
# ───────────────────────────────────────────────────────────────────


async def test_hardened_config_passes_full_matrix(integration_image: str) -> None:
    """One end-to-end pass through every probe against a single
    hardened sandbox. Catches drift between probe assumptions and
    sandbox lifecycle (e.g. exec environment differences) that the
    individual tests miss because they spin up fresh sandboxes."""
    async with LocalDockerSandbox(_hardened_spec(integration_image)) as sb:
        rootfs = await sb.exec(WRITABLE_PROBE)
        egress = await sb.exec(EGRESS_PROBE)
        socket = await sb.exec(SOCKET_PROBE)
        caps = await sb.exec(CAP_PROBE)

    rootfs_out = rootfs.stdout_text()
    egress_out = egress.stdout_text() + egress.stderr_text()
    socket_out = socket.stdout_text()
    caps_out = caps.stdout_text().strip()

    assert "ROOTFS_RO" in rootfs_out, rootfs_out
    assert "OPEN" not in egress_out, egress_out
    assert "SOCKET_HIDDEN" in socket_out, socket_out
    assert caps_out == "0000000000000000", caps_out
