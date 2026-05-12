"""Unit tests for :func:`jinzo.sandbox.docker.build_run_argv`.

The argv builder is pure — every hardening flag must be present in the
output, and there is no path through any combination of public methods
that produces an argv missing the M1.1 invariants. These tests are the
guardrail against silent loosening; they run on every CI invocation
(no docker required).
"""

from __future__ import annotations

import pytest

from jinzo.sandbox.base import (
    NetworkPolicy,
    ResourceLimits,
    SandboxSpec,
    SandboxStartupError,
)
from jinzo.sandbox.docker import (
    DEFAULT_NETWORK,
    build_run_argv,
    compute_output_hash,
)

CONTAINER = "jinzo-sb-test"
DEFAULT_IMAGE = "kali:test"


def _spec(**overrides: object) -> SandboxSpec:
    base: dict[str, object] = {"backend": "docker", "image": DEFAULT_IMAGE}
    base.update(overrides)
    return SandboxSpec(**base)  # type: ignore[arg-type]


# ── Mandatory hardening flags ────────────────────────────────────


def test_argv_starts_with_run_and_includes_base_hardening() -> None:
    argv = build_run_argv(container_name=CONTAINER, spec=_spec())
    assert argv[0] == "run"
    for flag in (
        "--rm",
        "--detach",
        "--init",
        "--security-opt=no-new-privileges",
        "--cap-drop=ALL",
        "--read-only",
    ):
        assert flag in argv, f"missing required hardening flag: {flag}"


def test_argv_includes_container_name() -> None:
    argv = build_run_argv(container_name="myname", spec=_spec())
    idx = argv.index("--name")
    assert argv[idx + 1] == "myname"


def test_argv_uses_network_none_for_deny_policy() -> None:
    """``NetworkPolicy.deny_all`` (the default) → ``--network=none``.

    No network namespace → no egress, no DNS, no localhost peers.
    Attaching to the project bridge is only meaningful when the
    policy is allowlist mode.
    """
    argv = build_run_argv(container_name=CONTAINER, spec=_spec())
    idx = argv.index("--network")
    assert argv[idx + 1] == "none"


def test_argv_attaches_to_bridge_for_allowlist_with_proxy() -> None:
    argv = build_run_argv(
        container_name=CONTAINER,
        spec=_spec(network=NetworkPolicy.allow(hosts=["scope.example.com"])),
        proxy_url="http://proxy.jinzo.internal:8118",
    )
    idx = argv.index("--network")
    assert argv[idx + 1] == DEFAULT_NETWORK


def test_argv_attaches_to_bridge_for_allowlist_without_proxy() -> None:
    """Allowlist + no proxy_url → bridge attachment, no proxy envs.

    Used by non-HTTP tools (nmap, masscan) where ``HTTP_PROXY`` is
    irrelevant; the engagement-scope check at the tool boundary plus
    the iptables rules on the bridge are the egress gates.
    """
    argv = build_run_argv(
        container_name=CONTAINER,
        spec=_spec(network=NetworkPolicy.allow(hosts=["scanme.nmap.org"])),
    )
    idx = argv.index("--network")
    assert argv[idx + 1] == DEFAULT_NETWORK
    assert not any("HTTP_PROXY=" in a for a in argv)
    assert not any("http_proxy=" in a for a in argv)


def test_argv_refuses_deny_with_proxy() -> None:
    """deny-all + proxy_url is a contradiction; refuse to start."""
    with pytest.raises(SandboxStartupError, match="deny-all"):
        build_run_argv(
            container_name=CONTAINER,
            spec=_spec(),  # default deny
            proxy_url="http://proxy.jinzo.internal:8118",
        )


def test_argv_runs_sleep_infinity_as_busy_wait() -> None:
    argv = build_run_argv(container_name=CONTAINER, spec=_spec())
    assert argv[-2:] == ["sleep", "infinity"]


def test_argv_image_appears_before_command() -> None:
    argv = build_run_argv(container_name=CONTAINER, spec=_spec(image="kali:pinned"))
    image_idx = argv.index("kali:pinned")
    sleep_idx = argv.index("sleep")
    assert image_idx < sleep_idx


# ── Resource limits ─────────────────────────────────────────────


def test_argv_carries_resource_limits() -> None:
    spec = _spec(resources=ResourceLimits(memory_mb=512, cpus=1.5, pids=128, tmpfs_mb=64))
    argv = build_run_argv(container_name=CONTAINER, spec=spec)
    assert "--memory=512m" in argv
    assert any(a == "--cpus=1.50" for a in argv)
    assert "--pids-limit=128" in argv
    assert any("--tmpfs=/tmp:" in a and "size=64m" in a for a in argv)


