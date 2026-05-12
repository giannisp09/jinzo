"""Unit tests for :mod:`jinzo.mcp.skills_config` (M1.9, ADR 0008).

Covers:

* Round-trip — write a configs dict, load it back, get the same
  :class:`MCPServerConfig` instances.
* Missing file → empty dict (first-run friendliness).
* Parse errors — bad TOML, wrong shape, mismatched name.
* :func:`add_server` — duplicate detection + ``--force`` override.
* ``$JINZO_SKILLS_CONFIG`` override is honoured.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from jinzo.mcp.client import MCPServerConfig
from jinzo.mcp.skills_config import (
    SCHEMA_VERSION,
    SKILLS_CONFIG_ENV,
    SkillsConfigDuplicateError,
    SkillsConfigParseError,
    add_server,
    default_skills_config_path,
    load_skills_config,
    save_skills_config,
)

if TYPE_CHECKING:
    from pathlib import Path


def _cfg(name: str = "nuclei", command: str = "/bin/nuclei-mcp") -> MCPServerConfig:
    return MCPServerConfig(name=name, command=command)


# ─── round-trip ─────────────────────────────────────────────────────


def test_roundtrip_minimal(tmp_path: Path) -> None:
    target = tmp_path / "skills.toml"
    save_skills_config({"nuclei": _cfg()}, path=target)
    loaded = load_skills_config(path=target)
    assert loaded == {"nuclei": _cfg()}


def test_roundtrip_full_payload(tmp_path: Path) -> None:
    target = tmp_path / "skills.toml"
    cfg = MCPServerConfig(
        name="nuclei",
        command="/usr/local/bin/nuclei-mcp",
        args=("--templates", "/opt/templates"),
        env={"GITHUB_TOKEN": "ghp_x"},
        cwd="/work",
    )
    save_skills_config({cfg.name: cfg}, path=target)
    loaded = load_skills_config(path=target)
    got = loaded[cfg.name]
    assert got.command == cfg.command
    assert got.args == cfg.args
    assert dict(got.env) == dict(cfg.env)
    assert got.cwd == cfg.cwd


def test_save_creates_parent_dir(tmp_path: Path) -> None:
    target = tmp_path / "deep" / "subdir" / "skills.toml"
    save_skills_config({"a": _cfg("a")}, path=target)
    assert target.is_file()


def test_save_writes_schema_version(tmp_path: Path) -> None:
    target = tmp_path / "skills.toml"
    save_skills_config({"a": _cfg("a")}, path=target)
    text = target.read_text()
    assert f'schema_version = "{SCHEMA_VERSION}"' in text


def test_save_sorts_servers_by_name(tmp_path: Path) -> None:
    target = tmp_path / "skills.toml"
    save_skills_config(
        {"zeta": _cfg("zeta"), "alpha": _cfg("alpha"), "mu": _cfg("mu")},
        path=target,
    )
    text = target.read_text()
    assert text.index("[mcp_servers.alpha]") < text.index("[mcp_servers.mu]")
    assert text.index("[mcp_servers.mu]") < text.index("[mcp_servers.zeta]")


# ─── missing / empty ────────────────────────────────────────────────


def test_load_missing_file_returns_empty(tmp_path: Path) -> None:
    assert load_skills_config(path=tmp_path / "absent.toml") == {}


def test_load_file_without_servers_block_returns_empty(tmp_path: Path) -> None:
    target = tmp_path / "skills.toml"
    target.write_text(f'schema_version = "{SCHEMA_VERSION}"\n')
    assert load_skills_config(path=target) == {}


# ─── parse errors ──────────────────────────────────────────────────


def test_load_rejects_invalid_toml(tmp_path: Path) -> None:
    target = tmp_path / "skills.toml"
    target.write_text("this is = not = valid = toml\n")
    with pytest.raises(SkillsConfigParseError, match="not valid"):
        load_skills_config(path=target)


def test_load_rejects_wrong_servers_shape(tmp_path: Path) -> None:
    target = tmp_path / "skills.toml"
    target.write_text("mcp_servers = [1, 2, 3]\n")
    with pytest.raises(SkillsConfigParseError, match="must be a table"):
        load_skills_config(path=target)


def test_load_rejects_non_table_entry(tmp_path: Path) -> None:
    target = tmp_path / "skills.toml"
    target.write_text(
        "[mcp_servers]\n"
        'nuclei = "/usr/bin/nuclei-mcp"\n'
    )
    with pytest.raises(SkillsConfigParseError, match="must be a table"):
        load_skills_config(path=target)


def test_load_rejects_mismatched_name(tmp_path: Path) -> None:
    target = tmp_path / "skills.toml"
    target.write_text(
        "[mcp_servers.nuclei]\n"
        'name = "different"\n'
        'command = "/bin/true"\n'
    )
    with pytest.raises(SkillsConfigParseError, match="name="):
        load_skills_config(path=target)


def test_load_rejects_invalid_entry(tmp_path: Path) -> None:
    target = tmp_path / "skills.toml"
    # transport must be 'stdio' per ADR 0008.
    target.write_text(
        "[mcp_servers.nuclei]\n"
        'command = "/bin/true"\n'
        'transport = "streamable-http"\n'
    )
    with pytest.raises(SkillsConfigParseError, match="invalid"):
        load_skills_config(path=target)


# ─── add_server ────────────────────────────────────────────────────


def test_add_server_writes_then_loads(tmp_path: Path) -> None:
    target = tmp_path / "skills.toml"
    written = add_server(_cfg("nuclei"), path=target)
    assert written == target
    loaded = load_skills_config(path=target)
    assert "nuclei" in loaded


def test_add_server_rejects_duplicate(tmp_path: Path) -> None:
    target = tmp_path / "skills.toml"
    add_server(_cfg("nuclei"), path=target)
    with pytest.raises(SkillsConfigDuplicateError) as excinfo:
        add_server(_cfg("nuclei"), path=target)
    assert excinfo.value.name == "nuclei"


def test_add_server_force_overwrites(tmp_path: Path) -> None:
    target = tmp_path / "skills.toml"
    add_server(_cfg("nuclei", "/old"), path=target)
    add_server(_cfg("nuclei", "/new"), path=target, force=True)
    loaded = load_skills_config(path=target)
    assert loaded["nuclei"].command == "/new"


def test_add_server_preserves_other_entries(tmp_path: Path) -> None:
    target = tmp_path / "skills.toml"
    add_server(_cfg("a"), path=target)
    add_server(_cfg("b"), path=target)
    loaded = load_skills_config(path=target)
    assert {"a", "b"} == loaded.keys()


# ─── env override ──────────────────────────────────────────────────


def test_env_override_changes_default_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    custom = tmp_path / "elsewhere.toml"
    monkeypatch.setenv(SKILLS_CONFIG_ENV, str(custom))
    assert default_skills_config_path() == custom


def test_default_path_falls_back_to_home(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv(SKILLS_CONFIG_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_skills_config_path() == tmp_path / ".jinzo" / "skills.toml"
