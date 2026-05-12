"""SKILL.md loader — Anthropic Agent Skills format with Jinzo extensions.

Implements M1.6: parse YAML frontmatter, validate it as a strict
Pydantic model, and expose three-level progressive disclosure
(``tech-stack.md`` §4).

* **Level 1 — Frontmatter.** Always loaded into context. The
  ``description`` is the routing decision; the LLM picks a skill on
  the basis of name + description alone, without seeing the body.
* **Level 2 — Body.** Loaded only when a skill is activated. Read
  on demand via :meth:`Skill.load_body`.
* **Level 3 — ``resources/`` + ``scripts/``.** Loaded only when the
  skill body explicitly references a path; read on demand via
  :meth:`Skill.load_resource`. Scripts can be executed by the agent
  inside the sandbox without their source ever entering the model
  context.

Skill discovery follows the layout in ``specs/tech-stack.md`` §17:

* ``./skills/<name>/SKILL.md`` — project-shipped skills.
* ``~/.jinzo/skills/<name>/SKILL.md`` — operator-installed skills.

Project skills shadow user skills when names collide.

The loader is a **strict parser with explicit unknown-key handling**
(roadmap risk R-1.D). Unknown frontmatter keys emit a structured
:class:`SkillFormatWarning` rather than being silently dropped — the
operator finds out a key was misspelled instead of silently losing
configuration. Hard validation failures (missing required field,
malformed YAML, bad type) raise :class:`SkillValidationError` with
the offending file path attached.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from jinzo.tools.base import SandboxProfile  # noqa: TC001 - Pydantic needs this at runtime

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

# ─── Constants ──────────────────────────────────────────────────────


SKILL_FILENAME = "SKILL.md"
"""Required filename inside a skill folder. Matches Anthropic's
Agent Skills format byte-for-byte so a Jinzo skill is a Claude Code
skill is a Codex CLI skill."""

RESOURCES_DIRNAME = "resources"
SCRIPTS_DIRNAME = "scripts"

MAX_FRONTMATTER_BYTES = 16 * 1024
"""Frontmatter cap. Real frontmatter is well under 1 KiB; a
multi-megabyte YAML payload is either a model error or an attempt to
exhaust the parser."""

MAX_BODY_BYTES = 256 * 1024
"""Body cap. Tech-stack.md §4 constrains the body to ≤500 lines /
≤5,000 tokens; 256 KiB is an order of magnitude over that, leaving
slack for prose-heavy skills without inviting unbounded reads."""

_FRONTMATTER_DELIM = "---"

# Jinzo extensions live under a hyphenated prefix so the on-disk
# format stays spec-compatible with Claude Code etc. (tech-stack.md §4).
_JINZO_PREFIX = "jinzo-"


# ─── Errors ─────────────────────────────────────────────────────────


class SkillError(Exception):
    """Base class for skill-loader failures.

    Concrete subclasses distinguish "no such skill" from "skill found
    but malformed" so the CLI's ``jinzo skill validate`` command can
    report each one with a useful exit code.
    """


class SkillNotFoundError(SkillError):
    """The named skill was not found under any configured search
    path."""


class SkillFormatError(SkillError):
    """The skill folder exists but its on-disk shape is wrong:
    missing ``SKILL.md``, no frontmatter, unterminated frontmatter,
    YAML that does not parse to a mapping, etc.

    Distinct from :class:`SkillValidationError` because the error
    happens *before* the typed validator runs."""


class SkillValidationError(SkillError):
    """Frontmatter parsed as YAML but failed the typed schema —
    missing required fields, wrong types, out-of-range values, etc.

    Wraps the underlying :class:`pydantic.ValidationError` so callers
    can inspect the field-level errors when they need to."""

    def __init__(self, message: str, *, path: Path, cause: ValidationError) -> None:
        super().__init__(message)
        self.path = path
        self.cause = cause


class SkillFormatWarning(UserWarning):
    """Non-fatal issue while loading a skill — unknown frontmatter
    key, deprecated field shape, etc. Emitted via :func:`warnings.warn`
    so the operator sees it but the load still succeeds."""


# ─── Frontmatter schema ─────────────────────────────────────────────


class JinzoBudget(BaseModel):
    """Default per-run budget the skill suggests.

    Operators can override at run time; the skill's value is a hint,
    not an enforcement gate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_steps: int | None = Field(default=None, ge=1)
    max_cost_usd: float | None = Field(default=None, ge=0.0)


