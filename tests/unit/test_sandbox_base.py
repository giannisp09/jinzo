"""Unit tests for :mod:`jinzo.sandbox.base` — protocol + scope guard."""

from __future__ import annotations

import pytest

from jinzo.sandbox.base import (
    NetworkPolicy,
    ResourceLimits,
    Sandbox,
    SandboxSpec,
    ScopeViolation,
    assert_safe_inside_path,
)
from jinzo.sandbox.docker import LocalDockerSandbox

# ── NetworkPolicy ────────────────────────────────────────────────


def test_default_network_policy_is_deny_all() -> None:
    policy = NetworkPolicy()
    assert policy.mode == "deny"
    assert policy.cidrs == ()
    assert policy.hosts == ()


def test_deny_all_factory() -> None:
    assert NetworkPolicy.deny_all() == NetworkPolicy(mode="deny")


def test_allow_factory_requires_target() -> None:
    with pytest.raises(ValueError, match="at least one CIDR or host"):
        NetworkPolicy.allow()


def test_allow_factory_normalises() -> None:
    policy = NetworkPolicy.allow(cidrs=["10.0.0.0/8"], hosts=["scope.example.com"])
    assert policy.mode == "allowlist"
    assert policy.cidrs == ("10.0.0.0/8",)
    assert policy.hosts == ("scope.example.com",)


# ── ResourceLimits ───────────────────────────────────────────────


def test_resource_limits_defaults_are_tight() -> None:
    """Sanity check — the defaults must be conservative.

    Catches accidental loosening of the M1.1 invariants by future
    refactors. If a real engagement needs more, override per-skill.
    """
    r = ResourceLimits()
    assert r.memory_mb <= 4096
    assert r.cpus <= 4.0
    assert r.pids <= 1024
    assert r.tmpfs_mb <= 1024


# ── SandboxSpec defaults ────────────────────────────────────────


def test_sandbox_spec_defaults_to_layer_a_hardening() -> None:
    spec = SandboxSpec(backend="docker", image="kali:test")
    assert spec.layer == "A"
    assert spec.read_only_root is True
    assert spec.no_new_privileges is True
    assert spec.drop_all_capabilities is True
    assert spec.capabilities == ()
    assert spec.network.mode == "deny"


# ── Path safety ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "/work",
        "/work/output.json",
        "/tmp/scan.xml",
        "/etc/hosts",
        "/var/log/nmap.log",
    ],
)
def test_assert_safe_inside_path_accepts_clean_paths(path: str) -> None:
    assert assert_safe_inside_path(path) == path


@pytest.mark.parametrize(
    "path",
    [
        "",
        "relative/path",
        "/work/../etc/passwd",
        "/work/./secret",
        "/work/with spaces",
        "/work/$(id)",
        "/work\x00null",
        "/work/`id`",
    ],
)
def test_assert_safe_inside_path_rejects_dangerous(path: str) -> None:
    with pytest.raises(ScopeViolation):
        assert_safe_inside_path(path)


# ── Protocol conformance ────────────────────────────────────────


def test_local_docker_satisfies_protocol() -> None:
    """``LocalDockerSandbox`` must structurally satisfy
    :class:`jinzo.sandbox.base.Sandbox` so the harness can depend on
    the protocol alone.
    """
    sb = LocalDockerSandbox(SandboxSpec(backend="docker", image="kali:test"))
    assert isinstance(sb, Sandbox)
