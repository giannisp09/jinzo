"""Unit tests for ``audit.log`` — hash chain + Ed25519 + JSONL."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

import pytest

from audit.log import GENESIS_PREV_HASH, AuditLog, compute_entry_hash

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def log_dir(tmp_path: Path) -> Path:
    return tmp_path / "audit_chain"


@pytest.fixture
def signing_key():
    return AuditLog.generate_signing_key()


async def test_empty_log_verifies(log_dir: Path, signing_key) -> None:
    log = AuditLog(log_dir, signing_key, signer_id="spiffe://jinzo.test/agent/0")
    ok, errors = log.verify()
    assert ok, errors
    assert log.length == 0
    assert log.head == GENESIS_PREV_HASH


async def test_append_and_verify(log_dir: Path, signing_key) -> None:
    log = AuditLog(log_dir, signing_key, signer_id="spiffe://jinzo.test/agent/0")
    e1 = await log.append("tool.call", {"name": "nmap", "args": ["-sV", "10.0.0.1"]})
    e2 = await log.append("tool.result", {"exit_code": 0, "stdout_ref": "blob://..."})
    e3 = await log.append("model.generate", {"model": "anthropic/claude-sonnet-4-5"})

    assert e1.seq == 0
    assert e2.seq == 1
    assert e3.seq == 2
    assert e1.prev_hash == GENESIS_PREV_HASH
    assert e2.prev_hash == e1.entry_hash
    assert e3.prev_hash == e2.entry_hash
    assert log.length == 3
    assert log.head == e3.entry_hash

    ok, errors = log.verify()
    assert ok, errors


async def test_chain_hash_matches_specification(log_dir: Path, signing_key) -> None:
    """Confirm we implement ``H(0x00 || prev_hash || payload_hash)`` literally."""
    log = AuditLog(log_dir, signing_key, signer_id="spiffe://jinzo.test/agent/0")
    entry = await log.append("test", {"k": "v"})
    expected = compute_entry_hash(GENESIS_PREV_HASH, entry.payload_hash)
    assert entry.entry_hash == expected


async def test_resume_after_reopen(log_dir: Path, signing_key) -> None:
    log_a = AuditLog(log_dir, signing_key, signer_id="spiffe://jinzo.test/agent/0")
    e1 = await log_a.append("a", {"i": 1})
    e2 = await log_a.append("b", {"i": 2})

    log_b = AuditLog(log_dir, signing_key, signer_id="spiffe://jinzo.test/agent/0")
    assert log_b.length == 2
    assert log_b.head == e2.entry_hash

    e3 = await log_b.append("c", {"i": 3})
    assert e3.seq == 2
    assert e3.prev_hash == e2.entry_hash

    ok, errors = log_b.verify()
    assert ok, errors
    # And the chain links e1 → e2 → e3 contiguously.
    assert e2.prev_hash == e1.entry_hash


async def test_tampered_payload_hash_fails_verify(log_dir: Path, signing_key) -> None:
    log = AuditLog(log_dir, signing_key, signer_id="spiffe://jinzo.test/agent/0")
    await log.append("x", {"k": "v"})

    log_path = log_dir / "log.jsonl"
    line = json.loads(log_path.read_text().splitlines()[0])
    # Flip one bit of the recorded payload_hash: chain recomputation now fails.
    line["payload_hash"] = "sha256:" + ("0" * 64)
    log_path.write_text(json.dumps(line) + "\n")

    ok, errors = log.verify()
    assert not ok
    assert any("entry_hash mismatch" in e for e in errors)


async def test_tampered_signature_fails_verify(log_dir: Path, signing_key) -> None:
    log = AuditLog(log_dir, signing_key, signer_id="spiffe://jinzo.test/agent/0")
    await log.append("x", {"k": "v"})

    log_path = log_dir / "log.jsonl"
    line = json.loads(log_path.read_text().splitlines()[0])
    # Replace signature with valid base64 of wrong-length garbage.
    line["signature"] = "AAAA" * 16  # base64-decodes to 48 bytes, not 64
    log_path.write_text(json.dumps(line) + "\n")

    ok, errors = log.verify()
    assert not ok
    assert any("signature" in e.lower() for e in errors)


async def test_signer_key_mismatch_refuses(log_dir: Path) -> None:
    key_a = AuditLog.generate_signing_key()
    key_b = AuditLog.generate_signing_key()
    AuditLog(log_dir, key_a, signer_id="spiffe://jinzo.test/agent/A")
    with pytest.raises(ValueError, match="signer key mismatch"):
        AuditLog(log_dir, key_b, signer_id="spiffe://jinzo.test/agent/B")


async def test_payload_blob_is_content_addressed(log_dir: Path, signing_key) -> None:
    log = AuditLog(log_dir, signing_key, signer_id="spiffe://jinzo.test/agent/0")
    entry = await log.append("x", {"k": "v"})
    blob_path = log_dir / "blobs" / entry.payload_hash.removeprefix("sha256:")
    assert blob_path.exists()
    # Re-deriving the hash from the stored blob reproduces the recorded value.
    assert hashlib.sha256(blob_path.read_bytes()).hexdigest() == (
        entry.payload_hash.removeprefix("sha256:")
    )
