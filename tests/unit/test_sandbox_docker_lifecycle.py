"""Lifecycle + state-machine tests for ``LocalDockerSandbox``.

These tests do not require docker — they patch the subprocess layer
and assert the sandbox class invokes docker with the expected argv.
The integration suite (``tests/integration/test_sandbox_docker.py``)
exercises the real daemon on hosts where it is available.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from jinzo.sandbox.base import (
    NetworkPolicy,
    SandboxExecError,
    SandboxSpec,
    SandboxStartupError,
    SandboxStateError,
    ScopeViolation,
)
from jinzo.sandbox.docker import LocalDockerSandbox, _docker_bin

# ─── Fake subprocess plumbing ───────────────────────────────────


class _FakeProc:
    """Minimal stand-in for ``asyncio.subprocess.Process``."""

    def __init__(
        self,
        *,
        returncode: int = 0,
        stdout: bytes = b"",
        stderr: bytes = b"",
        sleep_s: float = 0.0,
    ) -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._sleep_s = sleep_s
        self._killed = False

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
        if self._sleep_s:
            await asyncio.sleep(self._sleep_s)
        return self._stdout, self._stderr

    async def wait(self) -> int:
        return self.returncode

    def kill(self) -> None:
        self._killed = True


@pytest.fixture
def fake_docker(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch the docker bin + ``asyncio.create_subprocess_exec``.

    Returns a dict the test populates with a list of (argv, FakeProc)
    pairs to seed the queue, and reads the recorded calls back from.
    """
    state: dict[str, Any] = {"calls": [], "queue": []}

    monkeypatch.setattr(
        "jinzo.sandbox.docker._docker_bin", lambda: "/fake/docker"
    )

    async def _fake_exec(
        program: str, *argv: str, **kwargs: Any
    ) -> _FakeProc:
        assert program == "/fake/docker"
        state["calls"].append(list(argv))
        if state["queue"]:
            return state["queue"].pop(0)
        return _FakeProc(returncode=0, stdout=b"deadbeef\n", stderr=b"")

    monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_exec)
    return state


# ─── Lifecycle ─────────────────────────────────────────────────


async def test_aenter_invokes_docker_run_with_hardening(fake_docker: dict[str, Any]) -> None:
    fake_docker["queue"].append(_FakeProc(returncode=0, stdout=b"abc123\n"))
    spec = SandboxSpec(backend="docker", image="kali:test")
    async with LocalDockerSandbox(spec) as sb:
        argv = fake_docker["calls"][0]
        assert argv[0] == "run"
        assert "--cap-drop=ALL" in argv
        assert "--read-only" in argv
        assert "--security-opt=no-new-privileges" in argv
        assert sb.container_id == "abc123"


async def test_aenter_raises_on_docker_failure(fake_docker: dict[str, Any]) -> None:
    fake_docker["queue"].append(
        _FakeProc(returncode=125, stderr=b"Error: pull access denied\n")
    )
    with pytest.raises(SandboxStartupError, match="docker run failed"):
        async with LocalDockerSandbox(SandboxSpec(backend="docker", image="missing")):
            pass


async def test_aenter_rejects_non_docker_backend() -> None:
    spec = SandboxSpec(backend="microsandbox", image="x")
    with pytest.raises(SandboxStartupError, match="backend='docker'"):
        async with LocalDockerSandbox(spec):
            pass


async def test_double_aenter_is_rejected(fake_docker: dict[str, Any]) -> None:
    fake_docker["queue"].append(_FakeProc(returncode=0, stdout=b"id\n"))
    sb = LocalDockerSandbox(SandboxSpec(backend="docker", image="kali:test"))
    async with sb:
        with pytest.raises(SandboxStateError, match="already entered"):
            await sb.__aenter__()


async def test_cleanup_calls_docker_rm(fake_docker: dict[str, Any]) -> None:
    fake_docker["queue"].append(_FakeProc(returncode=0, stdout=b"cid\n"))
    spec = SandboxSpec(backend="docker", image="kali:test")
    async with LocalDockerSandbox(spec):
        pass
    rm_calls = [c for c in fake_docker["calls"] if c[:2] == ["rm", "-f"]]
    assert rm_calls, f"expected 'docker rm -f' on cleanup; got {fake_docker['calls']!r}"


async def test_cleanup_is_idempotent(fake_docker: dict[str, Any]) -> None:
    fake_docker["queue"].append(_FakeProc(returncode=0, stdout=b"cid\n"))
    sb = LocalDockerSandbox(SandboxSpec(backend="docker", image="kali:test"))
    async with sb:
        pass
    pre = len(fake_docker["calls"])
    await sb.cleanup()
    assert len(fake_docker["calls"]) == pre


# ─── exec / IO ─────────────────────────────────────────────────


async def test_exec_outside_lifecycle_raises() -> None:
    sb = LocalDockerSandbox(SandboxSpec(backend="docker", image="kali:test"))
    with pytest.raises(SandboxStateError, match="not started"):
        await sb.exec(["whoami"])


async def test_exec_records_output_hash(fake_docker: dict[str, Any]) -> None:
    fake_docker["queue"].extend(
        [
            _FakeProc(returncode=0, stdout=b"cid\n"),  # docker run
            _FakeProc(returncode=0, stdout=b"hello\n", stderr=b""),  # docker exec
        ]
    )
    spec = SandboxSpec(backend="docker", image="kali:test")
    async with LocalDockerSandbox(spec) as sb:
        result = await sb.exec(["echo", "hello"])
    assert result.exit_code == 0
    assert result.stdout == b"hello\n"
    assert result.output_hash.startswith("sha256:")
    assert result.cmd == ("echo", "hello")


