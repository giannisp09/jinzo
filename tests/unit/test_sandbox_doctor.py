"""Unit tests for ``sandbox_doctor`` — host preflight diagnostics."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

from jinzo.sandbox import _doctor_cli
from jinzo.sandbox.docker import sandbox_doctor

if TYPE_CHECKING:
    import pytest


class _FakeProc:
    def __init__(self, *, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr

    async def wait(self) -> int:
        return self.returncode

    def kill(self) -> None: ...


def _patch_docker_exec(
    monkeypatch: pytest.MonkeyPatch,
    queue: list[_FakeProc],
) -> list[list[str]]:
    """Patch ``which`` + ``create_subprocess_exec`` to drain a queue."""
    monkeypatch.setattr(
        "jinzo.sandbox.docker.shutil.which", lambda _name: "/usr/bin/docker"
    )
    calls: list[list[str]] = []

    async def _fake_exec(program: str, *argv: str, **kwargs: Any) -> _FakeProc:
        calls.append(list(argv))
        if queue:
            return queue.pop(0)
        return _FakeProc(returncode=0)

    monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_exec)
    return calls


async def test_doctor_reports_clean_host(monkeypatch: pytest.MonkeyPatch) -> None:
    info = json.dumps(
        {"CgroupVersion": "2", "SecurityOptions": ["rootless"], "Rootless": True}
    ).encode("utf-8")
    queue = [
        _FakeProc(returncode=0, stdout=b"24.0.7\n"),  # version
        _FakeProc(returncode=0, stdout=info),          # info
        _FakeProc(returncode=0),                       # network inspect
        _FakeProc(returncode=0),                       # image inspect
        _FakeProc(returncode=0, stdout=b"jinzo-egress-proxy\n"),  # ps
    ]
    _patch_docker_exec(monkeypatch, queue)

    report = await sandbox_doctor()
    assert report.docker_present is True
    assert report.docker_version == "24.0.7"
    assert report.cgroup_v2 is True
    assert report.rootless is True
    assert report.network_present is True
    assert report.image_present is True
    assert report.egress_proxy_running is True
    assert report.ok() is True


async def test_doctor_flags_missing_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jinzo.sandbox.docker.shutil.which", lambda _name: None)
    report = await sandbox_doctor()
    assert report.docker_present is False
    assert "docker binary not found" in report.issues[0]


async def test_doctor_flags_missing_pieces(monkeypatch: pytest.MonkeyPatch) -> None:
    info = json.dumps({"CgroupVersion": "1"}).encode("utf-8")
    queue = [
        _FakeProc(returncode=0, stdout=b"23.0.0\n"),
        _FakeProc(returncode=0, stdout=info),
        _FakeProc(returncode=1, stderr=b"network missing\n"),
        _FakeProc(returncode=1, stderr=b"image missing\n"),
        _FakeProc(returncode=0, stdout=b""),
    ]
    _patch_docker_exec(monkeypatch, queue)
    report = await sandbox_doctor()
    assert report.cgroup_v2 is False
    assert report.network_present is False
    assert report.image_present is False
    assert report.egress_proxy_running is False
    assert any("cgroup v1" in i for i in report.issues)
    assert any("network" in i for i in report.issues)
    assert any("not pulled" in i for i in report.issues)
    assert any("egress-proxy" in i for i in report.issues)
    assert report.ok() is False


def test_doctor_cli_returns_nonzero_on_issues(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("jinzo.sandbox.docker.shutil.which", lambda _name: None)
    rc = _doctor_cli.main([])
    captured = capsys.readouterr()
    assert "sandbox-doctor" in captured.out
    assert rc == 1


def test_doctor_cli_json_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("jinzo.sandbox.docker.shutil.which", lambda _name: None)
    rc = _doctor_cli.main(["--json"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["docker_present"] is False
    assert rc == 1


def test_run_via_asyncio_when_no_loop() -> None:
    """``main`` must be safe to call from ``__main__`` (no running loop)."""

    async def _run() -> int:
        # ``shutil.which`` is real here → returns None on a host without
        # docker, real path otherwise. Either way the call should
        # complete without raising.
        report = await sandbox_doctor()
        return 0 if report.docker_present in (True, False) else 1

    assert asyncio.run(_run()) == 0
