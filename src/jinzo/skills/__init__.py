"""Skill loader and registry.

Reads Anthropic-format ``SKILL.md`` folders from ``./skills/`` and
``~/.jinzo/skills/`` with three-level progressive disclosure:
frontmatter (always loaded), body (on activation), references and
scripts (on explicit reference). Jinzo extensions live under
``jinzo-`` prefixed frontmatter keys so skills remain spec-compatible
with Claude Code, Codex CLI, etc. (tech-stack.md §4).
"""

from jinzo.skills.loader import (
    JinzoBudget,
    Skill,
    SkillError,
    SkillFormatError,
    SkillFormatWarning,
    SkillFrontmatter,
    SkillNotFoundError,
    SkillSource,
    SkillValidationError,
    default_search_paths,
    discover,
    find_skill,
    load_skill,
)
from jinzo.skills.recon import LiveHost, OpenPort, ReconReport, Subdomain

__all__ = [
    "JinzoBudget",
    "LiveHost",
    "OpenPort",
    "ReconReport",
    "Skill",
    "SkillError",
    "SkillFormatError",
    "SkillFormatWarning",
    "SkillFrontmatter",
    "SkillNotFoundError",
    "SkillSource",
    "SkillValidationError",
    "Subdomain",
    "default_search_paths",
    "discover",
    "find_skill",
    "load_skill",
]
