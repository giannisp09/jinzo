"""``ReconVerifier`` — set comparison; precision/recall/F1.

Compares the agent's emitted recon set (subdomains, ports, services,
endpoints) against a ground-truth set for a known fixture target.
Deterministic; used by M3.2 to score ``recon-broad`` runs
(tech-stack.md §7; roadmap.md Phase 3).
"""
