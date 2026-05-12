"""Integration-test fixtures.

The integration suite is gated on ``JINZO_INTEGRATION=1`` so that
``make test`` (which is the default check on every commit) does not
require docker. ``make test-integration`` flips the env var on.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest

from jinzo.sandbox.docker import DEFAULT_NETWORK

if TYPE_CHECKING:
    from collections.abc import Iterator

INTEGRATION_ENV = "JINZO_INTEGRATION"
INTEGRATION_IMAGE_ENV = "JINZO_INTEGRATION_IMAGE"
DEFAULT_INTEGRATION_IMAGE = "alpine:3.20"
"""Smaller than Kali — the M1.1 invariants (cap-drop, read-only,
cgroups, OOM, egress) hold for *any* image; we test them on alpine
to keep CI pulls fast. Kali-specific behaviour is exercised in M1.4
where the nmap wrapper actually runs."""


def _docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        proc = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0 and bool(proc.stdout.strip())


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """Auto-skip integration tests unless ``JINZO_INTEGRATION=1`` and
    docker is reachable. Lets contributors run ``pytest tests/`` on a
    laptop without the daemon and still see green."""
    if os.environ.get(INTEGRATION_ENV) != "1":
        skip = pytest.mark.skip(reason=f"set {INTEGRATION_ENV}=1 to enable integration tests")
        for item in items:
            if "integration" in item.keywords:
                item.add_marker(skip)
        return
    if not _docker_available():
        skip = pytest.mark.skip(reason="docker daemon not reachable on this host")
        for item in items:
            if "integration" in item.keywords:
                item.add_marker(skip)


@pytest.fixture(scope="session")
def integration_image() -> str:
    return os.environ.get(INTEGRATION_IMAGE_ENV) or DEFAULT_INTEGRATION_IMAGE


@pytest.fixture(scope="session", autouse=True)
def _pull_integration_image(integration_image: str) -> None:
    """Pull the integration image once at session start.

    Pulling inside ``async with LocalDockerSandbox(...)`` would race
    test time-outs on slow networks; we pre-pull and let individual
    tests assume the image is local.
    """
    if os.environ.get(INTEGRATION_ENV) != "1" or not _docker_available():
        return
    subprocess.run(
        ["docker", "pull", integration_image],
        check=False,
        capture_output=True,
        timeout=300,
    )


@pytest.fixture(scope="session", autouse=True)
def _ensure_egress_network() -> Iterator[None]:
    """Ensure the project-private ``jinzo-egress`` bridge exists.

    The hardened sandbox in ``LocalDockerSandbox`` attaches to this
    network unconditionally. ``make sandbox-lab-up`` creates it, but
    ``make test-integration`` should not require operators to bring
    the lab up first — the integration suite tests *the sandbox
    abstraction*, not the lab fixtures.

    If the network already exists (e.g. ``sandbox-lab-up`` was run),
    we leave it in place; otherwise we create a minimal bridge for
    the duration of the session and tear it down on exit. Cleanup is
    best-effort: a still-attached container during teardown will fail
    the rm and leave the network behind, which is fine — the next
    session reuses it.
    """
    if os.environ.get(INTEGRATION_ENV) != "1" or not _docker_available():
        yield
        return

    inspect = subprocess.run(
        ["docker", "network", "inspect", DEFAULT_NETWORK],
        check=False,
        capture_output=True,
        timeout=10,
    )
    created = False
    if inspect.returncode != 0:
        create = subprocess.run(
            ["docker", "network", "create", "--driver", "bridge", DEFAULT_NETWORK],
            check=False,
            capture_output=True,
            timeout=10,
        )
        created = create.returncode == 0
    try:
        yield
    finally:
        if created:
            subprocess.run(
                ["docker", "network", "rm", DEFAULT_NETWORK],
                check=False,
                capture_output=True,
                timeout=10,
            )
