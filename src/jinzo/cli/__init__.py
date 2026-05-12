"""Typer command surface for Jinzo.

Hosts ``jinzo run``, ``jinzo trace show``, and
``jinzo trace replay --mode trace`` for Phase 0; Phase 1 adds tool
subcommands; Phase 5 adds ``jinzo evolve``. The ``jinzo`` console
script in ``pyproject.toml`` resolves to the :data:`app` re-exported
here.
"""

from jinzo.cli.main import app, trace_app

__all__ = ["app", "trace_app"]
