"""Unit tests for :mod:`jinzo.skills.loader` (M1.6).

The loader is the surface every later phase touches: agent loop reads
frontmatter to decide whether to activate a skill (level 1), reads
the body when it does (level 2), and pulls resources/scripts on
demand (level 3). Tests cover:

* Frontmatter parsing — happy path, missing required fields, bad
  YAML, unknown keys (warning, not failure), Jinzo extensions.
* Skill folder shape — missing SKILL.md, mismatched folder/name.
* Discovery + precedence — project skills shadow user skills.
* Progressive disclosure — body / resource lookups, traversal refusal.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from jinzo.skills.loader import (
    MAX_FRONTMATTER_BYTES,
    JinzoBudget,
    Skill,
    SkillFormatError,
    SkillFormatWarning,
    SkillFrontmatter,
    SkillNotFoundError,
    SkillValidationError,
    discover,
    find_skill,
    load_skill,
)
from jinzo.tools.base import SandboxProfile

if TYPE_CHECKING:
    from pathlib import Path


# ─── Fixture helpers ────────────────────────────────────────────


def _write_skill(
    root: Path,
    name: str,
    *,
    frontmatter: str,
    body: str = "# body\n",
) -> Path:
    """Create ``<root>/<name>/SKILL.md`` with the given frontmatter."""
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    text = f"---\n{frontmatter}---\n{body}"
    (skill_dir / "SKILL.md").write_text(text, encoding="utf-8")
    return skill_dir


_VALID_FRONTMATTER = """\
name: recon-broad
description: |
  Wide bug-bounty recon — subdomain enumeration, HTTP fingerprinting,
  template scans.
license: MIT
allowed-tools: ["bash"]
sandbox-profile: network-via-proxy
jinzo-version: "1"
jinzo-required-scope: ["web"]
jinzo-default-budget:
  max_steps: 25
  max_cost_usd: 1.0