class SkillFrontmatter(BaseModel):
    """Typed view of the frontmatter block in a ``SKILL.md`` file.

    Field aliases convert the hyphenated on-disk keys
    (``allowed-tools``, ``sandbox-profile``, ``jinzo-version`` …) to
    snake_case attribute names. ``populate_by_name=True`` lets tests
    construct instances using either spelling.

    ``extra="allow"`` is deliberate: unknown top-level keys are
    captured into ``model_extra`` and surfaced as
    :class:`SkillFormatWarning`\\ s by :func:`load_skill`, rather
    than failing the load (R-1.D — Anthropic may add fields between
    Jinzo releases).
    """

    model_config = ConfigDict(
        extra="allow",
        frozen=True,
        populate_by_name=True,
        # Skill descriptions are prose; trailing whitespace is content.
        str_strip_whitespace=False,
    )

    # ── Spec-compatible fields ───────────────────────────────────

    name: str = Field(
        ...,
        min_length=1,
        max_length=64,
        pattern=r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$",
        description="Skill identifier — lowercase letters, digits, hyphens.",
    )
    description: str = Field(
        ...,
        min_length=1,
        max_length=1024,
        description=(
            "Routing copy. Always loaded into the model's context so "
            "the LLM can decide whether to activate this skill without "
            "reading the body."
        ),
    )
    license: str | None = Field(
        default=None,
        max_length=128,
        description="SPDX-style license identifier or short string.",
    )
    allowed_tools: tuple[str, ...] = Field(
        default=(),
        alias="allowed-tools",
        description=(
            "Names of tools this skill is permitted to call. Enforced "
            "by the bash tool's binary allowlist when the skill is "
            "active; matches Claude Code's allowed-tools semantics."
        ),
    )
    sandbox_profile: SandboxProfile | None = Field(
        default=None,
        alias="sandbox-profile",
        description=(
            "Pre-approved sandbox shape (capabilities + network + "
            "resources) the skill expects. Names a profile defined in "
            "``tools/base.py``."
        ),
    )

    # ── Jinzo extensions (jinzo- prefix; spec-compatible) ────────

    jinzo_version: str | None = Field(
        default=None,
        alias="jinzo-version",
        max_length=32,
        description="Jinzo skill schema version this file targets.",
    )
    jinzo_required_scope: tuple[str, ...] = Field(
        default=(),
        alias="jinzo-required-scope",
        description=(
            "Scope facets the engagement must include for this skill "
            "to load (e.g. ``[\"web\"]`` for web testing)."
        ),
    )
    jinzo_default_budget: JinzoBudget | None = Field(
        default=None,
        alias="jinzo-default-budget",
    )
    jinzo_verifiers: tuple[str, ...] = Field(
        default=(),
        alias="jinzo-verifiers",
        description="Dotted import paths of verifiers this skill expects.",
    )
    jinzo_stages: tuple[str, ...] = Field(
        default=(),
        alias="jinzo-stages",
        description="Engagement stages the skill applies to.",
    )

    # ── Validators ────────────────────────────────────────────────

    @field_validator("allowed_tools", "jinzo_required_scope", "jinzo_verifiers", "jinzo_stages")
    @classmethod
    def _no_blanks(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        for i, item in enumerate(v):
            if not item or not item.strip():
                raise ValueError(f"item [{i}] must be a non-empty string")
        return v


# ─── Skill object ───────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Skill:
    """A loaded skill — frontmatter parsed, body lazily readable.

    The dataclass holds level-1 state (frontmatter, paths) eagerly.
    Level-2 (body) and level-3 (resources/scripts) reads happen via
    :meth:`load_body` and :meth:`load_resource` so the cost of
    discovering N skills does not scale with the size of their bodies.
    """

    frontmatter: SkillFrontmatter
    path: Path
    """Absolute path to the skill's directory (``<root>/<name>``)."""
    body_offset: int
    """Byte offset in ``SKILL.md`` where the body starts (after the
    closing ``---``). :meth:`load_body` seeks here."""
    has_resources: bool
    has_scripts: bool

    @property
    def skill_md(self) -> Path:
        return self.path / SKILL_FILENAME

    @property
    def resources_dir(self) -> Path | None:
        return self.path / RESOURCES_DIRNAME if self.has_resources else None

    @property
    def scripts_dir(self) -> Path | None:
        return self.path / SCRIPTS_DIRNAME if self.has_scripts else None

    # ── Level 2 — body ────────────────────────────────────────────

    def load_body(self) -> str:
        """Return the markdown body of the skill (the bytes after
        the closing frontmatter delimiter), decoded as UTF-8."""
        try:
            raw = self.skill_md.read_bytes()
        except OSError as exc:
            raise SkillFormatError(
                f"failed to read SKILL.md for {self.frontmatter.name!r}: {exc}"
            ) from exc
        if len(raw) > MAX_BODY_BYTES + MAX_FRONTMATTER_BYTES:
            raise SkillFormatError(
                f"SKILL.md for {self.frontmatter.name!r} exceeds "
                f"{MAX_BODY_BYTES + MAX_FRONTMATTER_BYTES}-byte cap"
            )
        return raw[self.body_offset :].decode("utf-8", errors="replace")

    # ── Level 3 — resources ───────────────────────────────────────

    def load_resource(self, name: str) -> bytes:
        """Read a file from this skill's ``resources/`` directory.

        ``name`` is interpreted relative to ``resources/`` and is
        rejected if it tries to escape (absolute path or any ``..``
        segment).
        """
        if self.resources_dir is None:
            raise SkillFormatError(
                f"skill {self.frontmatter.name!r} has no resources/ directory"
            )
        cleaned = _safe_relative_name(name)
        target = self.resources_dir / cleaned
        # Resolve and re-check containment — the cheap textual check
        # above catches obvious traversal; the resolved-path check
        # catches symlinks pointed outside the dir.
        try:
            resolved = target.resolve(strict=True)
            base = self.resources_dir.resolve(strict=True)
        except OSError as exc:
            raise SkillFormatError(
                f"resource {name!r} not found under "
                f"{self.frontmatter.name!r}: {exc}"
            ) from exc
        if not _is_within(base, resolved):
            raise SkillFormatError(
                f"resource {name!r} escapes the skill's resources/ "
                f"directory (resolved to {resolved})"
            )
        return resolved.read_bytes()


# ─── Discovery + loading ────────────────────────────────────────────


def default_search_paths() -> tuple[Path, ...]:
    """Project ``./skills/`` first, then ``~/.jinzo/skills/``.

    Project skills shadow user skills on name collision. The
    operator's home dir is read at call time, not module-import time,
    so test fixtures that patch ``HOME`` work as expected."""
    return (
        Path("skills"),
        Path.home() / ".jinzo" / "skills",
    )


@dataclass(frozen=True, slots=True)
class SkillSource:
    """A skill folder discovered on disk, before its frontmatter has
    been parsed. Distinct from :class:`Skill` so callers can list
    available skills without paying the per-skill parse cost."""

    name: str
    path: Path
    root: Path
    """The search-path root the skill was discovered under — useful
    for distinguishing project vs user skills in CLI output."""


def discover(
    search_paths: Sequence[Path] | None = None,
) -> Iterator[SkillSource]:
    """Yield every well-shaped skill folder under ``search_paths``.

    "Well-shaped" means a directory whose immediate name is a valid
    skill identifier and which contains a ``SKILL.md`` file. Folders
    that look like skills but lack a ``SKILL.md`` are skipped silently;
    the operator can run ``jinzo skill validate`` on a path directly
    to get a structured error.

    Skills are deduplicated by name in **search-path order** — the
    first search path that yields a given name wins, subsequent
    matches are dropped. With the default search paths, project
    skills shadow user skills.
    """
    roots = tuple(search_paths) if search_paths is not None else default_search_paths()
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir(), key=lambda p: p.name):
            if not child.is_dir():
                continue
            if not (child / SKILL_FILENAME).is_file():
                continue
            name = child.name
            if name in seen:
                continue
            seen.add(name)
            yield SkillSource(name=name, path=child, root=root)


