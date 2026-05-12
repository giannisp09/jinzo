"""``Sandbox`` protocol — pluggable backend interface.

Phase 1 (M1.1) defines the contract every sandbox backend must honour
so the harness, tools, and verifiers can depend on the protocol alone
(tech-stack.md §11; roadmap.md M1.1). Three layers, three threat
models — this file is shared across all of them; each backend lives in
its own module:

* Layer A — tool-execution sandbox (``docker.py`` default, ``gvisor.py``
  / ``nsjail.py`` opt-in).
* Layer B — meta-agent sandbox for self-modifying code
  (``microsandbox.py`` default; ``e2b.py`` / ``docker.py`` /
  ``kata.py`` alternatives).
* Layer C — harness-process sandbox (mitigations only in v1).

The :class:`Sandbox` protocol is the *only* surface the harness depends
on. Anything backend-specific (Docker labels, microVM kernel flags,
E2B SDK shapes) stays inside the backend module.

Matched to Inspect's ``sandbox`` abstraction so Jinzo trajectories can
later run *inside* Inspect tasks without changing this contract.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Protocol,
    Self,
    runtime_checkable,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

# ─── Backend identifier ──────────────────────────────────────────────

# Every backend declares its kind via ``Sandbox.backend``. Adding a new
# backend is two lines: extend this Literal and ship the module.
SandboxBackend = Literal[
    "docker",
    "gvisor",
    "nsjail",
    "microsandbox",
    "e2b",
    "firecracker",
    "kata",
    "k8s",
]

# ─── Network policy ─────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class NetworkPolicy:
    """Engagement-scoped egress policy for a sandbox.

    Backends translate this into the concrete primitive they have:
    Docker writes iptables rules on a custom bridge plus the
    egress-proxy sidecar; nsjail uses CLONE_NEWNET; microsandbox/E2B
    use their host-side firewall hooks.

    The default is :data:`NetworkPolicy.deny_all` — deny is the only
    safe default for a tool-execution sandbox under the Layer-A threat
    model (tech-stack.md §11).
    """

    mode: Literal["deny", "allowlist"] = "deny"
    cidrs: tuple[str, ...] = ()
    hosts: tuple[str, ...] = ()

    @classmethod
    def deny_all(cls) -> NetworkPolicy:
        return cls(mode="deny")

    @classmethod
    def allow(
        cls,
        *,
        cidrs: Sequence[str] = (),
        hosts: Sequence[str] = (),
    ) -> NetworkPolicy:
        if not cidrs and not hosts:
            raise ValueError("allowlist policy requires at least one CIDR or host")
        return cls(mode="allowlist", cidrs=tuple(cidrs), hosts=tuple(hosts))


# ─── Resource and capability budget ─────────────────────────────────


@dataclass(frozen=True, slots=True)
class ResourceLimits:
    """cgroup-shaped resource caps applied at sandbox creation.

    Defaults are chosen to be *tight enough* that an unconstrained
    fork-bomb / memory-bomb / disk-fill from inside the sandbox does
    not affect the host, while still allowing real recon traffic
    (nmap with -T4, sqlmap, nuclei). Backends that lack a knob (e.g.
    nsjail's pid-cap is set differently) must clamp at construction
    rather than silently accept a too-large value.
    """

    memory_mb: int = 1024
    cpus: float = 2.0
    pids: int = 256
    tmpfs_mb: int = 256
    """Size of the tmpfs mounted at ``/tmp`` when the rootfs is read-only."""


# Capabilities that may be added on top of the cap-drop-ALL default.
# Ordered by frequency of legitimate need — anything outside this list
# requires an ADR. ``NET_RAW`` covers nmap raw-socket modes;
# ``NET_BIND_SERVICE`` covers binding privileged ports for callbacks.
AllowedCapability = Literal[
    "NET_RAW",
    "NET_BIND_SERVICE",
    "DAC_READ_SEARCH",  # rare; some recon scripts read protected paths
]


# ─── Sandbox spec — the inputs to a backend's constructor ────────────


@dataclass(frozen=True, slots=True)
class SandboxSpec:
    """Everything a backend needs to materialise a sandbox.

    Backends accept this and reject anything they cannot honour rather
    than silently weakening the policy. A Layer-A Docker backend that
    cannot enforce a deny-all egress *must* refuse to start, never run
    open.
    """

    backend: SandboxBackend
    image: str
    """Backend-specific image identifier — Docker reference, microVM
    kernel image, etc. Layer-A defaults to the pinned Kali digest in
    :data:`KALI_DEFAULT_IMAGE`."""

    layer: Literal["A", "B", "C"] = "A"
    workdir: str = "/work"
    env: Mapping[str, str] = field(default_factory=dict)
    network: NetworkPolicy = field(default_factory=NetworkPolicy.deny_all)
    resources: ResourceLimits = field(default_factory=ResourceLimits)
    capabilities: tuple[AllowedCapability, ...] = ()
    """Capabilities to ADD on top of cap-drop ALL. Empty by default."""

    read_only_root: bool = True
    no_new_privileges: bool = True
    drop_all_capabilities: bool = True
    name_prefix: str = "jinzo-sb"
    labels: Mapping[str, str] = field(default_factory=dict)
    """Backend-attached labels — Docker labels, K8s annotations, etc.
    Useful for janitoring stale sandboxes after a crash."""


# Default Kali rolling image. Production runs MUST override this with a
# digest pin (``kalilinux/kali-rolling@sha256:<digest>``) — see
# :doc:`/specs/adr/0005-sandbox-tech.md` for the bump procedure and
# rationale (R-1.B in the roadmap risk register: ``nmap`` XML schema
# differences across Kali base versions). The default tag is *only* a
# fallback for ``make sandbox-doctor`` and the integration test
# bootstrap; ``jinzo.toml`` and the CLI ``--image`` flag should always
# carry a digest at runtime.
KALI_DEFAULT_IMAGE = "kalilinux/kali-rolling:latest"


# ─── Process result ────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ProcessResult:
    """Output of a single ``Sandbox.exec`` call.

    Bound to a sandbox-emitted ``output_hash`` so the harness's
    anti-soliloquy guard (tech-stack.md §6) can prove no observation
    was fabricated by the model. The hash covers
    ``stdout || stderr || exit_code`` exactly; the wrapper validates
    it against the recorded blob on replay.
    """

    cmd: tuple[str, ...]
    exit_code: int
    stdout: bytes
    stderr: bytes
    duration_ms: int
    timed_out: bool = False
    output_hash: str = ""

    def stdout_text(self, errors: str = "replace") -> str:
        return self.stdout.decode("utf-8", errors=errors)

    def stderr_text(self, errors: str = "replace") -> str:
        return self.stderr.decode("utf-8", errors=errors)


class SandboxError(RuntimeError):
    """Base class for sandbox failures the harness should surface as
    audit-logged tool-call failures rather than crashing the loop."""


class SandboxStartupError(SandboxError):
    """Backend refused to start (missing daemon, image pull failure,
    rejected security policy)."""


class SandboxExecError(SandboxError):
    """Sandbox is alive but the requested ``exec`` could not run."""


class SandboxStateError(SandboxError):
    """Method called outside the sandbox's active lifecycle (before
    ``__aenter__`` or after ``cleanup``)."""


class ScopeViolation(SandboxError):  # noqa: N818 — event-style name; matches BudgetExceeded
    """A path or hostname violated the sandbox's scope policy.

    Tool wrappers raise this *before* dispatch so the harness can audit
    the refusal without ever materialising the call inside the
    sandbox (roadmap.md risk #7)."""


# ─── Path safety helper ────────────────────────────────────────────

_SAFE_PATH = re.compile(r"^(?:/[A-Za-z0-9._\-+]+)+/?$")


def assert_safe_inside_path(path: str) -> str:
    """Validate a path used inside the sandbox.

    Forbids ``..`` segments, NUL bytes, and obvious escapes. Returns
    the path unchanged when valid, raises :class:`ScopeViolation`
    otherwise. Backends call this on every ``read_file`` / ``write_file``
    so a model that gets creative with ``/work/../../etc/passwd`` is
    refused at the Python boundary before the kernel even sees the
    syscall.
    """
    if not path or "\x00" in path:
        raise ScopeViolation(f"path is empty or contains NUL: {path!r}")
    if not path.startswith("/"):
        raise ScopeViolation(f"path must be absolute: {path!r}")
    parts = path.split("/")
    if any(p in ("..", ".") for p in parts):
        raise ScopeViolation(f"path traverses with .. or .: {path!r}")
    if not _SAFE_PATH.match(path):
        raise ScopeViolation(f"path contains disallowed characters: {path!r}")
    return path


# ─── The protocol ──────────────────────────────────────────────────


@runtime_checkable
class Sandbox(Protocol):
    """Pluggable backend contract.

    The harness depends on this protocol, *only* on this protocol.
    Backends are async context managers — entering allocates the
    underlying isolation primitive (container, microVM, jail), exiting
    tears it down. Calling any method outside that lifecycle raises
    :class:`SandboxStateError`.

    Concurrent ``exec`` calls inside one sandbox are allowed — backends
    serialise as needed at the implementation layer; the protocol
    promises only that two parallel calls do not corrupt each other's
    output buffers.
    """

    backend: SandboxBackend
    spec: SandboxSpec

    async def __aenter__(self) -> Self: ...
    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None: ...

    async def exec(
        self,
        cmd: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        timeout_s: float | None = None,
        stdin: bytes | None = None,
    ) -> ProcessResult: ...

    async def read_file(self, path: str) -> bytes: ...
    async def write_file(self, path: str, data: bytes) -> None: ...
    async def kill(self) -> None: ...
    async def cleanup(self) -> None: ...


__all__ = [
    "KALI_DEFAULT_IMAGE",
    "AllowedCapability",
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
]
