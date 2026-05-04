"""Append-only hash-chained audit log writer.

Per-entry SHA-256 chain (RFC 6962 leaf-hash convention)::

    entry_hash = SHA256( 0x00 || prev_hash || payload_hash )

Plus Ed25519 signature via a SPIFFE-ish per-process key. Every
meaningful event becomes one entry: tool call request, tool call
result, model generation, file read, command exec, verifier event,
policy decision, secret-scoped access. JSONL on disk; index in SQLite
(tech-stack.md §9, §14).
"""
