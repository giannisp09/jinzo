"""Typer command surface for Jinzo.

Hosts ``jinzo run``, ``jinzo repl``, ``jinzo tui``, ``jinzo skill ...``,
``jinzo trace ...``, ``jinzo eval ...``, ``jinzo data ...``, and
``jinzo evolve ...`` subcommands. Each command is a thin wrapper around
a harness function returning Pydantic models, so server mode can expose
the same operations without rewrites (tech-stack.md §13).
"""
