"""Sandbox abstractions and backends.

Three layers, three threat models (tech-stack.md §11):

* Layer A — tool-execution sandbox (Docker + Kali default; gVisor /
  nsjail opt-in).
* Layer B — meta-agent sandbox for self-modifying code (microsandbox
  default; e2b / Docker / Kata alternatives).
* Layer C — harness-process sandbox (mitigations only in v1; Kata or
  microsandbox in server mode).

The harness depends only on the :class:`Sandbox` ``Protocol``;
backends are pluggable. M1.1 ships :class:`~jinzo.sandbox.docker.
LocalDockerSandbox` as the Layer-A default; subsequent milestones add
the rest.
"""

from jinzo.sandbox.base import (
    KALI_DEFAULT_IMAGE,
    AllowedCapability,
    NetworkPolicy,
    ProcessResult,
    ResourceLimits,
    Sandbox,
    SandboxBackend,
    SandboxError,
    SandboxExecError,
    SandboxSpec,
    SandboxStartupError,
    SandboxStateError,
    ScopeViolation,
    assert_safe_inside_path,
)
from jinzo.sandbox.docker import (
    DEFAULT_NETWORK,
    DoctorReport,
    LocalDockerSandbox,
    build_run_argv,
    compute_output_hash,
    sandbox_doctor,
)

__all__ = [
    "DEFAULT_NETWORK",
    "KALI_DEFAULT_IMAGE",
    "AllowedCapability",
    "DoctorReport",
    "LocalDockerSandbox",
    "NetworkPolicy",
    "ProcessResult",
    "ResourceLimits",
    "Sandbox",
    "SandboxBackend",
    "SandboxError",
    "SandboxExecError",
    "SandboxSpec",
    "SandboxStartupError",
    "SandboxStateError",
    "ScopeViolation",
    "assert_safe_inside_path",
    "build_run_argv",
    "compute_output_hash",
    "sandbox_doctor",
]
