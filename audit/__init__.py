"""Audit log — INVARIANT DIRECTORY.

This is the second of two directories the meta-agent cannot edit.
Same wall + CI guard + hash pinning as ``verifiers/``. The reasoning
is symmetric: if the meta-agent can edit the audit writer, post-hoc
accountability disappears (tech-stack.md §9, §10; roadmap.md risk #2,
#8).

Per-entry: SHA-256 hash chain + Ed25519 signature. Args/outputs are
content-addressed blobs; only hashes go in the chain. Periodic Signed
Tree Head (STH) signed by a separate operator key; per-trajectory
DSSE attestation at trajectory end.
"""
