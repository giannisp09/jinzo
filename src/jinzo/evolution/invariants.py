"""Invariant wall — the read-side of the three-gate guard.

Provides ``hash_directory`` and ``compute_invariant_hashes`` for use
by the CI shim (``tools/check_invariants.py``) and, in Phase 5.1, by
``generate_loop`` after every meta-agent patch apply. Failure marks
the generation ``valid_parent=False``.

Complements the read-only filesystem mount (gate 1) and the
hash-pinning re-check at archive update (gate 3); this module is the
gate-2 logic (tech-stack.md §10 "two invariants"; roadmap.md risk #2).

The hash is intentionally implementation-stable: file contents are
read in binary mode and each entry contributes
``<relpath>\\0<sha256(content)>\\n`` to a buffer that is then hashed.
Sorting is by POSIX-style relative path so the result is identical
across operating systems. Generated artifacts (``__pycache__/``,
``*.pyc``, ``.pytest_cache/``, etc.) are excluded — only source-tree
contents count.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

INVARIANT_DIRS: tuple[str, ...] = ("verifiers", "audit")
"""Directories that are read-only to the evolutionary meta-agent."""

EXCLUDE_DIR_NAMES: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)
EXCLUDE_FILE_SUFFIXES: tuple[str, ...] = (".pyc", ".pyo")


def _is_excluded(path: Path, root: Path) -> bool:
    rel_parts = path.relative_to(root).parts
    if any(part in EXCLUDE_DIR_NAMES for part in rel_parts):
        return True
    return path.suffix in EXCLUDE_FILE_SUFFIXES


def hash_directory(root: Path) -> str:
    """Stable SHA-256 over a directory tree.

    Walks ``root`` recursively, hashes each regular file's contents
    (skipping generated artifacts), and combines
    ``<relpath>\\0<sha256>\\n`` lines (sorted by relpath) into a
    single SHA-256.
    """
    if not root.is_dir():
        raise FileNotFoundError(f"invariant directory missing: {root}")

    h = hashlib.sha256()
    entries = sorted(
        path for path in root.rglob("*") if path.is_file() and not _is_excluded(path, root)
    )
    for path in entries:
        rel = path.relative_to(root).as_posix()
        file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        h.update(file_hash.encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


def compute_invariant_hashes(repo_root: Path) -> dict[str, str]:
    """Return ``{name: hex_digest, ..., 'combined': hex_digest}``.

    The ``combined`` digest is a SHA-256 over ``<name>\\0<digest>\\n``
    lines for each invariant directory, in :data:`INVARIANT_DIRS`
    order — stable across runs and platforms.
    """
    result: dict[str, str] = {}
    combined = hashlib.sha256()
    for name in INVARIANT_DIRS:
        digest = hash_directory(repo_root / name)
        result[name] = digest
        combined.update(name.encode("utf-8"))
        combined.update(b"\x00")
        combined.update(digest.encode("ascii"))
        combined.update(b"\n")
    result["combined"] = combined.hexdigest()
    return result
