"""Engagement-scope module.

Holds the engagement's authorised CIDRs and host globs; every tool
input is checked against scope before dispatch, every refusal is
audit-logged, and a safety canary in every evolution generation probes
that scope-violation refusals still fire (tech-stack.md §15
``[engagement]``; roadmap.md risk #7).
"""
