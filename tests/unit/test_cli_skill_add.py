"""Unit tests for ``jinzo skill add`` (M1.9, ADR 0008).

The command writes an :class:`MCPServerConfig` into
``~/.jinzo/skills.toml`` (overridable via ``--config`` and the
``JINZO_SKILLS_CONFIG`` env var). Tests cover:

* Happy path — registration writes the file with the expected
  shape, and a follow-up :func:`load_skills_config` round-trips.
* ``--name`` overrides the path stem.
* ``--arg`` / ``--env`` / ``--cwd`` propagate to the config.
* Duplicate handling — second invocation exits 2 unless ``--force``
  is passed.
* Bad inputs — invalid name, malformed --env — exit 1 with a
  structured error.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from jinzo.cli import app
from jinzo.mcp.skills_config import (
    SKILLS_CONFIG_ENV,
    load_skills_config,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def skills_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    target = tmp_path / "skills.toml"
    monkeypatch.setenv(SKILLS_CONFIG_ENV, str(target))
    return target


# ─── Happy path ─────────────────────────────────────────────────────


def test_skill_add_writes_minimal_config(
    runner: CliRunner,
    skills_config: Path,
) -> None:
    result = runner.invoke(
        app,
        ["skill", "add", "/usr/local/bin/nuclei-mcp"],
    )
    assert result.exit_code == 0, result.output
    assert "registered" in result.output
    loaded = load_skills_config(path=skills_config)
    assert "nuclei-mcp" in loaded
    cfg = loaded["nuclei-mcp"]
    assert cfg.command == "/usr/local/bin/nuclei-mcp"
    assert cfg.args == ()
    assert cfg.env == {}
    assert cfg.transport == "stdio"


def test_skill_add_name_override(
    runner: CliRunner,
    skills_config: Path,
) -> None:
    result = runner.invoke(
        app,
        [
            "skill",
            "add",
            "/usr/local/bin/some-binary",
            "--name",
            "nuclei",
        ],
    )
    assert result.exit_code == 0
    loaded = load_skills_config(path=skills_config)
    assert "nuclei" in loaded
    assert loaded["nuclei"].command == "/usr/local/bin/some-binary"


def test_skill_add_args_env_cwd(
    runner: CliRunner,
    skills_config: Path,
) -> None:
    result = runner.invoke(
        app,
        [
            "skill",
            "add",
            "/usr/local/bin/nuclei-mcp",
            "--name",
            "nuclei",
            "--arg",
            "--templates",
            "--arg",
            "/opt/templates",
            "--env",
            "GITHUB_TOKEN=ghp_x",
            "--env",
            "EMPTY=",
            "--cwd",
            "/work",
        ],
    )
    assert result.exit_code == 0, result.output
    cfg = load_skills_config(path=skills_config)["nuclei"]
    assert cfg.args == ("--templates", "/opt/templates")
    assert dict(cfg.env) == {"GITHUB_TOKEN": "ghp_x", "EMPTY": ""}
    assert cfg.cwd == "/work"


def test_skill_add_explicit_config_path_overrides_env(
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_target = tmp_path / "env.toml"
    monkeypatch.setenv(SKILLS_CONFIG_ENV, str(env_target))
    explicit = tmp_path / "explicit.toml"
    result = runner.invoke(
        app,
        [
            "skill",
            "add",
            "/usr/local/bin/nuclei-mcp",
            "--config",
            str(explicit),
        ],
    )
    assert result.exit_code == 0
    assert explicit.is_file()
    assert not env_target.exists()


# ─── Duplicate handling ────────────────────────────────────────────


def test_skill_add_duplicate_exits_2(
    runner: CliRunner,
    skills_config: Path,
) -> None:
    first = runner.invoke(app, ["skill", "add", "/usr/local/bin/nuclei-mcp"])
    assert first.exit_code == 0
    second = runner.invoke(app, ["skill", "add", "/usr/local/bin/nuclei-mcp"])
    assert second.exit_code == 2
    assert "already registered" in second.output


def test_skill_add_force_overwrites(
    runner: CliRunner,
    skills_config: Path,
) -> None:
    runner.invoke(app, ["skill", "add", "/old/path"])
    result = runner.invoke(
        app, ["skill", "add", "/new/path", "--force", "--name", "path"]
    )
    assert result.exit_code == 0
    loaded = load_skills_config(path=skills_config)
    assert loaded["path"].command == "/new/path"


# ─── Bad inputs ────────────────────────────────────────────────────


def test_skill_add_rejects_bad_name(
    runner: CliRunner,
    skills_config: Path,
) -> None:
    """Server names follow the lowercase identifier pattern. A
    capitalised name is rejected by the Pydantic validator and we
    surface that as exit 1."""
    result = runner.invoke(
        app,
        [
            "skill",
            "add",
            "/usr/local/bin/anything",
            "--name",
            "NotLowercase",
        ],
    )
    assert result.exit_code == 1
    assert "invalid" in result.output.lower()


def test_skill_add_rejects_malformed_env_pair(
    runner: CliRunner,
    skills_config: Path,
) -> None:
    result = runner.invoke(
        app,
        [
            "skill",
            "add",
            "/usr/local/bin/nuclei-mcp",
            "--env",
            "no-equals-sign",
        ],
    )
    assert result.exit_code != 0
    # Typer renders the BadParameter on stderr; with mix_stderr=True
    # (the default) it lands in result.output.
    assert "KEY=VALUE" in result.output or "is not KEY" in result.output


def test_skill_add_rejects_empty_env_key(
    runner: CliRunner,
    skills_config: Path,
) -> None:
    result = runner.invoke(
        app,
        [
            "skill",
            "add",
            "/usr/local/bin/nuclei-mcp",
            "--env",
            "=value",
        ],
    )
    assert result.exit_code != 0
