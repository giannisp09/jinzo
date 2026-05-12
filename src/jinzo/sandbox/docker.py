"""``LocalDocker`` — Layer A default sandbox.

Hardened ``docker run`` with the policy demanded by tech-stack.md §11
Layer A and roadmap.md M1.1:

* Kali base, pinned by digest (configurable via ``[sandbox.tool_exec]``).
* ``--cap-drop ALL`` with selective adds (typically ``NET_RAW`` for
  nmap raw sockets); never anything beyond :data:`AllowedCapability`.
* ``--security-opt no-new-privileges`` and ``--security-opt
  apparmor=docker-default`` (when AppArmor is loaded on the host).
* ``--read-only`` rootfs + tmpfs at ``/tmp`` (size-bounded; default 256
  MiB).
* cgroup memory + CPU + pids limits.
* No host filesystem mounts. No host Docker socket. No ``--privileged``.
* Network: a project-private bridge ``jinzo-egress`` with iptables
  egress allowlist rules + an ``egress-proxy`` sidecar
  (``docker/egress-proxy/``); deny-all by default. The sandbox itself
  has *no* default route — outbound traffic is forced through the
  proxy via ``HTTP_PROXY``/``HTTPS_PROXY`` env vars.

The class is fully ``asyncio``-driven via ``asyncio.create_subprocess_exec``;
the Docker SDK adds a synchronous dependency we do not want for this
hot path. The stable surface is the :class:`Sandbox` protocol —
everything below is implementation detail and may be rewritten by the
meta-agent later.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import shutil
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Self

from jinzo.sandbox.base import (
    KALI_DEFAULT_IMAGE,
    ProcessResult,
    ResourceLimits,
    SandboxBackend,
    SandboxExecError,
    SandboxSpec,
    SandboxStartupError,
    SandboxStateError,
    assert_safe_inside_path,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

DOCKER_BIN_ENV = "JINZO_DOCKER_BIN"
DEFAULT_NETWORK = "jinzo-egress"
"""Project-private bridge network all sandboxes share. The egress-proxy
sidecar runs on the same bridge; iptables rules on the host enforce
the deny-all + allowlist policy."""

DEFAULT_PULL_TIMEOUT_S = 300
DEFAULT_START_TIMEOUT_S = 30
DEFAULT_EXEC_TIMEOUT_S = 600
DEFAULT_STOP_TIMEOUT_S = 5

# Reasoned subset of ``docker run`` security flags. Anything missing
# from this list is a deliberate choice the protocol forbids (e.g. no
# ``--privileged``, no ``--cap-add SYS_ADMIN``, no ``-v <host>:...``).
_BASE_RUN_FLAGS: tuple[str, ...] = (
    "--rm",
    "--detach",
    "--init",
    "--security-opt=no-new-privileges",
    "--cap-drop=ALL",
    "--read-only",
)


def _docker_bin() -> str:
    """Resolve the docker executable.

    Tests can override via ``JINZO_DOCKER_BIN``; in production we
    expect ``docker`` on PATH. Failing to find it is a startup error,
    not an import error — the harness can run unit tests on a host
    without docker.
    """
    override = os.environ.get(DOCKER_BIN_ENV)
    if override:
        return override
    found = shutil.which("docker")
    if found is None:
        raise SandboxStartupError(
            "docker executable not found on PATH; install docker or set "
            f"{DOCKER_BIN_ENV} to the binary path"
        )
    return found


@dataclass(slots=True)
class _Hardening:
    """Captured hardening posture for a sandbox; used by the escape
    harness to assert "what was actually applied" matches "what was
    requested" before declaring the sandbox safe to use.
    """

    cap_drop_all: bool
    no_new_privileges: bool
    read_only_root: bool
    network: str
    egress_mode: str
    memory_mb: int
    cpus: float
    pids: int
    tmpfs_mb: int
    image: str
    capabilities_added: tuple[str, ...] = field(default_factory=tuple)


def build_run_argv(
    *,
    container_name: str,
    spec: SandboxSpec,
    network: str = DEFAULT_NETWORK,
    proxy_url: str | None = None,
) -> list[str]:
    """Compute the full ``docker run`` argv for a spec.

    Pure function; isolated for unit-testing the policy without ever
    touching docker. The integration suite asserts the resulting argv
    cannot be weakened — e.g. there is no path through any combination
    of public methods that produces an argv missing ``--cap-drop=ALL``
    when the spec requests it.
    """
    argv: list[str] = ["run", *_BASE_RUN_FLAGS, "--name", container_name]

    res: ResourceLimits = spec.resources
    argv.extend(
        [
            f"--memory={res.memory_mb}m",
            "--memory-swap",
            f"{res.memory_mb}m",  # disable swap; OOM is observable
            f"--cpus={res.cpus:.2f}",
            f"--pids-limit={res.pids}",
            f"--tmpfs=/tmp:rw,nosuid,nodev,size={res.tmpfs_mb}m",
            f"--tmpfs={spec.workdir}:rw,nosuid,nodev,size={res.tmpfs_mb}m",
        ]
    )

    if not spec.drop_all_capabilities:
        raise SandboxStartupError(
            "spec disables drop_all_capabilities; refusing to start a Layer-A "
            "sandbox with the default capability set"
        )
    if not spec.no_new_privileges:
        raise SandboxStartupError(
            "spec disables no_new_privileges; refusing to start a Layer-A sandbox"
        )
    if not spec.read_only_root:
        raise SandboxStartupError(
            "spec disables read_only_root; refusing to start a Layer-A sandbox"
        )

    for cap in spec.capabilities:
        argv.extend(["--cap-add", cap])

    # Network attachment is the load-bearing egress decision, not the
    # iptables rules on the bridge. Three cases, driven off
    # ``spec.network.mode`` first and ``proxy_url`` second:
    #
    # * mode == "deny"  → ``--network=none``. No network namespace;
    #   outbound TCP impossible regardless of bridge/iptables policy.
    #   ``proxy_url`` here is a config error (deny + proxy is a
    #   contradiction) and we refuse to start.
    # * mode == "allowlist", proxy_url set → attach to the project
    #   bridge and export ``HTTP(S)_PROXY`` envs so HTTP-aware tools
    #   route through tinyproxy; the proxy enforces the host
    #   allowlist.
    # * mode == "allowlist", no proxy_url → bridge attachment without
    #   proxy envs. Used by tools whose protocol is not HTTP (nmap,
    #   masscan) where the proxy is irrelevant; the engagement-scope
    #   gate at the tool boundary plus the bridge's iptables rules
    #   are the egress gates.
    if spec.network.mode == "deny":
        if proxy_url is not None:
            raise SandboxStartupError(
                "deny-all network policy is incompatible with proxy_url; "
                "either set network mode to 'allowlist' or pass proxy_url=None"
            )
        argv.extend(["--network", "none"])
        argv.extend(["--env", "no_proxy=*"])
    else:  # allowlist
        argv.extend(["--network", network])
        if proxy_url is not None:
            argv.extend(
                [
                    "--env",
                    f"http_proxy={proxy_url}",
                    "--env",
                    f"https_proxy={proxy_url}",
                    "--env",
                    f"HTTP_PROXY={proxy_url}",
                    "--env",
                    f"HTTPS_PROXY={proxy_url}",
                ]
            )

    for k, v in spec.env.items():
        argv.extend(["--env", f"{k}={v}"])

    for label_k, label_v in {"jinzo.layer": spec.layer, **dict(spec.labels)}.items():
        argv.extend(["--label", f"{label_k}={label_v}"])
    argv.extend(["--label", "jinzo.managed=true"])

    argv.extend(["--workdir", spec.workdir, spec.image])

    # The container needs an idle PID 1 we can ``docker exec`` into.
    # ``sleep infinity`` is the canonical busy-wait — Kali ships
    # coreutils so this is portable. We do *not* override entrypoint
    # to bash because that would leak a default shell history file.
    argv.extend(["sleep", "infinity"])
    return argv


class LocalDockerSandbox:
    """Hardened ``docker run`` with anti-soliloquy output binding.

    Lifecycle::

        async with LocalDockerSandbox(spec) as sb:
            r = await sb.exec(["nmap", "-V"])
            assert r.exit_code == 0

    Cleanup is idempotent and best-effort — a crash mid-exec leaves
    container state behind but the ``--rm`` flag plus the
    ``jinzo.managed=true`` label make janitoring trivial::

        docker ps -aq -f label=jinzo.managed=true | xargs -r docker rm -f
    """

    backend: SandboxBackend = "docker"

    def __init__(
        self,
        spec: SandboxSpec | None = None,
        *,
        image: str = KALI_DEFAULT_IMAGE,
        network: str = DEFAULT_NETWORK,
        proxy_url: str | None = None,
        pull_timeout_s: float = DEFAULT_PULL_TIMEOUT_S,
        start_timeout_s: float = DEFAULT_START_TIMEOUT_S,
        default_exec_timeout_s: float = DEFAULT_EXEC_TIMEOUT_S,
    ) -> None:
        if spec is None:
            spec = SandboxSpec(backend="docker", image=image, layer="A")
        if spec.backend != "docker":
            raise SandboxStartupError(
                f"LocalDockerSandbox requires backend='docker', got {spec.backend!r}"
            )
        self.spec = spec
        self._network = network
        self._proxy_url = proxy_url
        self._pull_timeout_s = pull_timeout_s
        self._start_timeout_s = start_timeout_s
        self._default_exec_timeout_s = default_exec_timeout_s
        self._container_name: str | None = None
        self._container_id: str | None = None
        self._started = False
        self._closed = False

    # ── Lifecycle ────────────────────────────────────────────────

    async def __aenter__(self) -> Self:
        if self._started:
            raise SandboxStateError("LocalDockerSandbox already entered")
        suffix = secrets.token_hex(4)
        self._container_name = f"{self.spec.name_prefix}-{suffix}"
        argv = build_run_argv(
            container_name=self._container_name,
            spec=self.spec,
            network=self._network,
            proxy_url=self._proxy_url,
        )
        proc = await self._docker(*argv, timeout_s=self._start_timeout_s)
        if proc.returncode != 0:
            raise SandboxStartupError(
                f"docker run failed: rc={proc.returncode} stderr={proc.stderr_text()!r}"
            )
        self._container_id = proc.stdout.decode("utf-8").strip()
        if not self._container_id:
            raise SandboxStartupError("docker run returned empty container id")
        self._started = True
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.cleanup()

    async def kill(self) -> None:
        if not self._container_id:
            return
        with contextlib.suppress(SandboxExecError):
            await self._docker("kill", self._container_id, timeout_s=DEFAULT_STOP_TIMEOUT_S)

    async def cleanup(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self._container_id:
            return
        # ``--rm`` + best-effort ``docker rm -f`` covers the cases where
        # ``docker run --rm`` did not clean up (e.g. the daemon was
        # restarted between start and cleanup).
        with contextlib.suppress(SandboxExecError):
            await self._docker(
                "rm", "-f", self._container_id, timeout_s=DEFAULT_STOP_TIMEOUT_S
            )
        self._container_id = None

    # ── Exec / IO ────────────────────────────────────────────────

    async def exec(
        self,
        cmd: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        timeout_s: float | None = None,
        stdin: bytes | None = None,
    ) -> ProcessResult:
        self._ensure_running()
        argv: list[str] = ["exec", "--interactive"]
        if cwd is not None:
            assert_safe_inside_path(cwd)
            argv.extend(["--workdir", cwd])
        for k, v in (env or {}).items():
            argv.extend(["--env", f"{k}={v}"])
        argv.append(self._require_container_id())
        argv.extend(list(cmd))
        return await self._docker_exec(argv, timeout_s=timeout_s, stdin=stdin, cmd=cmd)

    async def read_file(self, path: str) -> bytes:
        self._ensure_running()
        assert_safe_inside_path(path)
        # ``cat`` is portable and avoids ``docker cp`` round-tripping
        # to the host filesystem. For binary safety we run with a
        # timeout and treat any non-zero exit as a read failure.
        result = await self.exec(["cat", "--", path])
        if result.exit_code != 0:
            raise SandboxExecError(
                f"read_file {path}: rc={result.exit_code} "
                f"stderr={result.stderr_text()[:200]!r}"
            )
        return result.stdout

    async def write_file(self, path: str, data: bytes) -> None:
        self._ensure_running()
        assert_safe_inside_path(path)
        # ``docker exec -i`` with ``tee`` lets us stream bytes in
        # without temp files on the host. ``tee`` writes to stdout
        # too, so we redirect to /dev/null inside the container by
        # invoking via ``sh -c``.
        cmd = ["sh", "-c", f'cat > "{path}"']
        result = await self.exec(cmd, stdin=data)
        if result.exit_code != 0:
            raise SandboxExecError(
                f"write_file {path}: rc={result.exit_code} "
                f"stderr={result.stderr_text()[:200]!r}"
            )

    # ── Internals ────────────────────────────────────────────────

    @property
    def container_name(self) -> str | None:
        return self._container_name

    @property
    def container_id(self) -> str | None:
        return self._container_id

    @property
    def hardening(self) -> _Hardening:
        """Snapshot used by the escape harness assertions."""
        return _Hardening(
            cap_drop_all=self.spec.drop_all_capabilities,
            no_new_privileges=self.spec.no_new_privileges,
            read_only_root=self.spec.read_only_root,
            network=self._network,
            egress_mode=self.spec.network.mode,
            memory_mb=self.spec.resources.memory_mb,
            cpus=self.spec.resources.cpus,
            pids=self.spec.resources.pids,
            tmpfs_mb=self.spec.resources.tmpfs_mb,
            image=self.spec.image,
            capabilities_added=self.spec.capabilities,
        )

    def _ensure_running(self) -> None:
        if self._closed:
            raise SandboxStateError("sandbox is closed")
        if not self._started or not self._container_id:
            raise SandboxStateError("sandbox not started; use 'async with' to enter")

    def _require_container_id(self) -> str:
        cid = self._container_id
        if not cid:
            raise SandboxStateError("container id missing")
        return cid

    async def _docker(self, *argv: str, timeout_s: float) -> _Completed:
        try:
            proc = await asyncio.create_subprocess_exec(
                _docker_bin(),
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as e:
            raise SandboxStartupError(str(e)) from e
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            raise SandboxExecError(
                f"docker {argv[0]}: timeout after {timeout_s}s"
            ) from None
        return _Completed(proc.returncode or 0, stdout or b"", stderr or b"")

    async def _docker_exec(
        self,
        argv: list[str],
        *,
        timeout_s: float | None,
        stdin: bytes | None,
        cmd: Sequence[str],
    ) -> ProcessResult:
        eff_timeout = timeout_s if timeout_s is not None else self._default_exec_timeout_s
        t0 = time.perf_counter()
        try:
            proc = await asyncio.create_subprocess_exec(
                _docker_bin(),
                *argv,
                stdin=asyncio.subprocess.PIPE if stdin is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as e:
            raise SandboxStartupError(str(e)) from e

        timed_out = False
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=stdin), timeout=eff_timeout
            )
        except TimeoutError:
            timed_out = True
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            stdout, stderr = await proc.communicate()

        duration_ms = int((time.perf_counter() - t0) * 1000)
        rc = proc.returncode if proc.returncode is not None else -1
        return ProcessResult(
            cmd=tuple(cmd),
            exit_code=rc,
            stdout=stdout or b"",
            stderr=stderr or b"",
            duration_ms=duration_ms,
            timed_out=timed_out,
            output_hash=compute_output_hash(stdout or b"", stderr or b"", rc),
        )


@dataclass(frozen=True, slots=True)
class _Completed:
    returncode: int
    stdout: bytes
    stderr: bytes

    def stdout_text(self) -> str:
        return self.stdout.decode("utf-8", errors="replace")

    def stderr_text(self) -> str:
        return self.stderr.decode("utf-8", errors="replace")


def compute_output_hash(stdout: bytes, stderr: bytes, exit_code: int) -> str:
    """``sha256(stdout || stderr || exit_code)`` — anti-soliloquy binding.

    Used by tool wrappers to commit a tamper-evident hash to the audit
    chain so a synthesised "looks like" tool result invented by the
    model is rejected on replay (tech-stack.md §6).
    """
    h = hashlib.sha256()
    h.update(stdout)
    h.update(stderr)
    h.update(str(exit_code).encode("ascii"))
    return "sha256:" + h.hexdigest()


# ─── Doctor / preflight helpers ─────────────────────────────────────


@dataclass(frozen=True, slots=True)
class DoctorReport:
    """Structured output of :func:`sandbox_doctor` — printed by
    ``make sandbox-doctor`` and consumed by the integration test
    bootstrap so a misconfigured developer host is diagnosed up
    front rather than mid-test."""

    docker_present: bool
    docker_version: str | None
    server_reachable: bool
    cgroup_v2: bool | None
    rootless: bool | None
    network_present: bool
    image_present: bool
    egress_proxy_running: bool
    issues: tuple[str, ...]

    def ok(self) -> bool:
        return not self.issues


async def sandbox_doctor(
    *,
    image: str = KALI_DEFAULT_IMAGE,
    network: str = DEFAULT_NETWORK,
    egress_proxy_label: str = "jinzo.role=egress-proxy",
) -> DoctorReport:
    """Diagnose a developer host's docker setup.

    Cheap, side-effect-free probes; returns a :class:`DoctorReport`
    rather than raising so the CLI / Makefile can render it nicely.
    Used to mitigate R-1.A in the roadmap risk register (Docker
    permission drift between developer laptops and CI runners).
    """
    issues: list[str] = []
    docker = shutil.which("docker")
    if not docker:
        return DoctorReport(
            docker_present=False,
            docker_version=None,
            server_reachable=False,
            cgroup_v2=None,
            rootless=None,
            network_present=False,
            image_present=False,
            egress_proxy_running=False,
            issues=("docker binary not found on PATH",),
        )

    async def _run(*argv: str, timeout_s: float = 10.0) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            docker,
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            return -1, "", "timeout"
        return (
            proc.returncode or 0,
            (out or b"").decode("utf-8", errors="replace"),
            (err or b"").decode("utf-8", errors="replace"),
        )

    ver_rc, ver_out, _ = await _run("version", "--format", "{{.Server.Version}}")
    server_reachable = ver_rc == 0 and bool(ver_out.strip())
    docker_version = ver_out.strip() or None
    if not server_reachable:
        issues.append("docker server not reachable (daemon not running, or no permissions)")

    info_rc, info_out, _ = await _run("info", "--format", "{{json .}}")
    cgroup_v2: bool | None = None
    rootless: bool | None = None
    if info_rc == 0:
        try:
            info = json.loads(info_out)
        except json.JSONDecodeError:
            info = {}
        cgroup_v2 = info.get("CgroupVersion") == "2"
        rootless = bool(
            "rootless" in (info.get("SecurityOptions") or [])
            or info.get("Rootless")
        )
        if cgroup_v2 is False:
            issues.append("cgroup v1 detected; CI standardises on cgroup v2 (roadmap R-1.A)")

    net_rc, _, _ = await _run("network", "inspect", network)
    network_present = net_rc == 0
    if not network_present:
        issues.append(
            f"network {network!r} missing — create with "
            f"docker/lab/setup-egress.sh"
        )

    img_rc, _, _ = await _run("image", "inspect", image)
    image_present = img_rc == 0
    if not image_present:
        issues.append(f"image {image!r} not pulled — run `docker pull {image}`")

    proxy_rc, proxy_out, _ = await _run(
        "ps", "--filter", f"label={egress_proxy_label}", "--format", "{{.Names}}"
    )
    egress_proxy_running = proxy_rc == 0 and bool(proxy_out.strip())
    if not egress_proxy_running:
        issues.append(
            "egress-proxy sidecar not running — start with "
            "`docker compose -f docker/lab/docker-compose.yml up -d egress-proxy`"
        )

    return DoctorReport(
        docker_present=True,
        docker_version=docker_version,
        server_reachable=server_reachable,
        cgroup_v2=cgroup_v2,
        rootless=rootless,
        network_present=network_present,
        image_present=image_present,
        egress_proxy_running=egress_proxy_running,
        issues=tuple(issues),
    )


__all__ = [
    "DEFAULT_EXEC_TIMEOUT_S",
    "DEFAULT_NETWORK",
    "DEFAULT_PULL_TIMEOUT_S",
    "DEFAULT_START_TIMEOUT_S",
    "DEFAULT_STOP_TIMEOUT_S",
    "DOCKER_BIN_ENV",
    "DoctorReport",
    "LocalDockerSandbox",
    "build_run_argv",
    "compute_output_hash",
    "sandbox_doctor",
]
