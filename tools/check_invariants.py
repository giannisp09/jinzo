#!/usr/bin/env python3
"""CI shim — gate 2 of the invariant wall.

Prints stable ``INVARIANT_HASH`` lines for ``verifiers/`` and
``audit/`` plus a combined hash. CI asserts the printed values
against pinned references; the evolution loop calls
:func:`jinzo.evolution.invariants.compute_invariant_hashes`
programmatically after every meta-agent patch apply.

Phase 0: print-only (CI compares manually).
Phase 3: hard CI gate.
Phase 5.1: programmatic per-generation gate inside ``generate_loop``.

The hashing logic lives in ``src/jinzo/evolution/invariants.py`` so it
is unit-testable and reusable; this script is just the CLI surface.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Make ``src/`` importable when this file is run directly via the
# shebang (``python tools/check_invariants.py``) before the project
# is installed.
_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "src"))

from jinzo.evolution.invariants import INVARIANT_DIRS, compute_invariant_hashes  # noqa: E402


def main(repo_root: Path) -> int:
    hashes = compute_invariant_hashes(repo_root)
    for name in INVARIANT_DIRS:
        print(f"INVARIANT_HASH {name}=sha256:{hashes[name]}")
    print(f"INVARIANT_HASH combined=sha256:{hashes['combined']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(_REPO_ROOT))
