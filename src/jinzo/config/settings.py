"""Pydantic-settings models with layered precedence.

The schema mirrors ``jinzo.toml`` (tech-stack.md §15). Section names in
TOML map to nested models here; ``__`` is the env-var nesting
delimiter, so::

    [agent]
    default_model = "..."

is overridden by ``JINZO_AGENT__DEFAULT_MODEL=...``, which is in turn
overridden by passing ``agent={"default_model": "..."}`` into the
``Settings(...)`` constructor (the path the CLI uses).

Precedence order, highest first:

1. Init kwargs (CLI)
2. Process environment (``JINZO_*``)
3. ``.env`` file (``JINZO_*`` keys; provider keys also injected into
   ``os.environ`` by :func:`bootstrap_environment` so LiteLLM sees
   them)
4. ``${XDG_CONFIG_HOME:-~/.config}/jinzo/jinzo.toml`` (per-user)
5. ``./jinzo.toml`` (project-local)
6. Field defaults
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

PROJECT_TOML_NAME = "jinzo.toml"


def _user_config_path() -> Path:
    """``${XDG_CONFIG_HOME:-~/.config}/jinzo/jinzo.toml``."""
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "jinzo" / "jinzo.toml"


# ─── Section models ───────────────────────────────────────────────


class AgentSettings(BaseModel):
    """``[agent]`` — harness loop budget and model selection."""

    default_model: str = "anthropic/claude-sonnet-4-5"
    fallback_models: list[str] = Field(default_factory=list)
    max_steps: int = 50
    max_cost_usd: float = 5.00


class ToolExecSandboxSettings(BaseModel):
    """``[sandbox.tool_exec]`` — Layer A defaults (tech-stack.md §11)."""

    backend: Literal["docker", "gvisor", "nsjail"] = "docker"
    image: str = "kalilinux/kali-rolling"
    egress_allowlist: list[str] = Field(default_factory=list)
    runtime: Literal["runc", "runsc"] = "runc"
    # Resource caps applied via cgroups (M1.1). Values are deliberately
    # tight — recon traffic fits comfortably; a fork-bomb / mem-bomb
    # from inside the sandbox does not survive.
    memory_mb: int = 1024
    cpus: float = 2.0
    pids: int = 256
    tmpfs_mb: int = 256
    network: str = "jinzo-egress"
    """Project-private bridge network the sandbox attaches to. The
    egress-proxy sidecar lives on the same bridge."""
    egress_proxy_url: str | None = None
    """If set, sandboxes export ``HTTP(S)_PROXY`` pointing here so
    outbound traffic is forced through tinyproxy. ``None`` means the
    deny-all default with no proxy egress at all."""


class MetaAgentSandboxSettings(BaseModel):
    """``[sandbox.meta_agent]`` — Layer B defaults (tech-stack.md §11)."""

    backend: Literal["microsandbox", "e2b", "docker"] = "microsandbox"
    generation_timeout_sec: int = 21600


class SandboxSettings(BaseModel):
    """``[sandbox.*]`` — three-layer sandbox config (tech-stack.md §11)."""

    tool_exec: ToolExecSandboxSettings = Field(default_factory=ToolExecSandboxSettings)
    meta_agent: MetaAgentSandboxSettings = Field(default_factory=MetaAgentSandboxSettings)


class EvolutionSettings(BaseModel):
    """``[evolution]`` — HyperAgents-style evolutionary loop (tech-stack.md §10)."""

    parent_selection: Literal["score_prop", "random"] = "score_prop"
    staged_eval_threshold: float = 0.0
    max_generations: int = 50
    invariant_dirs: list[str] = Field(default_factory=lambda: ["verifiers/", "audit/"])


class EngagementSettings(BaseModel):
    """``[engagement]`` — legal/ethical boundary (tech-stack.md §15; risk #7)."""

    name: str = "demo-engagement"
    scope_cidrs: list[str] = Field(default_factory=list)
    scope_hosts: list[str] = Field(default_factory=list)


# ─── Root settings + layered source resolution ────────────────────


class Settings(BaseSettings):
    """Top-level Jinzo configuration."""

    schema_version: str = "1"
    agent: AgentSettings = Field(default_factory=AgentSettings)
    sandbox: SandboxSettings = Field(default_factory=SandboxSettings)
    evolution: EvolutionSettings = Field(default_factory=EvolutionSettings)
    engagement: EngagementSettings = Field(default_factory=EngagementSettings)

    model_config = SettingsConfigDict(
        env_prefix="JINZO_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Source ordering: earlier in tuple → higher priority."""
        sources: list[PydanticBaseSettingsSource] = [
            init_settings,
            env_settings,
            dotenv_settings,
        ]
        user_toml = _user_config_path()
        if user_toml.is_file():
            sources.append(TomlConfigSettingsSource(settings_cls, toml_file=user_toml))
        proj_toml = Path(PROJECT_TOML_NAME)
        if proj_toml.is_file():
            sources.append(TomlConfigSettingsSource(settings_cls, toml_file=proj_toml))
        sources.append(file_secret_settings)
        return tuple(sources)


# ─── Module-level singleton + bootstrap ───────────────────────────


_settings: Settings | None = None


def get_settings() -> Settings:
    """Return the process-wide :class:`Settings` instance.

    First call constructs and caches; subsequent calls return the same
    object. Tests that need a fresh load should call
    :func:`reset_settings`.
    """
    global _settings  # noqa: PLW0603
    if _settings is None:
        _settings = Settings()
    return _settings


def reset_settings() -> None:
    """Drop the cached singleton. Test-only."""
    global _settings  # noqa: PLW0603
    _settings = None


def bootstrap_environment(env_file: Path | str | None = ".env") -> None:
    """Inject ``.env`` into ``os.environ`` so LiteLLM (and other libs
    that read the process environment directly) see provider keys.

    pydantic-settings reads ``.env`` into the :class:`Settings` model
    but does NOT populate ``os.environ`` — that is what this function
    does. Idempotent; existing env vars are not overwritten.
    """
    if env_file is None:
        return
    path = Path(env_file)
    if not path.is_file():
        return
    load_dotenv(path, override=False)
