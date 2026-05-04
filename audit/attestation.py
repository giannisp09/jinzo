"""Per-trajectory DSSE attestation.

At trajectory end, emit one DSSE envelope
(``https://in-toto.io/Statement/v1``) binding the trajectory to the
audit window and the pinned environment digests. Optional Sigstore /
Rekor publication is configured at the operator level (tech-stack.md
§9; risk #8).
"""
