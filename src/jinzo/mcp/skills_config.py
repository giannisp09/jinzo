"""``~/.jinzo/skills.toml`` — operator-installed MCP server registry.

The file is the on-disk shape behind ``jinzo skill add`` (M1.9). It
holds one ``[mcp_servers.<name>]`` table per MCP server the operator
has registered. Each table round-trips to :class:`MCPServerConfig`
— the round-trip is the canonical contract; tests verify it
byte-stable.

Format::

    schema_version = "1"

    [mcp_servers.nuclei]
    command   = "/usr/local/bin/nuclei-mcp"
    args      = ["--templates", "/opt/templates"]
    env       = { GITHUB_TOKEN = "ghp_..." }
    transport = "stdio"

The default location is ``~/.jinzo/skills.toml``. The path is
overridable for tests via the ``JINZO_SKILLS_CONFIG`` env var, and at
the API level via the explicit ``path=`` argument on the public
functions. We never read the operator's HOME at module-import time —
:func:`default_skills_config_path` is a function so test fixtures
that patch HOME work as expected.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any

import tomli_w

from jinzo.mcp.client import MCPServerConfig

SCHEMA_VERSION = "1"

SKILLS_CONFIG_FILENAME = "skills.toml"

SKILLS_CONFIG_ENV = "JINZO_SKILLS_CONFIG"


def default_skills_config_path() -> Path:
    """Return the resolved path to ``~/.jinzo/skills.toml``.

    Honours ``$JINZO_SKILLS_CONFIG`` for tests and operator overrides;
    otherwise falls back to the per-user default."""
    override = os.environ.get(SKILLS_CONFIG_ENV)
    if override:
        return Path(override)
    return Path.home() / ".jinzo" / SKILLS_CONFIG_FILENAME


class SkillsConfigError(Exception):
    """Base class for skills-config read/write failures.

    Distinct error type so the CLI's ``jinzo skill add`` can map a
    parse failure to exit code 1 and a path collision to exit code 2,
    without re-raising as a generic ``OSError``."""


class SkillsConfigParseError(SkillsConfigError):
    """The file exists but is not valid TOML, or the top-level
    structure does not match the schema."""


class SkillsConfigDuplicateError(SkillsConfigError):
    """A server with the requested name is already registered.

    The CLI uses :meth:`SkillsConfigDuplicateError.name` to render a
    helpful message ("re-run with --force or --name to override").
    """

    def __init__(self, name: str) -> None:
        super().__init__(f"server {name!r} already registered")
        self.name = name


def load_skills_config(
    path: Path | None = None,
) -> dict[str, MCPServerConfig]:
    """Read ``skills.toml`` and return a name → config mapping.

    A missing file returns an empty dict — first-run is the common
    case and forcing the operator to ``touch`` the file before the
    first ``skill add`` would be friction for no benefit.

    Raises :class:`SkillsConfigParseError` if the file exists but
    cannot be parsed, or if a server entry fails the typed schema.
    """
    target = path or default_skills_config_path()
    if not target.is_file():
        return {}
    try:
        raw_bytes = target.read_bytes()
    except OSError as exc:
        raise SkillsConfigParseError(
            f"failed to read {target}: {exc}"
        ) from exc
    try:
        data = tomllib.loads(raw_bytes.decode("utf-8", errors="strict"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise SkillsConfigParseError(
            f"{target} is not valid UTF-8 TOML: {exc}"
        ) from exc

    servers_block = data.get("mcp_servers")
    if servers_block is None:
        return {}
    if not isinstance(servers_block, dict):
        raise SkillsConfigParseError(
            f"{target}: [mcp_servers] must be a table, got "
            f"{type(servers_block).__name__}"
        )

    out: dict[str, MCPServerConfig] = {}
    for name, entry in servers_block.items():
        if not isinstance(entry, dict):
            raise SkillsConfigParseError(
                f"{target}: [mcp_servers.{name}] must be a table"
            )
        # The entry's ``name`` defaults to the table key when absent.
        # Operators rarely write a redundant ``name = ...`` so this
        # keeps the on-disk format terse; we still validate that an
        # explicit name matches the table key when both are present.
        explicit_name = entry.get("name", name)
        if explicit_name != name:
            raise SkillsConfigParseError(
                f"{target}: [mcp_servers.{name}] declares name="
                f"{explicit_name!r}; must match the table key"
            )
        try:
            cfg = MCPServerConfig.model_validate({**entry, "name": name})
        except (ValueError, TypeError) as exc:
            raise SkillsConfigParseError(
                f"{target}: [mcp_servers.{name}] invalid: {exc}"
            ) from exc
        out[name] = cfg
    return out


def save_skills_config(
    configs: dict[str, MCPServerConfig],
    *,
    path: Path | None = None,
) -> Path:
    """Write the canonical TOML shape and return the path written.

    Parent directories are created on demand (the first ``skill add``
    is also the moment ``~/.jinzo/`` first comes into existence for
    a fresh install). Output is sorted by server name so file diffs
    are reviewable across re-saves."""
    target = path or default_skills_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"schema_version": SCHEMA_VERSION}
    servers_block: dict[str, dict[str, Any]] = {}
    for name in sorted(configs):
        cfg = configs[name]
        entry: dict[str, Any] = {
            "command": cfg.command,
            "transport": cfg.transport,
        }
        if cfg.args:
            entry["args"] = list(cfg.args)
        if cfg.env:
            entry["env"] = dict(cfg.env)
        if cfg.cwd is not None:
            entry["cwd"] = cfg.cwd
        servers_block[name] = entry
    if servers_block:
        payload["mcp_servers"] = servers_block
    target.write_bytes(tomli_w.dumps(payload).encode("utf-8"))
    return target


def add_server(
    config: MCPServerConfig,
    *,
    path: Path | None = None,
    force: bool = False,
) -> Path:
    """Register one server in the skills config, returning the path
    written.

    Raises :class:`SkillsConfigDuplicateError` if a server with the
    same name is already registered and ``force`` is ``False``. The
    CLI surfaces the error as exit code 2 so scripts can branch on
    "already there" without parsing the message."""
    existing = load_skills_config(path=path)
    if config.name in existing and not force:
        raise SkillsConfigDuplicateError(config.name)
    existing[config.name] = config
    return save_skills_config(existing, path=path)


__all__ = [
    "SCHEMA_VERSION",
    "SKILLS_CONFIG_ENV",
    "SKILLS_CONFIG_FILENAME",
    "SkillsConfigDuplicateError",
    "SkillsConfigError",
    "SkillsConfigParseError",
    "add_server",
    "default_skills_config_path",
    "load_skills_config",
    "save_skills_config",
]
