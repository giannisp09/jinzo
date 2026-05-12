"""Entry point for ``python -m jinzo``.

Delegates to the Typer CLI app in :mod:`jinzo.cli`.
"""

from jinzo.cli import app

if __name__ == "__main__":
    app()
