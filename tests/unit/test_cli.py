"""Unit tests for ``jinzo.cli`` — Typer command surface."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import litellm
import pytest
from typer.testing import CliRunner

from jinzo.cli import app

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def isolated_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run CLI commands from a clean CWD with no JINZO_* env leakage."""
    cwd = tmp_path / "project"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    for k in list(os.environ):
        if k.startswith("JINZO_"):
            monkeypatch.delenv(k, raising=False)
    return cwd


@pytest.fixture
def runs_root(tmp_path: Path) -> Path:
    return tmp_path / "runs"


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch):
    """Patch litellm.acompletion to return a deterministic response."""

    def make_response(content: str = "hello from cli") -> SimpleNamespace:
        msg = SimpleNamespace(content=content, role="assistant", tool_calls=[])
        choice = SimpleNamespace(message=msg, finish_reason="stop")
        usage = SimpleNamespace(
            prompt_tokens=11, completion_tokens=4, total_tokens=15
        )
        return SimpleNamespace(
            choices=[choice], usage=usage, model="ollama_chat/test", id="resp_x"
        )

    async def fake_acompletion(**_: Any) -> SimpleNamespace:
        return make_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    monkeypatch.setattr(litellm, "completion_cost", lambda **_: 0.0)


# ─── jinzo run ────────────────────────────────────────────────────


def test_run_command_succeeds(
    runner: CliRunner, fake_llm, isolated_cwd: Path, runs_root: Path
) -> None:
    result = runner.invoke(
        app,
        [
            "run",
            "say hi",
            "--model",
            "ollama_chat/test",
            "--runs-root",
            str(runs_root),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "hello from cli" in result.output
    assert "trajectory_id" in result.output
    assert "audit" in result.output

    # Exactly one run dir was created.
    children = list(runs_root.iterdir())
    assert len(children) == 1
    assert children[0].name.startswith("tr_")
    assert (children[0] / "audit" / "log.jsonl").is_file()
    assert (children[0] / "trajectory" / "trajectory.jsonl").is_file()


def test_run_command_help_works(runner: CliRunner) -> None:
    result = runner.invoke(app, ["run", "--help"])
    assert result.exit_code == 0
    assert "--model" in result.output
    assert "--max-tokens" in result.output
    assert "--api-base" in result.output


# ─── jinzo trace show ─────────────────────────────────────────────


def test_trace_show_after_run(
    runner: CliRunner, fake_llm, isolated_cwd: Path, runs_root: Path
) -> None:
    run_result = runner.invoke(
        app,
        ["run", "hi", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
    )
    assert run_result.exit_code == 0, run_result.output
    trajectory_id = next(runs_root.iterdir()).name

    show_result = runner.invoke(
        app,
        ["trace", "show", trajectory_id, "--runs-root", str(runs_root)],
    )
    assert show_result.exit_code == 0, show_result.output
    assert trajectory_id in show_result.output
    assert "model_generation" in show_result.output
    assert "ollama_chat/test" in show_result.output


def test_trace_show_unknown_run_errors(runner: CliRunner, runs_root: Path) -> None:
    runs_root.mkdir(parents=True)
    result = runner.invoke(
        app,
        ["trace", "show", "tr_does_not_exist", "--runs-root", str(runs_root)],
    )
    assert result.exit_code != 0
    assert "no run found" in result.output


# ─── jinzo trace replay ───────────────────────────────────────────


def test_trace_replay_verifies_chain(
    runner: CliRunner, fake_llm, isolated_cwd: Path, runs_root: Path
) -> None:
    run_result = runner.invoke(
        app,
        ["run", "hi", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
    )
    assert run_result.exit_code == 0
    trajectory_id = next(runs_root.iterdir()).name

    replay_result = runner.invoke(
        app,
        ["trace", "replay", trajectory_id, "--runs-root", str(runs_root)],
    )
    assert replay_result.exit_code == 0, replay_result.output
    assert "chain verified" in replay_result.output
    assert "session.start" in replay_result.output
    assert "session.end" in replay_result.output
    # Five events for a Phase-0 run.
    assert "entries=5" in replay_result.output


def test_trace_replay_rejects_unsupported_modes(
    runner: CliRunner, fake_llm, isolated_cwd: Path, runs_root: Path
) -> None:
    run_result = runner.invoke(
        app,
        ["run", "hi", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
    )
    assert run_result.exit_code == 0
    trajectory_id = next(runs_root.iterdir()).name

    for unsupported in ("shadow", "live"):
        out = runner.invoke(
            app,
            [
                "trace",
                "replay",
                trajectory_id,
                "--mode",
                unsupported,
                "--runs-root",
                str(runs_root),
            ],
        )
        assert out.exit_code == 2
        assert "not implemented in Phase 0" in out.output


def test_trace_replay_detects_tampered_chain(
    runner: CliRunner, fake_llm, isolated_cwd: Path, runs_root: Path
) -> None:
    run_result = runner.invoke(
        app,
        ["run", "hi", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
    )
    assert run_result.exit_code == 0
    trajectory_id = next(runs_root.iterdir()).name

    # Tamper with the audit log: flip a bit in the first entry.
    log_path = runs_root / trajectory_id / "audit" / "log.jsonl"
    lines = log_path.read_text().splitlines()
    line0 = json.loads(lines[0])
    line0["payload_hash"] = "sha256:" + "0" * 64
    lines[0] = json.dumps(line0)
    log_path.write_text("\n".join(lines) + "\n")

    result = runner.invoke(
        app,
        ["trace", "replay", trajectory_id, "--runs-root", str(runs_root)],
    )
    assert result.exit_code == 1
    assert "FAILED" in result.output
