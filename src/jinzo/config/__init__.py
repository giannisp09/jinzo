"""Configuration — ``pydantic-settings`` v2 with TOML.

``jinzo.toml`` for runtime config, ``pyproject.toml`` for project
metadata only (PEP 621), ``.env`` for secrets. Layered precedence:
CLI args > env > ``.env`` > ``~/.config/jinzo/jinzo.toml`` >
``./jinzo.toml`` > defaults (tech-stack.md §15).
"""
