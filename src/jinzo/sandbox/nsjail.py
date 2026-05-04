"""nsjail sandbox backend — Layer A opt-in for stateless tools.

Lightweight per-call isolation for one-shot stateless invocations
(single nmap, single ffuf) where we want the lightest possible
isolation overhead per call (tech-stack.md §11 Layer A).
"""