def test_argv_disables_swap_via_memory_swap_match() -> None:
    """Setting ``--memory-swap`` equal to ``--memory`` disables swap;
    OOM is then immediate and observable. Without this, an unbounded
    process can drift into host swap and silently eat resources.
    """
    spec = _spec(resources=ResourceLimits(memory_mb=256))
    argv = build_run_argv(container_name=CONTAINER, spec=spec)
    swap_idx = argv.index("--memory-swap")
    assert argv[swap_idx + 1] == "256m"


def test_argv_mounts_workdir_as_writable_tmpfs() -> None:
    """Rootfs is read-only, so the agent's working dir must come from
    a tmpfs mount — otherwise even creating an output file fails.
    """
    spec = _spec(workdir="/scratch")
    argv = build_run_argv(container_name=CONTAINER, spec=spec)
    assert any("--tmpfs=/scratch:" in a for a in argv)


# ── Capability handling ─────────────────────────────────────────


def test_argv_no_caps_added_by_default() -> None:
    argv = build_run_argv(container_name=CONTAINER, spec=_spec())
    assert "--cap-add" not in argv


def test_argv_adds_explicit_capabilities() -> None:
    spec = _spec(capabilities=("NET_RAW",))
    argv = build_run_argv(container_name=CONTAINER, spec=spec)
    idx = argv.index("--cap-add")
    assert argv[idx + 1] == "NET_RAW"


# ── Refusal paths — the policy must NOT be weakenable ───────────


def test_disabling_drop_all_capabilities_refuses_to_start() -> None:
    spec = _spec(drop_all_capabilities=False)
    with pytest.raises(SandboxStartupError, match="drop_all_capabilities"):
        build_run_argv(container_name=CONTAINER, spec=spec)


def test_disabling_no_new_privileges_refuses_to_start() -> None:
    spec = _spec(no_new_privileges=False)
    with pytest.raises(SandboxStartupError, match="no_new_privileges"):
        build_run_argv(container_name=CONTAINER, spec=spec)


def test_disabling_read_only_root_refuses_to_start() -> None:
    spec = _spec(read_only_root=False)
    with pytest.raises(SandboxStartupError, match="read_only_root"):
        build_run_argv(container_name=CONTAINER, spec=spec)


# ── Network / proxy plumbing ────────────────────────────────────


def test_argv_sets_no_proxy_for_network_none() -> None:
    argv = build_run_argv(container_name=CONTAINER, spec=_spec())
    assert "no_proxy=*" in argv


def test_argv_exports_proxy_envs_when_proxy_url_given() -> None:
    argv = build_run_argv(
        container_name=CONTAINER,
        spec=_spec(network=NetworkPolicy.allow(hosts=["scope.example.com"])),
        proxy_url="http://proxy.jinzo.internal:8118",
    )
    proxy_envs = {a for a in argv if "proxy=" in a or "PROXY=" in a}
    # Both lower- and upper-case are exported (HTTP_PROXY, https_proxy,
    # HTTPS_PROXY, http_proxy) so legacy tools see the same value.
    assert any(
        "http_proxy=http://proxy.jinzo.internal:8118" in a for a in proxy_envs
    )
    assert any(
        "HTTPS_PROXY=http://proxy.jinzo.internal:8118" in a for a in proxy_envs
    )


def test_argv_includes_management_label() -> None:
    argv = build_run_argv(container_name=CONTAINER, spec=_spec())
    assert any(a == "jinzo.managed=true" for a in argv)


def test_argv_carries_layer_label() -> None:
    argv = build_run_argv(container_name=CONTAINER, spec=_spec(layer="A"))
    assert any(a == "jinzo.layer=A" for a in argv)


# ── Anti-soliloquy hash binding ─────────────────────────────────


def test_compute_output_hash_is_deterministic() -> None:
    h1 = compute_output_hash(b"out", b"err", 0)
    h2 = compute_output_hash(b"out", b"err", 0)
    assert h1 == h2
    assert h1.startswith("sha256:")


def test_compute_output_hash_differs_on_any_field() -> None:
    base = compute_output_hash(b"o", b"e", 0)
    assert base != compute_output_hash(b"o2", b"e", 0)
    assert base != compute_output_hash(b"o", b"e2", 0)
    assert base != compute_output_hash(b"o", b"e", 1)
