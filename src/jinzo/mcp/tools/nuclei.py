"""``nuclei`` — first MCP-wrapped tool (M1.9).

The roadmap chose nuclei as the leading candidate for the first
MCP-routed tool: template-driven HTTP scanner with structured JSON
output, the kind of tool whose surface is too large to vendor as a
hand-rolled native wrapper but well-defined enough that an MCP
server in the wild can drive it. The harness contract is the same
as :class:`~jinzo.tools.bash.BashTool`:

* Pydantic input — :class:`NucleiInput` — locks the LLM-facing
  schema and runs the security checks we can do statically (target
  count caps, severity allowlist, no NUL bytes).
* Pydantic output — :class:`NucleiOutput` — extends the generic
  :class:`~jinzo.mcp.adapter.MCPToolOutput` with parsed
  :class:`NucleiFinding` records.
* Engagement-scope check at :meth:`NucleiTool.run` time — same
  shape as :class:`BashTool`'s scope check, against the engagement
  the harness was started with. Out-of-scope targets refuse
  *before* the MCP call lands on the server.
* Sandbox-emitted ``output_hash`` — the MCP server's bytes feed
  the hash via :meth:`MCPCallResult.output_hash`; replay re-derives
  it from the recorded blob.

The MCP server itself is not shipped here. The operator points
``~/.jinzo/skills.toml`` at a nuclei-MCP server (the in-tree
:mod:`jinzo.mcp.servers.nuclei` is one option; community servers
are another) and :func:`make_nuclei_tool` builds the adapter
against the configured client.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field, field_validator

from jinzo.mcp.adapter import MCPToolAdapter, MCPToolOutput
from jinzo.sandbox.base import ScopeViolation
from jinzo.tools.base import (
    SandboxProfile,
    ToolDispatchError,
    ToolInput,
    ToolSpec,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jinzo.core.scope import Scope
    from jinzo.mcp.client import MCPCallResult, MCPClient
    from jinzo.tools.base import ToolCallContext, ToolOutput

# ─── Tunables ───────────────────────────────────────────────────────


MAX_TARGETS = 64
"""Per-call target cap. Real recon batches are well under this; a
1,000-host call is more likely a model error than a legitimate need."""

MAX_TEMPLATES = 256

VALID_SEVERITIES = ("info", "low", "medium", "high", "critical", "unknown")

DEFAULT_TIMEOUT_S = 300

MAX_TIMEOUT_S = 3600

DEFAULT_REMOTE_NAME = "nuclei.scan"
"""Default tool name on the MCP server side. Operators can override
via :func:`make_nuclei_tool` when their server names the tool
differently (e.g. ``scan`` vs ``nuclei.scan``)."""


# ─── Pydantic input ─────────────────────────────────────────────────


class NucleiInput(ToolInput):
    """Arguments for one nuclei scan dispatched over MCP.

    Mirrors the cross-server-portable subset of nuclei's CLI surface
    — targets, templates, severities, timeout. The MCP server is
    expected to translate these into its underlying nuclei
    invocation; the harness does not pass nuclei-specific flags.
    """

    targets: tuple[str, ...] = Field(
        ...,
        min_length=1,
        max_length=MAX_TARGETS,
        description=(
            "Hosts or URLs to scan. Each entry is checked against "
            "the engagement scope at dispatch time; an out-of-scope "
            "target raises a structured refusal before the MCP call."
        ),
    )
    templates: tuple[str, ...] = Field(
        default=(),
        max_length=MAX_TEMPLATES,
        description=(
            "Template IDs or template-set names the server should "
            "run (e.g. ``cves/2023``, ``exposures/configs``). Empty "
            "means the server's default template set."
        ),
    )
    severity: tuple[str, ...] = Field(
        default=(),
        description=(
            "Filter findings to these severities. Each must be one "
            f"of {VALID_SEVERITIES}. Empty means no severity filter."
        ),
    )
    timeout_s: int = Field(
        default=DEFAULT_TIMEOUT_S,
        ge=1,
        le=MAX_TIMEOUT_S,
        description="Per-call timeout in seconds, applied at the MCP server.",
    )

    @field_validator("targets", "templates")
    @classmethod
    def _no_blanks(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        for i, item in enumerate(v):
            if not item or not item.strip():
                raise ValueError(f"item [{i}] must be a non-empty string")
            if "\x00" in item:
                raise ValueError(f"item [{i}] contains a NUL byte")
        return v

    @field_validator("severity")
    @classmethod
    def _valid_severities(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        for s in v:
            if s not in VALID_SEVERITIES:
                raise ValueError(
                    f"severity {s!r} not in {VALID_SEVERITIES}"
                )
        return v


# ─── Structured finding ────────────────────────────────────────────


class NucleiFinding(BaseModel):
    """One finding parsed from the server's ``structuredContent``.

    The MCP-server contract assumed by Jinzo is that ``structured``
    is either ``None`` (no findings or text-only reply) or a mapping
    with a ``findings`` array of objects shaped like this. Servers
    that return a different shape see their structured payload
    forwarded verbatim on :attr:`NucleiOutput.structured` and an
    empty :attr:`NucleiOutput.findings`."""

    model_config = ConfigDict(extra="allow", frozen=True)

    template_id: str = Field(
        ...,
        description="Nuclei template that fired (e.g. ``cve-2023-1234``).",
    )
    severity: str = Field(
        ...,
        description="Severity reported by the template.",
    )
    target: str = Field(
        ...,
        description="Resolved target URL or host the template fired against.",
    )
    name: str | None = Field(
        default=None,
        description="Human-readable name from the template's metadata.",
    )
    matcher: str | None = Field(
        default=None,
        description="Specific matcher inside the template that fired.",
    )


# ─── Pydantic output ────────────────────────────────────────────────


class NucleiOutput(MCPToolOutput):
    """Parsed result of one nuclei scan.

    Inherits :attr:`output_hash`, :attr:`text`, :attr:`structured`
    from :class:`MCPToolOutput`; adds :attr:`findings` parsed from
    the server's ``structuredContent`` when present.
    """

    findings: tuple[NucleiFinding, ...] = Field(
        default=(),
        description="Findings parsed from the MCP server's structured reply.",
    )


# ─── Tool ───────────────────────────────────────────────────────────


class NucleiTool(MCPToolAdapter):
    """MCP-routed nuclei wrapper with engagement-scope enforcement.

    Constructed via :func:`make_nuclei_tool`. The class exists so
    the adapter can override :meth:`run` to check scope and
    :meth:`_build_output` to parse findings — the rest of the
    contract is delegated to :class:`MCPToolAdapter`.
    """

    spec: ClassVar[ToolSpec]

    def __init__(
        self,
        *,
        spec: ToolSpec,
        remote_name: str,
        client: MCPClient,
        scope: Scope,
    ) -> None:
        super().__init__(spec=spec, remote_name=remote_name, client=client)
        self._scope = scope

    async def run(
        self,
        inp: ToolInput,
        ctx: ToolCallContext,
    ) -> ToolOutput:
        if not isinstance(inp, NucleiInput):
            # The agent loop validates against ``spec.input_model``
            # before reaching us; this guard catches direct misuse.
            raise ToolDispatchError(
                f"NucleiTool.run expected NucleiInput, got {type(inp).__name__}"
            )
        # Engagement-scope check on every target. Same audit shape as
        # the bash scope check — ScopeViolation propagates and the
        # agent loop emits ``tool.call.refused`` with reason.
        targets = self._scope.extract_targets(inp.targets)
        for tgt in targets:
            if not self._scope.permits(tgt):
                raise ScopeViolation(
                    f"target {tgt!r} is outside engagement scope"
                )
        return await super().run(inp, ctx)

    def _to_remote_arguments(
        self,
        inp: ToolInput,
    ) -> Mapping[str, Any]:
        # Forward only the fields the server expects on the wire.
        # ``timeout_s`` becomes ``timeout``, severities become a
        # comma-joined string when the list is non-empty (the most
        # common nuclei-server convention) — empty severities are
        # omitted so the server applies its default.
        assert isinstance(inp, NucleiInput)  # noqa: S101
        payload: dict[str, Any] = {
            "targets": list(inp.targets),
            "timeout": inp.timeout_s,
        }
        if inp.templates:
            payload["templates"] = list(inp.templates)
        if inp.severity:
            payload["severity"] = ",".join(inp.severity)
        return payload

    def _build_output(
        self,
        result: MCPCallResult,
        *,
        duration_ms: int,
    ) -> ToolOutput:
        # Default fields first; then parse findings from the
        # structured payload. A server returning a non-dict
        # ``structured`` (or a dict without ``findings``) yields an
        # empty findings tuple — the raw payload is still on
        # :attr:`NucleiOutput.structured` for verifier inspection.
        findings = _parse_findings(result.structured)
        return NucleiOutput(
            output_hash=result.output_hash(),
            exit_code=1 if result.is_error else 0,
            duration_ms=duration_ms,
            timed_out=False,
            text=result.text,
            structured=result.structured,
            is_error=result.is_error,
            findings=findings,
        )


def _parse_findings(structured: Any) -> tuple[NucleiFinding, ...]:
    """Best-effort parse of ``structuredContent.findings`` into a
    tuple of :class:`NucleiFinding`. Anything that doesn't fit the
    expected shape is silently dropped — the verifier's job is to
    notice an empty findings tuple alongside a non-empty
    ``structured`` payload, not the parser's."""
    if not isinstance(structured, dict):
        return ()
    raw = structured.get("findings")
    if not isinstance(raw, list):
        return ()
    out: list[NucleiFinding] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            out.append(NucleiFinding.model_validate(item))
        except (ValueError, TypeError):
            continue
    return tuple(out)


