"""Append-only hash-chained audit log writer.

Per-entry SHA-256 chain (RFC 6962 leaf-hash convention)::

    entry_hash = SHA256( 0x00 || prev_hash || payload_hash )

Plus Ed25519 signature via a SPIFFE-ish per-process key. Every
meaningful event becomes one entry: tool call request, tool call
result, model generation, file read, command exec, verifier event,
policy decision, secret-scoped access. JSONL on disk; payloads are
content-addressed blobs in a sibling ``blobs/`` directory and only
their hashes go in the chain (tech-stack.md §9, §14).

This file is part of the ``audit/`` invariant directory and is
read-only to the evolutionary meta-agent. Any change here requires the
``invariant-change`` PR label and the dedicated review checklist
(roadmap.md Phase 3 deliverables; risk #2, #8).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

GENESIS_PREV_HASH = "sha256:" + "0" * 64
"""Stand-in ``prev_hash`` for the first chain entry (RFC 6962-ish convention)."""


def _canonical_json(payload: Mapping[str, Any]) -> bytes:
    """Deterministic JSON encoding for hashing.

    Sorted keys, no whitespace, ``str`` fallback for non-JSON-native
    values (datetimes, paths). Two payloads that hash equal must
    serialize to the same bytes.
    """
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False
    ).encode("utf-8")


def _sha256_hex(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _strip_prefix(h: str) -> bytes:
    if not h.startswith("sha256:"):
        raise ValueError(f"expected sha256:<hex>, got {h!r}")
    return bytes.fromhex(h.removeprefix("sha256:"))


def compute_entry_hash(prev_hash: str, payload_hash: str) -> str:
    """``SHA256( 0x00 || prev_hash || payload_hash )`` — RFC 6962 leaf hash."""
    return _sha256_hex(b"\x00" + _strip_prefix(prev_hash) + _strip_prefix(payload_hash))


@dataclass(frozen=True)
class AuditEntry:
    """A single hash-chained, signed audit record.

    Serialised one-per-line into ``log.jsonl``. The full payload lives
    in ``blobs/<payload_hash_hex>``; only the hash is in the chain.
    """

    seq: int
    ts: str  # ISO-8601 UTC
    event_type: str
    payload_hash: str
    prev_hash: str
    entry_hash: str
    signature: str  # base64(ed25519 signature over entry_hash bytes)
    signer_id: str  # e.g. "spiffe://jinzo.local/agent/<uuid>"


class AuditLog:
    """Append-only, hash-chained, Ed25519-signed audit log.

    Layout under ``dir_``::

        log.jsonl       chain entries, one JSON object per line
        blobs/<hex>     content-addressed payload bytes
        signer.pub      raw Ed25519 public key (32 bytes)

    The class is async-friendly: :meth:`append` serialises concurrent
    callers via an :class:`asyncio.Lock`. Disk I/O is synchronous
    inside the lock — audit writes are short, durability matters more
    than throughput, and ``fsync`` semantics are clearer in sync land.
    """

    def __init__(
        self,
        dir_: Path,
        signing_key: Ed25519PrivateKey,
        signer_id: str,
    ) -> None:
        self._dir = Path(dir_)
        self._key = signing_key
        self._signer_id = signer_id
        self._lock = asyncio.Lock()

        self._dir.mkdir(parents=True, exist_ok=True)
        (self._dir / "blobs").mkdir(exist_ok=True)
        self._log_path = self._dir / "log.jsonl"
        self._pub_path = self._dir / "signer.pub"

        public_bytes = signing_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        if self._pub_path.exists():
            existing = self._pub_path.read_bytes()
            if existing != public_bytes:
                raise ValueError(
                    f"signer key mismatch: {self._pub_path} already exists with a "
                    "different public key. Refusing to write a chain under a new key."
                )
        else:
            self._pub_path.write_bytes(public_bytes)

        self._prev_hash, self._next_seq = self._scan_tail()

    @property
    def signer_id(self) -> str:
        return self._signer_id

    @property
    def head(self) -> str:
        """Current chain head — the ``entry_hash`` of the last entry."""
        return self._prev_hash

    @property
    def length(self) -> int:
        return self._next_seq

    def _scan_tail(self) -> tuple[str, int]:
        """Resume state from existing log; returns ``(prev_hash, next_seq)``."""
        if not self._log_path.exists():
            return GENESIS_PREV_HASH, 0
        last: dict[str, Any] | None = None
        with self._log_path.open("r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                last = json.loads(line)
        if last is None:
            return GENESIS_PREV_HASH, 0
        return last["entry_hash"], last["seq"] + 1

    async def append(
        self,
        event_type: str,
        payload: Mapping[str, Any] | bytes,
    ) -> AuditEntry:
        """Append one entry; returns the persisted record."""
        async with self._lock:
            return await asyncio.to_thread(self._append_sync, event_type, payload)

    def _append_sync(
        self,
        event_type: str,
        payload: Mapping[str, Any] | bytes,
    ) -> AuditEntry:
        payload_bytes = (
            _canonical_json(payload) if isinstance(payload, Mapping) else bytes(payload)
        )

        payload_hash = _sha256_hex(payload_bytes)
        blob_path = self._dir / "blobs" / payload_hash.removeprefix("sha256:")
        if not blob_path.exists():
            blob_path.write_bytes(payload_bytes)

        e_hash = compute_entry_hash(self._prev_hash, payload_hash)
        sig = self._key.sign(_strip_prefix(e_hash))

        entry = AuditEntry(
            seq=self._next_seq,
            ts=datetime.now(UTC).isoformat(),
            event_type=event_type,
            payload_hash=payload_hash,
            prev_hash=self._prev_hash,
            entry_hash=e_hash,
            signature=base64.b64encode(sig).decode("ascii"),
            signer_id=self._signer_id,
        )

        with self._log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(asdict(entry), ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())

        self._prev_hash = e_hash
        self._next_seq += 1
        return entry

    def verify(
        self,
        public_key: Ed25519PublicKey | None = None,
    ) -> tuple[bool, list[str]]:
        """Re-walk the chain end-to-end.

        Checks: monotonic ``seq``; ``prev_hash`` linkage; recomputed
        ``entry_hash`` matches the recorded one; Ed25519 signature
        verifies against ``public_key`` (defaulting to ``signer.pub``).

        Returns ``(ok, errors)``. ``ok`` is true iff ``errors`` is
        empty.
        """
        if public_key is None:
            public_key = Ed25519PublicKey.from_public_bytes(self._pub_path.read_bytes())
        return _verify_chain_at(self._log_path, public_key)

    @staticmethod
    def generate_signing_key() -> Ed25519PrivateKey:
        """Convenience: fresh ephemeral key for a process."""
        return Ed25519PrivateKey.generate()


def _verify_chain_at(
    log_path: Path, public_key: Ed25519PublicKey
) -> tuple[bool, list[str]]:
    """Internal — walk a chain on disk and check linkage + signatures."""
    errors: list[str] = []
    prev = GENESIS_PREV_HASH
    expected_seq = 0

    if not log_path.exists():
        return True, []

    with log_path.open("r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, start=1):
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError as e:
                errors.append(f"line {line_no}: invalid JSON: {e}")
                continue

            if d["seq"] != expected_seq:
                errors.append(
                    f"line {line_no}: seq {d['seq']} != expected {expected_seq}"
                )
            if d["prev_hash"] != prev:
                errors.append(
                    f"line {line_no}: prev_hash {d['prev_hash']} does not link "
                    f"to previous entry_hash {prev}"
                )

            recomputed = compute_entry_hash(d["prev_hash"], d["payload_hash"])
            if recomputed != d["entry_hash"]:
                errors.append(
                    f"line {line_no}: entry_hash mismatch "
                    f"(recomputed {recomputed} vs recorded {d['entry_hash']})"
                )

            try:
                public_key.verify(
                    base64.b64decode(d["signature"]),
                    _strip_prefix(d["entry_hash"]),
                )
            except InvalidSignature:
                errors.append(f"line {line_no}: invalid Ed25519 signature")
            except (binascii.Error, ValueError) as e:
                errors.append(f"line {line_no}: malformed signature field: {e}")

            prev = d["entry_hash"]
            expected_seq += 1

    return not errors, errors


def verify_chain(dir_: Path) -> tuple[bool, list[str]]:
    """Standalone chain verification — no :class:`AuditLog` instance.

    Reads ``signer.pub`` and ``log.jsonl`` from ``dir_``, walks the
    chain, and returns ``(ok, errors)``. Used by trace-replay CLI and
    by external verifier scripts that don't want to instantiate the
    writer.
    """
    base = Path(dir_)
    pub_path = base / "signer.pub"
    log_path = base / "log.jsonl"
    if not pub_path.is_file():
        return False, [f"signer.pub missing under {base}"]
    public_key = Ed25519PublicKey.from_public_bytes(pub_path.read_bytes())
    return _verify_chain_at(log_path, public_key)


def read_entries(dir_: Path) -> list[AuditEntry]:
    """Load all chain entries from an audit directory.

    Used by trace-replay and external verifier scripts. Does **not**
    verify hashes or signatures — call :meth:`AuditLog.verify` for
    that.
    """
    log_path = Path(dir_) / "log.jsonl"
    if not log_path.is_file():
        return []
    out: list[AuditEntry] = []
    with log_path.open("r", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            data = json.loads(line)
            out.append(AuditEntry(**data))
    return out


def read_blob(dir_: Path, payload_hash: str) -> bytes:
    """Fetch a content-addressed payload by ``sha256:<hex>``."""
    return (Path(dir_) / "blobs" / payload_hash.removeprefix("sha256:")).read_bytes()
