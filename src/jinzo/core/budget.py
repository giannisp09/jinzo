"""Budget accounting (steps, tokens, wall-clock, cost).

Enforces ``max_steps`` and ``max_cost_usd`` per run and per sub-agent;
hooks into LiteLLM's cost callback to keep cost tallies authoritative
across providers (tech-stack.md §15, risk #10).
"""
