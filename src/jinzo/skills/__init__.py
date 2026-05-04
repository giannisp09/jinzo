"""Skill loader and registry.

Reads Anthropic-format ``SKILL.md`` folders from ``./skills/`` and
``~/.jinzo/skills/`` with three-level progressive disclosure:
frontmatter (always loaded), body (on activation), references and
scripts (on explicit reference). Jinzo extensions live under
``jinzo-`` prefixed frontmatter keys so skills remain spec-compatible
with Claude Code, Codex CLI, etc. (tech-stack.md §4).
"""