async def test_exec_timeout_marks_timed_out(fake_docker: dict[str, Any]) -> None:
    fake_docker["queue"].extend(
        [
            _FakeProc(returncode=0, stdout=b"cid\n"),
            _FakeProc(returncode=0, stdout=b"", sleep_s=0.5),
        ]
    )
    spec = SandboxSpec(backend="docker", image="kali:test")
    async with LocalDockerSandbox(spec) as sb:
        result = await sb.exec(["sleep", "10"], timeout_s=0.05)
    assert result.timed_out is True


async def test_read_file_rejects_path_traversal(fake_docker: dict[str, Any]) -> None:
    fake_docker["queue"].append(_FakeProc(returncode=0, stdout=b"cid\n"))
    async with LocalDockerSandbox(
        SandboxSpec(backend="docker", image="kali:test")
    ) as sb:
        with pytest.raises(ScopeViolation):
            await sb.read_file("/work/../etc/shadow")


async def test_write_file_streams_via_stdin(fake_docker: dict[str, Any]) -> None:
    fake_docker["queue"].extend(
        [
            _FakeProc(returncode=0, stdout=b"cid\n"),
            _FakeProc(returncode=0, stdout=b"", stderr=b""),
        ]
    )
    async with LocalDockerSandbox(
        SandboxSpec(backend="docker", image="kali:test")
    ) as sb:
        await sb.write_file("/work/out.txt", b"payload")
    exec_argv = fake_docker["calls"][1]
    # docker exec ... <cid> sh -c 'cat > "/work/out.txt"'
    assert "exec" in exec_argv
    assert exec_argv[-3:] == ["sh", "-c", 'cat > "/work/out.txt"']


async def test_read_file_propagates_failure(fake_docker: dict[str, Any]) -> None:
    fake_docker["queue"].extend(
        [
            _FakeProc(returncode=0, stdout=b"cid\n"),
            _FakeProc(returncode=1, stdout=b"", stderr=b"No such file\n"),
        ]
    )
    async with LocalDockerSandbox(
        SandboxSpec(backend="docker", image="kali:test")
    ) as sb:
        with pytest.raises(SandboxExecError, match="rc=1"):
            await sb.read_file("/work/missing.txt")


# ─── Hardening snapshot ────────────────────────────────────────


async def test_hardening_snapshot_reports_applied_policy(fake_docker: dict[str, Any]) -> None:
    fake_docker["queue"].append(_FakeProc(returncode=0, stdout=b"cid\n"))
    spec = SandboxSpec(
        backend="docker",
        image="kali:test",
        capabilities=("NET_RAW",),
        network=NetworkPolicy.allow(hosts=["scope.example.com"]),
    )
    async with LocalDockerSandbox(spec) as sb:
        h = sb.hardening
        assert h.cap_drop_all is True
        assert h.no_new_privileges is True
        assert h.read_only_root is True
        assert h.capabilities_added == ("NET_RAW",)
        assert h.egress_mode == "allowlist"


# ─── Janitor / failure paths ───────────────────────────────────


async def test_kill_calls_docker_kill(fake_docker: dict[str, Any]) -> None:
    fake_docker["queue"].append(_FakeProc(returncode=0, stdout=b"cid\n"))
    spec = SandboxSpec(backend="docker", image="kali:test")
    async with LocalDockerSandbox(spec) as sb:
        await sb.kill()
    kill_calls = [c for c in fake_docker["calls"] if c[0] == "kill"]
    assert kill_calls, "expected 'docker kill' to fire"


async def test_kill_before_start_is_noop() -> None:
    sb = LocalDockerSandbox(SandboxSpec(backend="docker", image="kali:test"))
    # Should not raise even though no container was ever created.
    await sb.kill()


async def test_aenter_rejects_empty_container_id(fake_docker: dict[str, Any]) -> None:
    fake_docker["queue"].append(_FakeProc(returncode=0, stdout=b"\n"))
    with pytest.raises(SandboxStartupError, match="empty container id"):
        async with LocalDockerSandbox(SandboxSpec(backend="docker", image="kali:test")):
            pass


async def test_exec_after_cleanup_raises(fake_docker: dict[str, Any]) -> None:
    fake_docker["queue"].append(_FakeProc(returncode=0, stdout=b"cid\n"))
    sb = LocalDockerSandbox(SandboxSpec(backend="docker", image="kali:test"))
    async with sb:
        pass
    with pytest.raises(SandboxStateError, match="closed"):
        await sb.exec(["whoami"])


async def test_docker_bin_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """``JINZO_DOCKER_BIN`` short-circuits PATH lookup."""
    monkeypatch.setenv("JINZO_DOCKER_BIN", "/custom/docker")
    assert _docker_bin() == "/custom/docker"


def test_docker_bin_missing_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JINZO_DOCKER_BIN", raising=False)
    monkeypatch.setattr("jinzo.sandbox.docker.shutil.which", lambda _name: None)
    with pytest.raises(SandboxStartupError, match="docker executable not found"):
        _docker_bin()
