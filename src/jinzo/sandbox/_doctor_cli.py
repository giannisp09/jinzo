"""``python -m jinzo.sandbox._doctor_cli`` — host preflight.

Used by ``make sandbox-doctor`` and the integration-test bootstrap
to print a structured diagnosis of the developer's docker setup
before anything else touches the daemon. Mitigates R-1.A in the
roadmap risk register (Docker permission drift between developer
laptops and CI runners).

Exit code 0 → all checks pass; 1 → at least one issue. The CLI
prints a human-readable report; ``--json`` emits the same data as
machine-readable JSON for CI consumption.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import sys

from jinzo.sandbox.base import KALI_DEFAULT_IMAGE
from jinzo.sandbox.docker import DEFAULT_NETWORK, sandbox_doctor


def _format(report: object) -> str:
    """Pretty-print a :class:`DoctorReport`."""
    if not dataclasses.is_dataclass(report):
        return str(report)
    d = dataclasses.asdict(report)  # type: ignore[arg-type]
    lines: list[str] = ["sandbox-doctor:"]
    for key in (
        "docker_present",
        "docker_version",
        "server_reachable",
        "cgroup_v2",
        "rootless",
        "network_present",
        "image_present",
        "egress_proxy_running",
    ):
        lines.append(f"  {key:>22} = {d.get(key)}")
    issues = d.get("issues") or ()
    if issues:
        lines.append("  issues:")
        for issue in issues:
            lines.append(f"    - {issue}")
    else:
        lines.append("  issues: none")
    return "\n".join(lines)


async def _amain(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m jinzo.sandbox._doctor_cli",
        description="Diagnose Docker host config for Jinzo Layer-A sandboxes.",
    )
    parser.add_argument("--image", default=KALI_DEFAULT_IMAGE)
    parser.add_argument("--network", default=DEFAULT_NETWORK)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    report = await sandbox_doctor(image=args.image, network=args.network)
    if args.json:
        sys.stdout.write(json.dumps(dataclasses.asdict(report), indent=2) + "\n")
    else:
        sys.stdout.write(_format(report) + "\n")
    return 0 if report.ok() else 1


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_amain(argv if argv is not None else sys.argv[1:]))


if __name__ == "__main__":
    raise SystemExit(main())
