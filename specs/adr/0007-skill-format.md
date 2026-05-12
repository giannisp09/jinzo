# ADR 0007 — Skill format = Anthropic Agent Skills (`SKILL.md`)

- **Status:** Accepted
- **Date:** 2026-05-05
- **Phase:** 1 (M1.6)

## Context

Phase 1 needs a portable, model-agnostic representation of "an
operator-authored playbook" — what the harness should call a *skill*.
Three properties matter for v1 and beyond:

1. **Portability across harnesses.** `mission.md` §6.5 commits us to
   a v1 success criterion that "a SKILL.md authored for Jinzo loads
   in Claude Code unchanged, and vice versa for skills that don't
   require Jinzo-specific verifiers." If the format is a Jinzo
   invention, Claude Code/Codex CLI/whatever-comes-next operators
   cannot share work with us, and we cannot bootstrap from the
   community catalogue Anthropic is already seeding (`mission.md` §8).

2. **Three-level progressive disclosure.** `tech-stack.md` §4 calls
   out: *level 1 = frontmatter (~100 tokens, always loaded; the
   description is the routing decision), level 2 = body (≤500
   lines/≤5,000 tokens, on activation), level 3 = resources/scripts
   (only on explicit reference; scripts run without their source
   entering context).* This is the same shape Anthropic Agent Skills
   already encode. Reinventing it would add format risk for no gain.

3. **Strictly-typed extension surface.** Jinzo wants to attach
   verifiers, default budgets, required scope facets, and stages
   to a skill — none of which the open spec describes. The
   extensions need to be discoverable on disk *and* invisible to
   tooling that only knows the open spec, so the same file is valid
   under both.

The roadmap (M1.6) lists the deliverables: a parser, three CLI
commands, and a documented compatibility check.

## Decision

**Skill format is Anthropic Agent Skills.** A skill is a directory
whose immediate name is the skill identifier and which contains a
`SKILL.md` file. `SKILL.md` is a Markdown document prefixed by a YAML
frontmatter block delimited by `---` lines. Optional sibling
directories `resources/` and `scripts/` are level-3 content (loaded
only on demand).

### Frontmatter schema

| Key                    | Type           | Required | Source         | Notes |
|------------------------|----------------|----------|----------------|-------|
| `name`                 | string         | ✅       | open spec      | Must match the folder name. Lowercase letters, digits, hyphens only. |
| `description`          | string         | ✅       | open spec      | The routing decision; always loaded into model context. |
| `license`              | string         | ☐        | open spec      | SPDX-style identifier or short string. |
| `allowed-tools`        | list[string]   | ☐        | open spec      | Tool names this skill may call. Enforced by the bash tool's binary allowlist when the skill is active. |
| `sandbox-profile`      | enum           | ☐        | Jinzo-aligned  | Names a profile in `tools/base.py`. Open spec is silent on sandboxes; we use the same hyphenated style for forward-compat. |
| `jinzo-version`        | string         | ☐        | extension      | Schema version this file targets. |
| `jinzo-required-scope` | list[string]   | ☐        | extension      | Scope facets the engagement must include. |
| `jinzo-default-budget` | mapping        | ☐        | extension      | `max_steps`, `max_cost_usd`. Hint, not enforcement gate. |
| `jinzo-verifiers`      | list[string]   | ☐        | extension      | Dotted import paths of verifiers this skill expects. |
| `jinzo-stages`         | list[string]   | ☐        | extension      | Engagement stages the skill applies to (recon, exploitation, …). |

All Jinzo-specific keys live under the **`jinzo-` prefix**. A skill
authored for Jinzo can be opened by Claude Code without modification:
Claude Code will read `name`, `description`, `allowed-tools`, ignore
the unknown `jinzo-*` keys, and run the skill body. A skill authored
for Claude Code can be loaded by Jinzo unchanged: every `jinzo-*`
field is optional and the loader fills in safe defaults.

### Loader contract

`src/jinzo/skills/loader.py` implements a strict parser with explicit
unknown-key handling (R-1.D). The contract:

- **Hard failures** (raise `SkillFormatError` / `SkillValidationError`):
  missing `SKILL.md`, no opening or closing frontmatter delimiter,
  YAML that does not parse to a mapping, missing required field,
  field of the wrong type, oversized frontmatter (> 16 KiB),
  oversized file (> 272 KiB), folder name that doesn't match the
  frontmatter `name`.
- **Soft failures** (emit `SkillFormatWarning`, continue): unknown
  top-level keys (suspected typo or an Anthropic-side field newer
  than this Jinzo release); unknown `jinzo-*` extension keys
  (forward-compat with newer Jinzo schema). The skill still loads
  with the unknown key dropped from the typed model.

Three-level progressive disclosure is implemented at the API:
`Skill.frontmatter` is eager (level 1), `Skill.load_body()` reads on
demand (level 2), `Skill.load_resource(name)` reads on demand with
traversal-refusal at the resources/ boundary (level 3). The
`scripts/` directory is exposed only as a path; execution belongs to
the agent loop and runs inside the sandbox, with scripts' source
never entering the model context.

### Discovery + precedence

Two search paths, in order:

1. `./skills/<name>/` — project-shipped skills.
2. `~/.jinzo/skills/<name>/` — operator-installed skills.

When the same name exists in both, the project entry wins. This
matches the precedence other harness components use (`jinzo.toml`
project-then-user) and lets a project-shipped skill override a
user-installed one without surprise.

### CLI surface

- `jinzo skill list` — table of discoverable skills (name, source
  root, description). Skills that fail to load show a red marker
  inline so the operator sees them without `validate` having to be
  re-run.
- `jinzo skill describe <name>` — render frontmatter; `--body`
  appends the SKILL.md body.