def load_skill(path: Path) -> Skill:
    """Parse the ``SKILL.md`` at ``<path>/SKILL.md`` into a
    :class:`Skill`.

    Raises:

    * :class:`SkillFormatError` if ``SKILL.md`` is missing, lacks a
      frontmatter block, or contains malformed YAML.
    * :class:`SkillValidationError` if the frontmatter parses but
      fails the typed schema (missing required fields, wrong types).

    Emits :class:`SkillFormatWarning` for each unknown top-level key
    encountered. The skill still loads — the warning surfaces a
    suspected typo without blocking the operator.
    """
    skill_md = path / SKILL_FILENAME
    if not skill_md.is_file():
        raise SkillFormatError(
            f"no {SKILL_FILENAME} under {path}; not a skill folder"
        )

    raw_bytes = skill_md.read_bytes()
    if len(raw_bytes) > MAX_BODY_BYTES + MAX_FRONTMATTER_BYTES:
        raise SkillFormatError(
            f"{skill_md} exceeds {MAX_BODY_BYTES + MAX_FRONTMATTER_BYTES}-byte cap"
        )

    fm_text, body_offset = _split_frontmatter(raw_bytes, skill_md)
    fm_data = _parse_yaml_mapping(fm_text, skill_md)
    fm_model = _validate_frontmatter(fm_data, skill_md)

    has_resources = (path / RESOURCES_DIRNAME).is_dir()
    has_scripts = (path / SCRIPTS_DIRNAME).is_dir()

    # Spec-vs-folder name consistency. Anthropic's tooling expects
    # the folder name to match the frontmatter's ``name`` exactly;
    # we enforce the same so a Jinzo skill loaded by Claude Code
    # behaves identically. A mismatch is a hard error, not a warning.
    if path.name != fm_model.name:
        raise SkillFormatError(
            f"skill folder name {path.name!r} does not match "
            f"frontmatter name {fm_model.name!r}; rename one to match"
        )

    return Skill(
        frontmatter=fm_model,
        path=path.resolve(),
        body_offset=body_offset,
        has_resources=has_resources,
        has_scripts=has_scripts,
    )