jinzo-verifiers: ["verifiers.recon.ReconVerifier"]
jinzo-stages: ["recon"]
"""


# ─── Frontmatter — happy path ───────────────────────────────────


def test_load_skill_happy_path(tmp_path: Path) -> None:
    skill_dir = _write_skill(tmp_path, "recon-broad", frontmatter=_VALID_FRONTMATTER)
    skill = load_skill(skill_dir)

    fm = skill.frontmatter
    assert fm.name == "recon-broad"
    assert "Wide bug-bounty recon" in fm.description
    assert fm.license == "MIT"
    assert fm.allowed_tools == ("bash",)
    assert fm.sandbox_profile is SandboxProfile.NETWORK_VIA_PROXY
    assert fm.jinzo_version == "1"
    assert fm.jinzo_required_scope == ("web",)
    assert fm.jinzo_default_budget == JinzoBudget(max_steps=25, max_cost_usd=1.0)
    assert fm.jinzo_verifiers == ("verifiers.recon.ReconVerifier",)
    assert fm.jinzo_stages == ("recon",)
    assert skill.path == skill_dir.resolve()
    assert skill.has_resources is False
    assert skill.has_scripts is False


def test_load_skill_minimal_frontmatter(tmp_path: Path) -> None:
    """Only ``name`` + ``description`` are required."""
    skill_dir = _write_skill(
        tmp_path,
        "tiny",
        frontmatter="name: tiny\ndescription: A minimal skill.\n",
    )
    skill = load_skill(skill_dir)
    assert skill.frontmatter.name == "tiny"
    assert skill.frontmatter.description == "A minimal skill."
    assert skill.frontmatter.allowed_tools == ()
    assert skill.frontmatter.sandbox_profile is None


def test_load_skill_body_is_lazy_and_decodes(tmp_path: Path) -> None:
    body = "# Recon\n\nUse subfinder, httpx, nuclei in that order.\n"
    skill_dir = _write_skill(
        tmp_path,
        "recon-broad",
        frontmatter=_VALID_FRONTMATTER,
        body=body,
    )
    skill = load_skill(skill_dir)
    assert skill.load_body() == body


def test_load_skill_resources_and_scripts(tmp_path: Path) -> None:
    skill_dir = _write_skill(
        tmp_path,
        "recon-broad",
        frontmatter=_VALID_FRONTMATTER,
    )
    (skill_dir / "resources").mkdir()
    (skill_dir / "resources" / "wordlist.txt").write_bytes(b"admin\nlogin\n")
    (skill_dir / "scripts").mkdir()
    (skill_dir / "scripts" / "run.sh").write_text("#!/bin/sh\necho ok\n")

    skill = load_skill(skill_dir)
    assert skill.has_resources is True
    assert skill.has_scripts is True
    assert skill.resources_dir == (skill_dir / "resources").resolve()
    assert skill.scripts_dir == (skill_dir / "scripts").resolve()
    assert skill.load_resource("wordlist.txt") == b"admin\nlogin\n"


# ─── Frontmatter — failures ─────────────────────────────────────


def test_missing_skill_md_raises_format(tmp_path: Path) -> None:
    skill_dir = tmp_path / "empty-skill"
    skill_dir.mkdir()
    with pytest.raises(SkillFormatError, match="not a skill folder"):
        load_skill(skill_dir)


def test_missing_opening_delimiter(tmp_path: Path) -> None:
    skill_dir = tmp_path / "bad"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("name: bad\ndescription: x\n")
    with pytest.raises(SkillFormatError, match="frontmatter delimiter"):
        load_skill(skill_dir)


def test_unterminated_frontmatter(tmp_path: Path) -> None:
    skill_dir = tmp_path / "bad"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("---\nname: bad\ndescription: x\n")
    with pytest.raises(SkillFormatError, match="unterminated"):
        load_skill(skill_dir)


def test_yaml_parse_error(tmp_path: Path) -> None:
    skill_dir = tmp_path / "bad"
    skill_dir.mkdir()
    # Invalid YAML — mapping with a stray indent that breaks the parser.
    (skill_dir / "SKILL.md").write_text("---\nname: bad\n  : missing\n---\nbody\n")
    with pytest.raises(SkillFormatError, match="YAML parse error"):
        load_skill(skill_dir)


def test_yaml_must_be_mapping(tmp_path: Path) -> None:
    skill_dir = tmp_path / "bad"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("---\n- one\n- two\n---\nbody\n")
    with pytest.raises(SkillFormatError, match="must be a mapping"):
        load_skill(skill_dir)


def test_empty_frontmatter(tmp_path: Path) -> None:
    skill_dir = tmp_path / "bad"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("---\n---\nbody\n")
    with pytest.raises(SkillFormatError, match="frontmatter is empty"):
        load_skill(skill_dir)


def test_missing_required_name(tmp_path: Path) -> None:
    skill_dir = _write_skill(
        tmp_path, "no-name", frontmatter="description: missing name field\n"
    )
    with pytest.raises(SkillValidationError) as exc_info:
        load_skill(skill_dir)
    errs = exc_info.value.cause.errors()
    assert any(err["loc"] == ("name",) for err in errs)


def test_missing_required_description(tmp_path: Path) -> None:
    skill_dir = _write_skill(tmp_path, "no-desc", frontmatter="name: no-desc\n")
    with pytest.raises(SkillValidationError) as exc_info:
        load_skill(skill_dir)
    errs = exc_info.value.cause.errors()
    assert any(err["loc"] == ("description",) for err in errs)


def test_invalid_name_pattern(tmp_path: Path) -> None:
    # Underscores aren't allowed; uppercase isn't allowed.
    skill_dir = _write_skill(
        tmp_path, "Bad_Name", frontmatter="name: Bad_Name\ndescription: x\n"
    )
    with pytest.raises(SkillValidationError):
        load_skill(skill_dir)


def test_folder_name_must_match_frontmatter_name(tmp_path: Path) -> None:
    skill_dir = _write_skill(
        tmp_path, "actual-folder", frontmatter="name: declared-name\ndescription: x\n"
    )
    with pytest.raises(SkillFormatError, match="does not match frontmatter name"):
        load_skill(skill_dir)


def test_invalid_sandbox_profile(tmp_path: Path) -> None:
    skill_dir = _write_skill(
        tmp_path,
        "x",
        frontmatter="name: x\ndescription: x\nsandbox-profile: not-a-profile\n",
    )
    with pytest.raises(SkillValidationError):
        load_skill(skill_dir)


def test_blank_allowed_tool_rejected(tmp_path: Path) -> None:
    skill_dir = _write_skill(
        tmp_path,
        "x",
        frontmatter='name: x\ndescription: x\nallowed-tools: ["bash", ""]\n',
    )
    with pytest.raises(SkillValidationError):
        load_skill(skill_dir)


def test_oversized_frontmatter(tmp_path: Path) -> None:
    skill_dir = tmp_path / "huge"
    skill_dir.mkdir()
    big = "x" * (MAX_FRONTMATTER_BYTES + 100)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: huge\ndescription: x\nlicense: |\n  {big}\n---\nbody\n"
    )
    with pytest.raises(SkillFormatError, match="exceeds"):
        load_skill(skill_dir)


# ─── Unknown-key warnings (R-1.D) ───────────────────────────────


def test_unknown_top_level_key_warns_but_loads(tmp_path: Path) -> None:
    skill_dir = _write_skill(
        tmp_path,
        "tiny",
        frontmatter=(
            "name: tiny\n"
            "description: x\n"
            # Anthropic might add this in a future release.
            "model: claude-sonnet-4-7\n"
        ),
    )
    with pytest.warns(SkillFormatWarning, match="unknown frontmatter key 'model'"):
        skill = load_skill(skill_dir)
    assert skill.frontmatter.name == "tiny"


def test_unknown_jinzo_extension_warns(tmp_path: Path) -> None:
    skill_dir = _write_skill(
        tmp_path,
        "tiny",
        frontmatter=(
            "name: tiny\n"
            "description: x\n"
            "jinzo-future-feature: yes\n"
        ),
    )
    with pytest.warns(SkillFormatWarning, match="unknown jinzo-extension key"):
        load_skill(skill_dir)


# ─── Discovery + precedence ─────────────────────────────────────


def test_discover_lists_skills_in_sorted_order(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "c-skill", frontmatter="name: c-skill\ndescription: x\n")
    _write_skill(root, "a-skill", frontmatter="name: a-skill\ndescription: x\n")
    _write_skill(root, "b-skill", frontmatter="name: b-skill\ndescription: x\n")

    sources = list(discover([root]))
    assert [s.name for s in sources] == ["a-skill", "b-skill", "c-skill"]


def test_discover_skips_folders_without_skill_md(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    (root / "not-a-skill").mkdir()
    _write_skill(root, "real", frontmatter="name: real\ndescription: x\n")

    sources = list(discover([root]))
    assert [s.name for s in sources] == ["real"]


def test_project_shadows_user(tmp_path: Path) -> None:
    project = tmp_path / "project" / "skills"
    user = tmp_path / "home" / ".jinzo" / "skills"
    _write_skill(
        project,
        "recon-broad",
        frontmatter="name: recon-broad\ndescription: project version\n",
    )
    _write_skill(
        user,
        "recon-broad",
        frontmatter="name: recon-broad\ndescription: user version\n",
    )
    _write_skill(
        user, "user-only", frontmatter="name: user-only\ndescription: user version\n"
    )

    sources = list(discover([project, user]))
    by_name = {s.name: s for s in sources}
    assert by_name["recon-broad"].root == project
    assert by_name["user-only"].root == user


def test_find_skill_returns_first_match(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "x", frontmatter="name: x\ndescription: x\n")
    skill = find_skill("x", [root])
    assert skill.frontmatter.name == "x"


def test_find_skill_missing_raises(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    with pytest.raises(SkillNotFoundError):
        find_skill("does-not-exist", [root])


# ─── Progressive disclosure — level 3 traversal refusal ────────


def test_load_resource_rejects_absolute_path(tmp_path: Path) -> None:
    skill_dir = _write_skill(tmp_path, "x", frontmatter="name: x\ndescription: x\n")
    (skill_dir / "resources").mkdir()
    skill = load_skill(skill_dir)
    with pytest.raises(SkillFormatError, match="must be relative"):
        skill.load_resource("/etc/passwd")


def test_load_resource_rejects_dotdot(tmp_path: Path) -> None:
    skill_dir = _write_skill(tmp_path, "x", frontmatter="name: x\ndescription: x\n")
    (skill_dir / "resources").mkdir()
    (tmp_path / "outside.txt").write_text("hi")
    skill = load_skill(skill_dir)
    with pytest.raises(SkillFormatError, match=r"contains '\.\.' segment"):
        skill.load_resource("../outside.txt")


def test_load_resource_rejects_when_no_resources_dir(tmp_path: Path) -> None:
    skill_dir = _write_skill(tmp_path, "x", frontmatter="name: x\ndescription: x\n")
    skill = load_skill(skill_dir)
    with pytest.raises(SkillFormatError, match="no resources/ directory"):
        skill.load_resource("anything")


def test_load_resource_rejects_symlink_escape(tmp_path: Path) -> None:
    skill_dir = _write_skill(tmp_path, "x", frontmatter="name: x\ndescription: x\n")
    (skill_dir / "resources").mkdir()
    target = tmp_path / "outside.txt"
    target.write_text("secret")
    (skill_dir / "resources" / "escape.txt").symlink_to(target)
    skill = load_skill(skill_dir)
    with pytest.raises(SkillFormatError, match="escapes the skill"):
        skill.load_resource("escape.txt")


# ─── Pydantic frontmatter (direct) ──────────────────────────────


def test_frontmatter_alias_round_trip() -> None:
    """Hyphenated on-disk keys land on snake_case attrs and vice
    versa, with ``populate_by_name`` letting tests use either."""
    by_alias = SkillFrontmatter.model_validate(
        {
            "name": "x",
            "description": "x",
            "allowed-tools": ["bash"],
            "sandbox-profile": "default",
            "jinzo-version": "1",
        }
    )
    by_attr = SkillFrontmatter(
        name="x",
        description="x",
        allowed_tools=("bash",),
        sandbox_profile=SandboxProfile.DEFAULT,
        jinzo_version="1",
    )
    assert by_alias == by_attr


def test_frontmatter_is_frozen() -> None:
    fm = SkillFrontmatter(name="x", description="x")
    with pytest.raises(Exception):  # noqa: B017 — pydantic raises ValidationError
        fm.name = "y"  # type: ignore[misc]


def test_skill_dataclass_frozen(tmp_path: Path) -> None:
    skill_dir = _write_skill(tmp_path, "x", frontmatter="name: x\ndescription: x\n")
    skill = load_skill(skill_dir)
    with pytest.raises(Exception):  # noqa: B017 — dataclasses raises FrozenInstanceError
        skill.body_offset = 0  # type: ignore[misc]


def test_skill_dataclass_attrs(tmp_path: Path) -> None:
    """Attribute exposure for callers that don't load the body."""
    skill_dir = _write_skill(tmp_path, "x", frontmatter="name: x\ndescription: x\n")
    skill = load_skill(skill_dir)
    assert isinstance(skill, Skill)
    assert skill.skill_md == (skill_dir.resolve() / "SKILL.md")
    assert skill.resources_dir is None
    assert skill.scripts_dir is None
