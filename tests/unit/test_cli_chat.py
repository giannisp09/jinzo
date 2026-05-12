"""Unit tests for ``jinzo chat`` — interactive REPL stopgap.

Covers:

* Single turn → ``/exit`` exits cleanly with the model's response in
  the output.
* Two turns share history — the second model call's ``messages``
  argument contains the first turn's user+assistant messages.
* ``/clear`` drops history — a turn after ``/clear`` does NOT carry
  prior context to the model.
* EOF on stdin (no trailing ``/exit``) exits cleanly with code 0.
* Blank lines are ignored (no model call dispatched).
* ``/last`` prints the previous turn's provenance footer.

Establishes the ``CliRunner.invoke(..., input=...)`` pattern in this
repo — no other test feeds stdin to a Typer command today.
"""

from __future__ import annotations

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
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Patch ``litellm.acompletion`` and return a list that gets one
    entry per call. Each entry is the kwargs the harness passed —
    crucially including ``messages``, which the chat tests inspect."""
    calls: list[dict[str, Any]] = []
    counter = {"n": 0}

    def make_response() -> SimpleNamespace:
        counter["n"] += 1
        msg = SimpleNamespace(
            content=f"reply-{counter['n']}", role="assistant", tool_calls=[]
        )
        choice = SimpleNamespace(message=msg, finish_reason="stop")
        usage = SimpleNamespace(
            prompt_tokens=11, completion_tokens=4, total_tokens=15
        )
        return SimpleNamespace(
            choices=[choice], usage=usage, model="ollama_chat/test", id="resp_x"
        )

    async def fake_acompletion(**kwargs: Any) -> SimpleNamespace:
        calls.append(kwargs)
        return make_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    monkeypatch.setattr(litellm, "completion_cost", lambda **_: 0.0)
    return calls


# ─── Single-turn / exit semantics ──────────────────────────────────


def test_chat_single_turn_then_exit(
    runner: CliRunner,
    fake_llm: list[dict[str, Any]],
    isolated_cwd: Path,
    runs_root: Path,
) -> None:
    result = runner.invoke(
        app,
        ["chat", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
        input="hi\n/exit\n",
    )
    assert result.exit_code == 0, result.output
    assert "reply-1" in result.output
    assert len(fake_llm) == 1
    # Exactly one trajectory was written.
    assert len(list(runs_root.iterdir())) == 1


def test_chat_eof_exits_cleanly(
    runner: CliRunner,
    fake_llm: list[dict[str, Any]],
    isolated_cwd: Path,
    runs_root: Path,
) -> None:
    """No /exit — stdin closes after one line, REPL hits EOFError."""
    result = runner.invoke(
        app,
        ["chat", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
        input="hi\n",
    )
    assert result.exit_code == 0, result.output
    assert "reply-1" in result.output


def test_chat_quit_alias_exits(
    runner: CliRunner,
    fake_llm: list[dict[str, Any]],
    isolated_cwd: Path,
    runs_root: Path,
) -> None:
    result = runner.invoke(
        app,
        ["chat", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
        input="/quit\n",
    )
    assert result.exit_code == 0, result.output
    assert len(fake_llm) == 0


# ─── History carry + /clear ────────────────────────────────────────


def test_chat_two_turns_carry_history(
    runner: CliRunner,
    fake_llm: list[dict[str, Any]],
    isolated_cwd: Path,
    runs_root: Path,
) -> None:
    """The second call's ``messages`` must include both messages from
    the first turn (user prompt + assistant reply)."""
    result = runner.invoke(
        app,
        ["chat", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
        input="first\nsecond\n/exit\n",
    )
    assert result.exit_code == 0, result.output
    assert len(fake_llm) == 2

    first_messages = fake_llm[0]["messages"]
    second_messages = fake_llm[1]["messages"]

    assert first_messages == [{"role": "user", "content": "first"}]
    assert second_messages == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply-1"},
        {"role": "user", "content": "second"},
    ]


def test_chat_clear_resets_history(
    runner: CliRunner,
    fake_llm: list[dict[str, Any]],
    isolated_cwd: Path,
    runs_root: Path,
) -> None:
    """After ``/clear`` the next turn's ``messages`` must NOT contain
    the pre-/clear turn — verifies the slash command actually drops
    history rather than just printing a banner."""
    result = runner.invoke(
        app,
        ["chat", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
        input="first\n/clear\nsecond\n/exit\n",
    )
    assert result.exit_code == 0, result.output
    assert "history cleared" in result.output
    assert len(fake_llm) == 2

    second_messages = fake_llm[1]["messages"]
    # Post-/clear turn carries only the new prompt, no prior turns.
    assert second_messages == [{"role": "user", "content": "second"}]


# ─── Hygiene ───────────────────────────────────────────────────────


def test_chat_blank_lines_ignored(
    runner: CliRunner,
    fake_llm: list[dict[str, Any]],
    isolated_cwd: Path,
    runs_root: Path,
) -> None:
    """Blank lines should never trigger a model call."""
    result = runner.invoke(
        app,
        ["chat", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
        input="\n   \n\n/exit\n",
    )
    assert result.exit_code == 0, result.output
    assert len(fake_llm) == 0


def test_chat_last_command(
    runner: CliRunner,
    fake_llm: list[dict[str, Any]],
    isolated_cwd: Path,
    runs_root: Path,
) -> None:
    result = runner.invoke(
        app,
        ["chat", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
        input="hi\n/last\n/exit\n",
    )
    assert result.exit_code == 0, result.output
    # /last prints the full provenance block — the same fields ``run``
    # prints, which we know works.
    assert "trajectory_id" in result.output
    assert "audit" in result.output
    assert "run_dir" in result.output


def test_chat_last_with_no_turns_yet(
    runner: CliRunner,
    fake_llm: list[dict[str, Any]],
    isolated_cwd: Path,
    runs_root: Path,
) -> None:
    """``/last`` before any turn must not crash."""
    result = runner.invoke(
        app,
        ["chat", "--model", "ollama_chat/test", "--runs-root", str(runs_root)],
        input="/last\n/exit\n",
    )
    assert result.exit_code == 0, result.output
    assert "no turns yet" in result.output


def test_chat_help(runner: CliRunner) -> None:
    result = runner.invoke(app, ["chat", "--help"])
    assert result.exit_code == 0
    assert "--model" in result.output
    assert "--max-tokens" in result.output
    assert "history carries" in result.output
