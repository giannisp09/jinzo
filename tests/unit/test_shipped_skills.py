"""Regression tests for the project-shipped skills under ``./skills/``.

The loader's M1.6 contract is *strict parser, no special cases*. M1.8
adds a second skill (``recon-narrow``) precisely so we can check the
done-when from ``specs/roadmap.md`` §M1.8: "the skill loader accepts
both shapes (scope-broad and single-target) without special-casing in
``loader.py``." The two skills below exercise different shapes:

* ``recon-broad`` — wide enumeration, ``jinzo-required-scope: ["web"]``,
  ``allowed-tools: [subfinder, httpx, nmap, sh, cat]``, larger budget.
* ``recon-narrow`` — single-target deep enum,
  ``jinzo-required-scope: ["host"]``,
  ``allowed-tools: [nmap, ncat, sh, cat]``, smaller budget.

Both must round-trip through the *same* :func:`find_skill` and
:func:`discover` call sites with no warnings, and both bodies must
reference ``submit_report`` (the shared run-terminating contract from
ADR 0009).
"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

from jinzo.skills.loader import (
    SkillFormatWarning,
    SkillFrontmatter,
    discover,
    find_skill,
)
from jinzo.tools.base import SandboxProfile

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS_ROOT = REPO_ROOT / "skills"


# ─── Per-skill regression checks ────────────────────────────────


@pytest.mark.parametrize(
    ("name", "expected_scope", "expected_binaries"),
    [
        (
            "recon-broad",
            ("web",),
            {"subfinder", "httpx", "nmap", "sh", "cat"},
        ),
        (
            "recon-narrow",
            ("host",),
            {"nmap", "ncat", "sh", "cat"},
        ),
    ],
)
def test_shipped_skill_loads_cleanly(
    name: str,
    expected_scope: tuple[str, ...],
    expected_binaries: set[str],
) -> None:
    """Both shipped skills load via the same ``find_skill`` entry
    point, parse to a typed :class:`SkillFrontmatter`, and emit zero
    :class:`SkillFormatWarning`\\ s — proving the loader has no
    skill-name-specific branching."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", SkillFormatWarning)
        skill = find_skill(name, search_paths=(SKILLS_ROOT,))

    assert isinstance(skill.frontmatter, SkillFrontmatter)
    assert skill.frontmatter.name == name
    assert skill.frontmatter.jinzo_required_scope == expected_scope
    assert set(skill.frontmatter.allowed_tools) == expected_binaries
    # Both ship a profile that routes through the project's egress proxy.
    assert skill.frontmatter.sandbox_profile is SandboxProfile.NETWORK_VIA_PROXY
    # Default budget is a hint; both skills must declare one so the
    # operator's "what does this cost" question has an in-band answer.
    assert skill.frontmatter.jinzo_default_budget is not None
    assert skill.frontmatter.jinzo_stages == ("recon",)


@pytest.mark.parametrize("name", ["recon-broad", "recon-narrow"])
def test_shipped_skill_body_references_submit_report(name: str) -> None:
    """The body must document the run-terminating contract. Without
    a mention of ``submit_report`` the skill cannot drive the
    multi-turn loop to a typed outcome (ADR 0009)."""
    skill = find_skill(name, search_paths=(SKILLS_ROOT,))
    body = skill.load_body()
    assert "submit_report" in body, (
        f"skill {name!r} body must reference submit_report — "
        f"the run-terminating contract from ADR 0009"
    )
    # Both skills end with a ReconReport — the type is the shared
    # surface that lets one ``submit_report`` tool serve both shapes.
    assert "ReconReport" in body


# ─── Cross-skill discovery ──────────────────────────────────────


def test_discover_returns_both_shipped_skills() -> None:
    """Discovery is name-sorted and uniform — no skill is hidden, no
    skill is double-counted, both come back from one ``discover``
    iteration."""
    sources = list(discover([SKILLS_ROOT]))
    names = [s.name for s in sources]
    assert "recon-broad" in names
    assert "recon-narrow" in names
    # Sorted (recon-broad < recon-narrow alphabetically) — confirms
    # the loader's deterministic enumeration order.
    assert names.index("recon-broad") < names.index("recon-narrow")


def test_shipped_skills_have_distinct_descriptions() -> None:
    """Routing-copy contract: the LLM picks a skill on description
    alone (level-1 disclosure). Two skills with identical
    descriptions would make the routing decision ambiguous, so this
    is a soft guard against accidental copy-paste."""
    broad = find_skill("recon-broad", search_paths=(SKILLS_ROOT,))
    narrow = find_skill("recon-narrow", search_paths=(SKILLS_ROOT,))
    assert broad.frontmatter.description != narrow.frontmatter.description
    # Each description should self-identify its shape so a model
    # routing on description alone cannot conflate them.
    assert "broad" in broad.frontmatter.description.lower() or "wide" in (
        broad.frontmatter.description.lower()
    )
    assert "single" in narrow.frontmatter.description.lower() or "narrow" in (
        narrow.frontmatter.description.lower()
    )