def find_skill(name: str, search_paths: Sequence[Path] | None = None) -> Skill:
    """Resolve ``name`` to a :class:`Skill` via :func:`discover` +
    :func:`load_skill`. Project skills shadow user skills.

    Raises :class:`SkillNotFoundError` if no skill with that name is
    discoverable under the configured search paths.
    """
    for source in discover(search_paths):
        if source.name == name:
            return load_skill(source.path)
    raise SkillNotFoundError(f"no skill named {name!r} on the search path")


# ─── Internal parsing helpers ───────────────────────────────────────


def _split_frontmatter(raw: bytes, path: Path) -> tuple[str, int]:
    """Split a SKILL.md file into (frontmatter text, body byte offset).

    The Anthropic Agent Skills format requires the very first three
    bytes to be ``---\\n`` (or ``---\\r\\n``). A closing ``---`` on
    a line by itself ends the block. The body byte offset is one byte
    past the closing delimiter's newline.
    """
    text = raw.decode("utf-8", errors="strict") if _is_utf8(raw) else None
    if text is None:
        raise SkillFormatError(f"{path} is not valid UTF-8")

    # Must start with the opening delimiter on the first line.
    first_nl = text.find("\n")
    if first_nl == -1 or text[:first_nl].rstrip("\r") != _FRONTMATTER_DELIM:
        raise SkillFormatError(
            f"{path} does not start with a YAML frontmatter delimiter "
            f"(expected '---' on the first line)"
        )

    # Find the closing delimiter on its own line.
    cursor = first_nl + 1
    fm_start = cursor
    fm_end: int | None = None
    body_start: int | None = None
    while cursor < len(text):
        nl = text.find("\n", cursor)
        # Last line without a trailing newline — treat the whole
        # remainder as one line.
        line_end = len(text) if nl == -1 else nl
        line = text[cursor:line_end].rstrip("\r")
        if line == _FRONTMATTER_DELIM:
            fm_end = cursor
            body_start = line_end + 1 if nl != -1 else len(text)
            break
        cursor = line_end + 1

    if fm_end is None or body_start is None:
        raise SkillFormatError(
            f"{path} frontmatter is unterminated (no closing '---' line)"
        )

    fm_text = text[fm_start:fm_end]
    if len(fm_text.encode("utf-8")) > MAX_FRONTMATTER_BYTES:
        raise SkillFormatError(
            f"{path} frontmatter exceeds {MAX_FRONTMATTER_BYTES}-byte cap"
        )
    # Body offset is in *bytes* — re-encode the prefix to count.
    body_offset = len(text[:body_start].encode("utf-8"))
    return fm_text, body_offset


