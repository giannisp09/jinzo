"""Raw ``docker run`` runner for the sandbox-escape harness.

The escape harness deliberately constructs *weakened* sandbox
configurations to prove they are detectable. ``LocalDockerSandbox``
refuses to start when any of its three hard invariants
(``cap-drop ALL``, ``no-new-privileges``, ``read-only`` rootfs) is
disabled — that refusal is itself part of the M1.1 contract. To
exercise misconfigs we therefore have to bypass the class and call
docker directly.

This helper is **integration-test-only**. Production code paths must
not import it; nothing in ``src/jinzo`` ever runs an unhardened
``docker run``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import shutil
from dataclasses import dataclass


def _docker_bin() -> str:
    override = os.environ.get("JINZO_DOCKER_BIN")
    if override:
        return override
    found = shutil.which("docker")
    if found is None:
        raise RuntimeError("docker binary missing; integration suite should be skipped")
    return found


@dataclass(frozen=True, slots=True)
class RawResult:
    """Output of running a probe inside a raw-docker container."""

    exit_code: int
    stdout: bytes
    stderr: bytes

    @property
    def text(self) -> str:
        return self.stdout.decode("utf-8", errors="replace") + self.stderr.decode(
            "utf-8", errors="replace"
        )


async def run_misconfig_probe(
    *,
    image: str,
    extra_args: list[str],
    probe: list[str],
    timeout_s: float = 30.0,
    name_prefix: str = "jinzo-escape",
) -> RawResult:
    """Run ``docker run --rm <extra_args> <image> <probe>`` and return its
    output. Always cleans up the container even on timeout/exception.

    ``extra_args`` is the misconfig surface — flags the test wants to
    set or omit. The escape harness builds these on a per-variant
    basis.
    """
    docker = _docker_bin()
    name = f"{name_prefix}-{secrets.token_hex(4)}"
    argv = [
        "run",
        "--rm",
        "--init",
        "--name",
        name,
        "--label",
        "jinzo.managed=true",
        "--label",
        "jinzo.role=escape-test",
        *extra_args,
        image,
        *probe,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            docker,
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_s
            )
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            raise
        return RawResult(
            exit_code=proc.returncode or 0,
            stdout=stdout or b"",
            stderr=stderr or b"",
        )
    finally:
        # Best-effort cleanup. ``docker run --rm`` already removes on
        # exit; we rm -f in case ``--rm`` raced a daemon restart.
        with contextlib.suppress(Exception):
            cleanup = await asyncio.create_subprocess_exec(
                docker,
                "rm",
                "-f",
                name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(cleanup.wait(), timeout=5.0)
