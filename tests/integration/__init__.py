"""Jinzo integration test package.

Marked as a package so the M1.2 escape harness can ``from
._raw_docker import run_misconfig_probe`` — the helper is
deliberately not part of ``src/jinzo``: nothing in production code
should ever construct an unhardened ``docker run``.
"""
