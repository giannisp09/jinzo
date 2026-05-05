"""HyperAgents-style evolutionary self-improvement.

A single evolutionary harness modeled on
``facebookresearch/HyperAgents`` with one architectural addition: the
two invariant directories (``verifiers/`` and ``audit/`` at the repo
root) that the meta-agent cannot edit. Everything else — task agent,
sub-agents, parent selection, prompts, tools, skills, harness
orchestration logic, and the meta-agent's own code — is fair game
(tech-stack.md §10).

We DO NOT vendor HyperAgents code (CC-BY-NC-SA-4.0). This package is a
clean reimplementation under our chosen license; HyperAgents is cited
as reference architecture in ``specs/adr/0005-evolution-loop.md``.
"""
