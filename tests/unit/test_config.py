"""Unit tests for ``jinzo.config`` — layered settings precedence."""

from __future__ import annotations

import os
import textwrap
from pathlib import Path

import pytest
from pydantic import ValidationError

from jinzo.config import Settings, bootstrap_environment


@pytest.fixture(autouse=True)
def isolated_filesystem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run each test in an empty CWD with an isolated XDG_CONFIG_HOME.

    Without this the actual repo's ``jinzo.toml`` and the dev's
    ``~/.config/jinzo/jinzo.toml`` would leak into test outcomes.
    """
    cwd = tmp_path / "project"
    cwd.mkdir()
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    # Clear any JINZO_* env vars the host may have set.
    for k in list(os.environ):
        if k.startswith("JINZO_"):
            monkeypatch.delenv(k, raising=False)
    return cwd


def test_defaults_when_no_toml() -> None:
    s = Settings()
    assert s.schema_version == "1"
    assert s.agent.default_model == "anthropic/claude-sonnet-4-5"
    assert s.agent.max_steps == 50
    assert s.sandbox.tool_exec.backend == "docker"
    assert s.sandbox.meta_agent.backend == "microsandbox"
    assert s.evolution.parent_selection == "score_prop"
    assert s.evolution.invariant_dirs == ["verifiers/", "audit/"]
    assert s.engagement.name == "demo-engagement"


def test_project_toml_overrides_defaults(isolated_filesystem: Path) -> None:
    (isolated_filesystem / "jinzo.toml").write_text(
        textwrap.dedent(
            """
            schema_version = "1"
            [agent]
            default_model = "anthropic/claude-haiku-4-5"
            max_steps = 7
            [engagement]
            name = "from-project-toml"
            """
        )
    )
    s = Settings()
    assert s.agent.default_model == "anthropic/claude-haiku-4-5"
    assert s.agent.max_steps == 7
    assert s.engagement.name == "from-project-toml"
    # Untouched fields keep defaults.
    assert s.agent.max_cost_usd == 5.00


def test_user_toml_overrides_project_toml(
    isolated_filesystem: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (isolated_filesystem / "jinzo.toml").write_text(
        '[agent]\ndefault_model = "from-project"\n'
    )
    xdg = Path(os.environ["XDG_CONFIG_HOME"])
    user_toml = xdg / "jinzo" / "jinzo.toml"
    user_toml.parent.mkdir(parents=True)
    user_toml.write_text('[agent]\ndefault_model = "from-user"\n')

    s = Settings()
    assert s.agent.default_model == "from-user"


def test_env_overrides_toml(
    isolated_filesystem: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (isolated_filesystem / "jinzo.toml").write_text(
        '[agent]\ndefault_model = "from-toml"\nmax_steps = 10\n'
    )
    monkeypatch.setenv("JINZO_AGENT__DEFAULT_MODEL", "from-env")
    monkeypatch.setenv("JINZO_AGENT__MAX_STEPS", "99")

    s = Settings()
    assert s.agent.default_model == "from-env"
    assert s.agent.max_steps == 99


def test_init_kwargs_override_env(
    isolated_filesystem: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JINZO_AGENT__DEFAULT_MODEL", "from-env")

    s = Settings(agent={"default_model": "from-init"})  # type: ignore[arg-type]
    assert s.agent.default_model == "from-init"


def test_nested_sandbox_section_loads(isolated_filesystem: Path) -> None:
    (isolated_filesystem / "jinzo.toml").write_text(
        textwrap.dedent(
            """
            [sandbox.tool_exec]
            backend = "gvisor"
            runtime = "runsc"
            egress_allowlist = ["10.0.0.0/8"]
            [sandbox.meta_agent]
            backend = "e2b"
            generation_timeout_sec = 600
            """
        )
    )
    s = Settings()
    assert s.sandbox.tool_exec.backend == "gvisor"
    assert s.sandbox.tool_exec.runtime == "runsc"
    assert s.sandbox.tool_exec.egress_allowlist == ["10.0.0.0/8"]
    assert s.sandbox.meta_agent.backend == "e2b"
    assert s.sandbox.meta_agent.generation_timeout_sec == 600


def test_invalid_literal_rejected(isolated_filesystem: Path) -> None:
    (isolated_filesystem / "jinzo.toml").write_text(
        '[sandbox.tool_exec]\nbackend = "not-a-real-backend"\n'
    )
    with pytest.raises(ValidationError):
        Settings()


def test_bootstrap_environment_populates_os_environ(
    isolated_filesystem: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_HOST", raising=False)

    (isolated_filesystem / ".env").write_text(
        "ANTHROPIC_API_KEY=sk-test-123\nLANGFUSE_HOST=http://lf.local\n"
    )
    bootstrap_environment(isolated_filesystem / ".env")

    assert os.environ["ANTHROPIC_API_KEY"] == "sk-test-123"
    assert os.environ["LANGFUSE_HOST"] == "http://lf.local"


def test_bootstrap_environment_does_not_override_existing(
    isolated_filesystem: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "preexisting")
    (isolated_filesystem / ".env").write_text("ANTHROPIC_API_KEY=from-dotenv\n")
    bootstrap_environment(isolated_filesystem / ".env")
    assert os.environ["ANTHROPIC_API_KEY"] == "preexisting"


def test_bootstrap_environment_handles_missing_file(tmp_path: Path) -> None:
    # Should be a no-op, not an exception.
    bootstrap_environment(tmp_path / "does-not-exist.env")
    bootstrap_environment(None)