def _parse_yaml_mapping(fm_text: str, path: Path) -> dict[str, Any]:
    """Safe-load YAML; demand a top-level mapping."""
    try:
        loaded = yaml.safe_load(fm_text)
    except yaml.YAMLError as exc:
        raise SkillFormatError(f"{path} frontmatter YAML parse error: {exc}") from exc
    if loaded is None:
        raise SkillFormatError(f"{path} frontmatter is empty")
    if not isinstance(loaded, dict):
        raise SkillFormatError(
            f"{path} frontmatter must be a mapping, got {type(loaded).__name__}"
        )
    # YAML allows non-string keys; SKILL.md does not. Reject early so
    # the Pydantic ValidationError we surface is keyed by *string*
    # field names, not whatever Python objects PyYAML produced.
    bad_keys = [k for k in loaded if not isinstance(k, str)]
    if bad_keys:
        raise SkillFormatError(
            f"{path} frontmatter has non-string keys: {bad_keys!r}"
        )
    return loaded


def _validate_frontmatter(data: Mapping[str, Any], path: Path) -> SkillFrontmatter:
    """Construct a :class:`SkillFrontmatter`, warn on unknown keys."""
    try:
        model = SkillFrontmatter.model_validate(data)
    except ValidationError as exc:
        raise SkillValidationError(
            f"{path} frontmatter failed validation: {exc.error_count()} error(s)",
            path=path,
            cause=exc,
        ) from exc

    known = _known_aliases(SkillFrontmatter)
    unknown = sorted(k for k in data if k not in known)
    for key in unknown:
        if key.startswith(_JINZO_PREFIX):
            warnings.warn(
                f"{path}: unknown jinzo-extension key {key!r}; ignored "
                f"(forward-compat with newer Jinzo schema)",
                SkillFormatWarning,
                stacklevel=2,
            )
        else:
            warnings.warn(
                f"{path}: unknown frontmatter key {key!r}; ignored "
                f"(typo? or newer Anthropic Agent Skills field)",
                SkillFormatWarning,
                stacklevel=2,
            )
    return model


def _known_aliases(model_cls: type[BaseModel]) -> frozenset[str]:
    """Return every accepted on-disk key for ``model_cls``: each
    field's primary name plus its alias if one is set."""
    keys: set[str] = set()
    for field_name, info in model_cls.model_fields.items():
        keys.add(field_name)
        alias = info.alias
        if alias is not None:
            keys.add(alias)
    return frozenset(keys)


def _is_utf8(raw: bytes) -> bool:
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _safe_relative_name(name: str) -> Path:
    """Reject obvious traversal attempts before the filesystem
    sees them. Symlink games are caught by the resolved-path check
    in :meth:`Skill.load_resource`."""
    if not name or name.strip() != name:
        raise SkillFormatError(f"resource name {name!r} is empty or padded")
    p = Path(name)
    if p.is_absolute():
        raise SkillFormatError(f"resource name {name!r} must be relative")
    if any(part == ".." for part in p.parts):
        raise SkillFormatError(f"resource name {name!r} contains '..' segment")
    return p


def _is_within(base: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(base)
    except ValueError:
        return False
    return True


__all__ = [
    "MAX_BODY_BYTES",
    "MAX_FRONTMATTER_BYTES",
    "RESOURCES_DIRNAME",
    "SCRIPTS_DIRNAME",
    "SKILL_FILENAME",
    "JinzoBudget",
    "Skill",
    "SkillError",
    "SkillFormatError",
    "SkillFormatWarning",
    "SkillFrontmatter",
    "SkillNotFoundError",
    "SkillSource",
    "SkillValidationError",
    "default_search_paths",
    "discover",
    "find_skill",
    "load_skill",
]
