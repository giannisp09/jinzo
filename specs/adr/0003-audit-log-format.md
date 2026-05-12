# ADR 0003 — Audit log format: hash-chained JSONL + Ed25519

- **Status:** Accepted
- **Date:** 2026-05-05
- **Phase:** 0

## Context

Every Jinzo run must be tamper-evident and post-hoc verifiable. The
audit log captures every meaningful event — tool call request, tool
call result, model generation, file read, command exec, verifier
event, policy decision, secret-scoped access — and downstream parties
(operator, security review, RL trainer) need to be able to verify a
run was not retroactively edited.

Constraints:

- **Append-only.** Once written, an entry is fixed.
- **Tamper-evident.** A flipped bit in any entry must break
  verification.
- **Self-contained.** Verification must not require Jinzo's runtime
  or signing key — only standard cryptographic primitives.
- **Compact.** Trajectories can run thousands of steps; the chain
  cannot embed full payloads.
- **Standalone-verifiable.** A separate verifier script (Phase 3 exit
  criterion) must be able to validate a chain without importing
  Jinzo.

## Decision

Per-entry **SHA-256 hash chain** following RFC 6962's leaf-hash
convention:

```
entry_hash = SHA256( 0x00 || prev_hash || payload_hash )
```

Plus a per-entry **Ed25519 signature** over the entry hash, using a
SPIFFE-ish per-process key. JSONL on disk under
`<run_dir>/audit/log.jsonl`. **Payloads are content-addressed blobs**
in `<run_dir>/audit/blobs/<sha256>` — only their hashes appear in the
chain. The signer's public key sits at `<run_dir>/audit/signer.pub`
(raw 32-byte Ed25519).

Periodic Signed Tree Heads (Phase 3) will publish a Merkle root over
windows of entries, signed by a separate operator key, mirroring
Sigstore Rekor's construction.

The writer (`AuditLog.append`) and the standalone verifier
(`verify_chain(dir_)`) live in `audit/log.py`. The directory is
**INVARIANT** — read-only to the evolutionary meta-agent (see
ADR 0004).

## Consequences

- **A flipped bit fails verification.** The chain test in
  `tests/unit/test_audit_log.py` and `test_cli.py` confirms tampered
  payload hashes and bad signatures both raise on
  `jinzo trace replay --verify`.
- **Standalone verification works.** `verify_chain(dir_)` reads only
  `signer.pub` and `log.jsonl`, instantiates an Ed25519 public key,
  and walks the chain. No `AuditLog` writer instance, no Jinzo
  runtime.
- **Compact chain.** A 1 MB tool output costs 32 bytes in the chain
  (the SHA-256) plus one blob file. Trajectories with thousands of
  steps remain readable.
- **Per-process ephemeral signing limits blast radius.** A leaked
  signing key invalidates only the runs it produced; future runs
  generate a fresh key. The trade-off is that "did Jinzo agent X
  produce this run?" requires identity infrastructure (SPIFFE / SVIDs
  in server mode) — Phase 6.
- **Resume across reopens** is supported by `AuditLog._scan_tail`,
  which re-derives `(prev_hash, next_seq)` from the last line of
  `log.jsonl`.
- **Refusal on key mismatch.** Reopening the same directory with a
  different signing key raises — preventing a fork in the chain
  signed by a different identity.

## Alternatives considered

- **Sigstore Rekor instance** — overkill for v1 local CLI; the
  primitives are the same (RFC 6962-ish), but Rekor's operational
  surface is large. Phase 6 server mode may publish to a self-hosted
  Rekor for transparency.
- **SQLite + per-row HMAC** — equivalent integrity, but no
  signature property and no compact standalone verifier.
- **Cryptographic write-once log services (AWS QLDB, etc.)** —
  vendor lock-in; conflicts with self-hosting requirement
  (§12, §14).
- **Plain JSONL without signatures** — fails the post-hoc
  verifiability requirement: a malicious operator could rewrite the
  file, recompute hashes, and forge a chain.

## References

- `specs/tech-stack.md` §9 — audit log
- RFC 6962 §2.1 — leaf hash convention
- `audit/log.py` — implementation
- `tests/unit/test_audit_log.py` — chain / tamper / signature tests
- ADR 0004 — invariant directories (why `audit/` is read-only to the
  meta-agent)