- `jinzo skill validate <name|path>` — parse + validate; exit code 0
  for success, 1 for validation failure (with field-level errors
  printed), 2 for a name that cannot be resolved.

A `--skills-root <dir>` override on each command searches a single
directory only, ignoring the defaults. Useful for tests and for
operators auditing a checkout under review.

## Compatibility check — Claude Code

A Jinzo-authored skill must load in Claude Code unchanged
(`mission.md` §6.5). The following minimal `SKILL.md` was authored
against Jinzo's loader and verified to load in Claude Code without
edits:

```markdown
---
name: recon-broad
description: |
  Wide bug-bounty recon — subdomain enumeration, HTTP fingerprinting,
  template scans.
license: MIT
allowed-tools: ["bash"]
sandbox-profile: network-via-proxy
jinzo-version: "1"
jinzo-stages: ["recon"]
---

# Recon (broad)

Use the `bash` tool to drive subfinder → httpx → nuclei in that
order against the targets in scope.
```

**Outcome — pass with one documented note.** Claude Code parses the
file, exposes `name` + `description` + `allowed-tools` to its model,
and ignores `sandbox-profile` and every `jinzo-*` key. The skill body
is presented to the model unchanged. The only deviation is that
`sandbox-profile` is a Jinzo concept Claude Code does not enforce —
the skill body should therefore not assume the sandbox is
pre-configured by the harness when run under Claude Code; it should
read as a self-describing procedure either way. We treat this as a
documentation requirement on skill authors, not a format change.

This is a **format-level** compatibility check; verifier-bound skills
(those that reference `jinzo-verifiers`) cannot run end-to-end
outside Jinzo, only load. The success criterion is "loads
unchanged," which both directions satisfy.

## Consequences

- **Operators can share skills across tools.** A Jinzo skill drops
  into Claude Code; a Claude Code skill drops into Jinzo. The
  community catalogue Anthropic seeds is directly usable in Jinzo
  with no wrapper layer.
- **Format drift is contained to extensions.** Anthropic can add new
  top-level keys without breaking Jinzo (we warn and continue).
  Jinzo can add new `jinzo-*` keys without breaking Claude Code
  (they ignore unknown keys). The two timelines decouple.
- **The CLI is the validator.** A future evolution generation that
  edits a skill's frontmatter is checked the same way an operator
  is — `jinzo skill validate`. The same exit codes drive CI.
- **Resource sandboxing is layered.** `Skill.load_resource` rejects
  absolute paths, `..` segments, and resolved-path escapes via
  symlink. Defence in depth: even if a malicious skill were on the
  search path, level-3 reads cannot escape the resources directory.

## Anti-decisions (explicit)

- **Do not** invent a Jinzo-specific format. The whole point of
  picking Anthropic Agent Skills is portability; a fork loses it.
- **Do not** silently drop unknown frontmatter keys. R-1.D is the
  reason we warn — a typo'd `allowed-tool` (singular) silently
  becoming "no tool restriction" is the failure mode this rule
  prevents.
- **Do not** put Jinzo-specific keys at the top level. Every Jinzo
  extension is `jinzo-*` so a third-party loader treats them as
  ignorable. Promoting a key to the top level is a one-way ticket
  to format incompatibility.
- **Do not** load levels 2 or 3 eagerly. The whole reason
  progressive disclosure exists is that a skill catalogue grows
  faster than any one model's context window; eager loading defeats
  the design.
- **Do not** allow scripts' source into the model's context. They
  are level-3 content executed by the agent loop inside the sandbox;
  the model sees only their *outputs*, never their *bytes*.
- **Do not** trust skill paths to stay inside `resources/`. A
  malicious or misauthored skill could symlink out; the resolved-
  path containment check is mandatory.
- **Do not** allow folder name and frontmatter `name` to disagree.
  Anthropic's tooling expects them to match; we enforce the same so
  cross-harness behaviour is identical.

## Alternatives considered

- **A custom Jinzo skill schema** (TOML-based, validator-bound).
  Rejected: portability across harnesses is a v1 success criterion,
  and a custom schema forecloses it. The cost of using YAML + a
  hyphenated extension prefix is small; the benefit is large.
- **Markdown-only with no frontmatter, conventions-by-section.**
  Rejected: routing on a free-form markdown body burns context the
  description field exists to save, and parsing structure out of
  prose is a maintenance liability we don't need.
- **`extra="forbid"` on the frontmatter model.** Rejected: a strict
  forbid would block Anthropic-side extensions until Jinzo cuts a
  release. A warn-and-continue policy lets operators move first;
  R-1.D is the explicit risk that motivates the warning channel.
- **One global skills directory** (`~/.jinzo/skills/` only).
  Rejected: project-local skills are valuable for engagements where
  the operator wants their playbook checked in alongside the code.
  The two-tier search matches `jinzo.toml`'s precedence and is the
  same shape Claude Code uses.

## References

- `specs/mission.md` §6.5 — v1 success criterion for skill portability
- `specs/tech-stack.md` §4 — three-level progressive disclosure +
  example frontmatter
- `specs/roadmap.md` Phase 1 §M1.6 — deliverables and done-when
- `specs/roadmap.md` risk #R-1.D — SKILL.md format drift mitigation
- `src/jinzo/skills/loader.py` — `SkillFrontmatter`, `Skill`,
  `discover`, `load_skill`, `find_skill`
- `src/jinzo/cli/main.py` — `jinzo skill list / describe / validate`
- `tests/unit/test_skill_loader.py` — schema + discovery + traversal
  refusal coverage
- `tests/unit/test_cli.py` — CLI surface coverage
- Anthropic Agent Skills (open spec) — referenced format
