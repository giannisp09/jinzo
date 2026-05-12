"""``bash`` — the default tool (M1.4).

The harness ships *one* general-purpose tool that covers the bulk of
Kali-style work. The model emits an argv list (never a shell string;
the harness never invokes a shell on the host); the tool runs it
inside the engagement-scoped sandbox via :class:`Sandbox.exec` and
returns a :class:`BashOutput` carrying the sandbox-emitted output
hash.

See ``specs/tech-stack.md`` §6 for the bash-first rationale and
``specs/adr/0006-tool-wrapper-contract.md`` for the four-part
contract this wrapper satisfies.

The tool's input validator does the security work that doesn't
require runtime state: argv shape, timeout/cwd bounds. The
engagement-scope check (any hostname or CIDR in argv must be inside
the configured scope) happens at :meth:`BashTool.run` time because
it depends on the engagement, not the input alone — and the audit
chain wants to record a `tool.call.refused` event with the offending
target rather than masking it as a generic validation error.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from pydantic import Field, field_validator

from jinzo.core.budget import BudgetExceeded
from jinzo.sandbox.base import (
    ProcessResult,
    SandboxError,
    ScopeViolation,
    assert_safe_inside_path,
)
from jinzo.tools.base import (
    SandboxProfile,
    ToolCallContext,
    ToolDispatchError,
    ToolInput,
    ToolOutput,
    ToolSpec,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from jinzo.core.scope import Scope

# ─── Tunables ───────────────────────────────────────────────────


DEFAULT_TIMEOUT_S = 60
"""Default per-call timeout. Skills can request longer in the
``SKILL.md`` frontmatter; the bash validator caps at one hour to
keep a misbehaving call from holding a sandbox indefinitely."""

MAX_TIMEOUT_S = 3600
MAX_ARGV_LEN = 64
"""argv length cap. Real recon commands are well under this; a
runaway list is more likely a model bug than a legitimate need."""

MAX_ARGV_TOKEN_BYTES = 4 * 1024
"""Per-token byte cap. nuclei templates and ffuf wordlists are file
paths, not literals; multi-kilobyte argv tokens are a red flag."""

DEFAULT_CWD = "/work"
"""Default working directory inside the sandbox — the writeable
tmpfs the M1.1 sandbox spec mounts."""

# ─── Pydantic input ────────────────────────────────────────────


class BashInput(ToolInput):
    """Argv for one sandboxed exec.

    The model produces ``argv`` as a list; the harness never invokes
    a shell on the host. ``argv[0]`` is the program; ``argv[1:]`` are
    its arguments. Pipelines and shell metacharacters are passed as
    arguments to a shell *inside the sandbox* if the model invokes
    one explicitly (``["sh", "-c", "..."]``); the host always uses
    a list-form exec.
    """

    argv: list[str] = Field(
        ...,
        min_length=1,
        max_length=MAX_ARGV_LEN,
        description=(
            "Command to run, as a list of strings. argv[0] is the "
            "program; argv[1:] are its arguments. Do not pass a single "
            "shell string here — split the command into a list."
        ),
    )
    cwd: str | None = Field(
        default=None,
        description=(
            "Working directory inside the sandbox; absolute path "
            "(default /work). Must not contain '..' segments."
        ),
    )
    timeout_s: int = Field(
        default=DEFAULT_TIMEOUT_S,
        ge=1,
        le=MAX_TIMEOUT_S,
        description="Per-call timeout in seconds.",
    )
    stdin: bytes | None = Field(
        default=None,
        description="Optional bytes to feed to the process's stdin.",
    )

    @field_validator("argv")
    @classmethod
    def _no_empty_program(cls, v: list[str]) -> list[str]:
        if not v[0] or not v[0].strip():
            raise ValueError("argv[0] (program name) must be non-empty")
        return v

    @field_validator("argv")
    @classmethod
    def _bounded_token_size(cls, v: list[str]) -> list[str]:
        for i, tok in enumerate(v):
            if len(tok.encode("utf-8")) > MAX_ARGV_TOKEN_BYTES:
                raise ValueError(
                    f"argv[{i}] exceeds {MAX_ARGV_TOKEN_BYTES}-byte token cap"
                )
            if "\x00" in tok:
                raise ValueError(f"argv[{i}] contains a NUL byte")
        return v

    @field_validator("cwd")
    @classmethod
    def _safe_cwd(cls, v: str | None) -> str | None:
        if v is None:
            return v
        # Reuse the sandbox-side path-safety guard. ``ScopeViolation``
        # is a runtime ``SandboxError``; Pydantic only forwards
        # ``ValueError``-shaped failures into ``ValidationError``, so
        # we re-raise as ``ValueError`` to keep the validator's
        # contract uniform (callers see only ``ValidationError``).
        try:
            return assert_safe_inside_path(v)
        except ScopeViolation as exc:
            raise ValueError(str(exc)) from exc


# ─── Pydantic output ───────────────────────────────────────────


class BashOutput(ToolOutput):
    """Parsed result of one bash exec.

    ``stdout`` and ``stderr`` are decoded UTF-8 (with
    ``errors='replace'``) from the sandbox-emitted bytes. The
    canonical record is the byte-level :attr:`output_hash` inherited
    from :class:`ToolOutput`; the audit blob carries the same bytes
    that produced the hash, so a verifier on replay re-derives it
    even if the decoded text differs from the raw bytes.
    """

    cmd: tuple[str, ...] = Field(
        ...,
        description="The argv as actually dispatched to the sandbox.",
    )
    stdout: str = Field(
        default="",
        description="Process stdout, UTF-8 decoded with errors='replace'.",
    )
    stderr: str = Field(
        default="",
        description="Process stderr, UTF-8 decoded with errors='replace'.",
    )


# ─── Tool implementation ───────────────────────────────────────


class BashTool:
    """Sandbox-mediated command execution for the agent loop.

    Construct with the engagement :class:`Scope` and any per-skill
    binary allow/deny lists. The same tool instance is reusable
    across calls — :meth:`run` is stateless beyond the references
    captured at construction.

    The tool does *not* own a sandbox; the agent loop hands one in
    via :class:`ToolCallContext`. That keeps sandbox lifecycle (one
    per agent run, many calls inside) decoupled from tool dispatch.
    """

    spec: ClassVar[ToolSpec] = ToolSpec(
        name="bash",
        description=(
            "Execute a command in the engagement-scoped sandbox.\n\n"
            "Pass argv as a list (e.g. [\"nmap\", \"-sV\", \"target.local\"]). "
            "The host never invokes a shell — pipelines and metacharacters "
            "must be wrapped in your own shell call (e.g. "
            "[\"sh\", \"-c\", \"<pipeline>\"]) and run inside the sandbox.\n"
            "Targets are checked against engagement scope before dispatch; "
            "an out-of-scope hostname or CIDR raises a structured refusal."
        ),
        input_model=BashInput,
        output_model=BashOutput,
        sandbox_profile=SandboxProfile.DEFAULT,
    )

    def __init__(
        self,
        scope: Scope,
        *,
        allowed_binaries: Sequence[str] | None = None,
        denied_binaries: Sequence[str] = (),
    ) -> None:
        self._scope = scope
        # Programs the tool may invoke. ``None`` = unrestricted (the
        # default; per-skill restriction comes from the SKILL.md
        # ``allowed-tools`` frontmatter, applied when the agent loop
        # constructs the tool for that skill — M1.6).
        self._allowed: frozenset[str] | None = (
            None if allowed_binaries is None else frozenset(allowed_binaries)
        )
        self._denied: frozenset[str] = frozenset(denied_binaries)

    # ── Run ─────────────────────────────────────────────────────

    async def run(
        self,
        inp: BashInput,
        ctx: ToolCallContext,
    ) -> BashOutput:
        # 1. Binary allow/deny — fast path, before scope check.
        program = inp.argv[0]
        if program in self._denied:
            raise ToolDispatchError(
                f"binary {program!r} is denied by the active skill / engagement"
            )
        if self._allowed is not None and program not in self._allowed:
            raise ToolDispatchError(
                f"binary {program!r} is not in the active skill's "
                f"allowed-tools list"
            )

        # 2. Engagement scope. Any hostname/CIDR in argv must be
        # inside the engagement; raises ScopeViolation otherwise.
        # Done before sandbox dispatch so the audit log records a
        # clean refusal with the offending target rather than a
        # half-executed command.
        try:
            self._scope.assert_argv_in_scope(inp.argv)
        except ScopeViolation:
            raise

        # 3. Dispatch. The sandbox emits the canonical output hash;
        # we never recompute it from the model's view of the bytes.
        try:
            result: ProcessResult = await ctx.sandbox.exec(
                inp.argv,
                cwd=inp.cwd or DEFAULT_CWD,
                timeout_s=float(inp.timeout_s),
                stdin=inp.stdin,
            )
        except SandboxError as exc:
            # Translate to a tool-level error so the agent loop's
            # tool-call audit shape stays uniform.
            raise ToolDispatchError(f"sandbox exec failed: {exc}") from exc

        # 4. Charge the budget. ``record_tool_call`` may raise
        # :class:`BudgetExceeded` — we let it propagate so the agent
        # loop's existing budget-handling path takes over (the same
        # path the model-call accountant uses).
        try:
            ctx.budget.record_tool_call(latency_ms=result.duration_ms)
        except BudgetExceeded:
            raise

        # 5. Parse output. Decoding errors are masked with replace —
        # the raw bytes are still in the audit blob via the hash.
        return BashOutput(
            output_hash=result.output_hash,
            exit_code=result.exit_code,
            duration_ms=result.duration_ms,
            timed_out=result.timed_out,
            cmd=result.cmd,
            stdout=result.stdout.decode("utf-8", errors="replace"),
            stderr=result.stderr.decode("utf-8", errors="replace"),
        )


__all__ = [
    "DEFAULT_CWD",
    "DEFAULT_TIMEOUT_S",
    "MAX_ARGV_LEN",
    "MAX_ARGV_TOKEN_BYTES",
    "MAX_TIMEOUT_S",
    "BashInput",
    "BashOutput",
    "BashTool",
]
