"""Verifier framework — INVARIANT DIRECTORY.

This is one of two directories the meta-agent cannot edit. Three
independent gates protect it (tech-stack.md §10; roadmap.md risk #2):

1. **File-system permission wall** — the meta-agent sandbox mounts
   this tree read-only (``-v ${PWD}/verifiers:/jinzo/verifiers:ro``).
2. **CI guard** — ``tools/check_invariants.py`` computes
   ``git diff --stat verifiers/`` against root after every patch and
   fails the generation on any diff.
3. **Hash pinning** — the SHA-256 of this tree at root is recorded in
   ``archive.jsonl`` and re-checked at every archive update.

Reasoning: verifier code IS the fitness function. If the meta-agent
can edit it, fitness becomes corruptible (verifiers that always return
``passed=True``). HyperAgents gets away with ``tools_available='all'``
because their fitness comes from external benchmark scorers; in Jinzo
the verifiers ARE the scorers and they live in our repo, so leaving
them editable breaks the analogy (tech-stack.md §7, §9).
"""
