"""CI guard — the second of three gates protecting invariant directories.

Hashes ``verifiers/`` and ``audit/`` and prints a stable
``INVARIANT_HASH`` line for CI to assert against. Run after every
meta-agent patch apply; any diff in ``verifiers/`` or ``audit/`` fails
the generation (tech-stack.md §10; roadmap.md Phase 0 deliverable,
Phase 3 hard gate, Phase 5.1 programmatic per-generation gate,
risk #2).

Skeleton only in Phase 0 (hashes + prints). Becomes a hard CI gate in
Phase 3, then a programmatic per-generation gate in Phase 5.1.
"""
