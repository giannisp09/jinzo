"""Unit tests for ``jinzo.evolution.invariants`` — directory hashing."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from jinzo.evolution.invariants import (
    INVARIANT_DIRS,
    compute_invariant_hashes,
    hash_directory,
)

if TYPE_CHECKING:
    from pathlib import Path


def _seed_invariant_tree(root: Path) -> None:
    (root / "verifiers").mkdir()
    (root / "verifiers" / "__init__.py").write_text("# v\n")
    (root / "verifiers" / "flag.py").write_text("# flag\n")
    (root / "audit").mkdir()
    (root / "audit" / "__init__.py").write_text("# a\n")
    (root / "audit" / "log.py").write_text("# log\n")


def test_hash_is_deterministic(tmp_path: Path) -> None:
    _seed_invariant_tree(tmp_path)
    h1 = hash_directory(tmp_path / "verifiers")
    h2 = hash_directory(tmp_path / "verifiers")
    assert h1 == h2
    assert len(h1) == 64  # sha256 hex


def test_hash_changes_when_content_changes(tmp_path: Path) -> None:
    _seed_invariant_tree(tmp_path)
    before = hash_directory(tmp_path / "verifiers")
    (tmp_path / "verifiers" / "flag.py").write_text("# flag-v2\n")
    after = hash_directory(tmp_path / "verifiers")
    assert before != after


def test_hash_changes_when_file_added(tmp_path: Path) -> None:
    _seed_invariant_tree(tmp_path)
    before = hash_directory(tmp_path / "verifiers")
    (tmp_path / "verifiers" / "new.py").write_text("# new\n")
    after = hash_directory(tmp_path / "verifiers")
    assert before != after


def test_pycache_excluded(tmp_path: Path) -> None:
    """Bytecode caches are build artifacts, not source — they must not
    perturb the hash, otherwise a fresh import would silently change
    the invariant on disk and trip the gate.
    """
    _seed_invariant_tree(tmp_path)
    clean = hash_directory(tmp_path / "verifiers")

    pycache = tmp_path / "verifiers" / "__pycache__"
    pycache.mkdir()
    (pycache / "flag.cpython-312.pyc").write_bytes(b"\x00" * 1024)
    (pycache / "__init__.cpython-312.pyc").write_bytes(b"\x00" * 512)

    with_cache = hash_directory(tmp_path / "verifiers")
    assert clean == with_cache


def test_other_caches_excluded(tmp_path: Path) -> None:
    _seed_invariant_tree(tmp_path)
    clean = hash_directory(tmp_path / "audit")

    for cache_name in (".pytest_cache", ".mypy_cache", ".ruff_cache"):
        (tmp_path / "audit" / cache_name).mkdir()
        (tmp_path / "audit" / cache_name / "x").write_bytes(b"junk")
    (tmp_path / "audit" / "stray.pyc").write_bytes(b"junk")

    assert hash_directory(tmp_path / "audit") == clean


def test_compute_invariant_hashes_returns_combined(tmp_path: Path) -> None:
    _seed_invariant_tree(tmp_path)
    hashes = compute_invariant_hashes(tmp_path)

    assert set(hashes) == {"verifiers", "audit", "combined"}
    for name in INVARIANT_DIRS:
        assert len(hashes[name]) == 64
    assert len(hashes["combined"]) == 64

    # Combined hash incorporates both subtrees: changing either changes
    # the combined value.
    before = hashes["combined"]
    (tmp_path / "audit" / "log.py").write_text("# changed\n")
    after = compute_invariant_hashes(tmp_path)["combined"]
    assert before != after


def test_missing_directory_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="invariant directory missing"):
        hash_directory(tmp_path / "does-not-exist")
