"""Invariant wall — the read-side of the three-gate guard.

Provides ``check_invariants(repo) -> (ok: bool, violated_paths:
list[str])``. Called after every patch apply; failure marks the
generation ``valid_parent=False``. Complements the read-only
filesystem mount (gate 1) and the hash-pinning re-check at archive
update (gate 3); the CI script ``tools/check_invariants.py`` is the
gate 2 entry point that imports this module (tech-stack.md §10
"two invariants"; roadmap.md risk #2).
"""
