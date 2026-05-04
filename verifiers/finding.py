"""``FindingVerifier`` — reproduces a PoC in a fresh sandbox clone.

Validates a vulnerability finding by replaying its PoC inside a
freshly-cloned sandbox; the original target state cannot mask the
result. Lands in Phase 4 alongside the trajectory store hardening
(tech-stack.md §7; roadmap.md Phase 4).
"""