# ─── Factory ────────────────────────────────────────────────────────


def make_nuclei_tool(
    *,
    client: MCPClient,
    scope: Scope,
    name: str = "nuclei",
    remote_name: str = DEFAULT_REMOTE_NAME,
) -> NucleiTool:
    """Build a :class:`NucleiTool` against ``client`` and ``scope``.

    The ``name`` is the LLM-facing tool name (what the model writes
    in ``tool_calls[].function.name``); ``remote_name`` is what the
    MCP server exposes — they may differ when the operator wants
    nuclei to look like a generic ``scan`` tool to the model, or
    vice versa.
    """
    spec = ToolSpec(
        name=name,
        description=(
            "Run nuclei templates against engagement-scoped HTTP(S) "
            "targets via an MCP-wrapped scanner. Pass ``targets`` as "
            "a list of host/URL strings; each is scope-checked before "
            "dispatch. Optional ``templates`` and ``severity`` filters "
            "narrow the scan. Findings come back in ``findings`` "
            "(parsed) and ``structured`` (server payload)."
        ),
        input_model=NucleiInput,
        output_model=NucleiOutput,
        sandbox_profile=SandboxProfile.NETWORK_VIA_PROXY,
    )
    return NucleiTool(
        spec=spec,
        remote_name=remote_name,
        client=client,
        scope=scope,
    )


__all__ = [
    "DEFAULT_REMOTE_NAME",
    "MAX_TARGETS",
    "MAX_TEMPLATES",
    "MAX_TIMEOUT_S",
    "VALID_SEVERITIES",
    "NucleiFinding",
    "NucleiInput",
    "NucleiOutput",
    "NucleiTool",
    "make_nuclei_tool",
]
