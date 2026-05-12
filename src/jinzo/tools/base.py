"""Tool primitives — :class:`Tool` Protocol, Pydantic I/O bases, and
:class:`ToolSpec` (M1.3).

Every Jinzo tool has the same shape::

    class FooInput(ToolInput):
        ...

    class FooOutput(ToolOutput):
        ...

    class FooTool:
        spec = ToolSpec(
            name="foo",
            description="...",
            input_model=FooInput,
            output_model=FooOutput,
            sandbox_profile=SandboxProfile.DEFAULT,
        )

        async def run(self, inp: FooInput, ctx: ToolCallContext) -> FooOutput:
            ...

The Protocol is structural — there is no inheritance requirement.
The two Pydantic bases enforce ``extra="forbid"`` and frozen
behaviour so a model that smuggles extra fields gets caught at
validation time, before the call ever reaches the sandbox.

The :class:`ToolCallContext` carries everything a tool needs at
dispatch: the sandbox to run in, the budget to charge, and the
trajectory step id the call corresponds to (for audit binding).
Tools never reach across into the harness's other state — anything
they need is on the context.

See ``specs/tech-stack.md`` §6 for the layered tool system rationale
(native Python wrappers + MCP) and the anti-soliloquy guard that the
:attr:`ToolOutput.output_hash` field commits to. Per the CLAUDE.md
hard rule, every concrete ``ToolInput`` subclass requires a
Hypothesis-fuzz test on its validator (M1.4 onward).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Protocol,
    runtime_checkable,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field

from jinzo.sandbox.base import (
    AllowedCapability,
    NetworkPolicy,
    ResourceLimits,
)

if TYPE_CHECKING:
    from jinzo.core.budget import Budget
    from jinzo.sandbox.base import Sandbox


# ─── Sandbox profile ────────────────────────────────────────────────


class SandboxProfile(StrEnum):
    """Pre-configured sandbox shapes addressable by name.

    Skills name a profile in their ``SKILL.md`` frontmatter; the
    registry resolves the name to a concrete
    :class:`SandboxProfileSpec` at dispatch time. Defining profiles
    centrally lets the operator audit the universe of allowed
    capability/network combinations without grepping every tool
    wrapper.
    """

    DEFAULT = "default"
    """Cap-drop ALL, no caps added, no network. The right answer for
    parser-only tools and any tool that doesn't actually need to
    touch a remote target."""

    NMAP_RAW = "nmap-raw"
    """Default + ``CAP_NET_RAW`` for nmap's SYN-style scans. Network
    is still gated by the engagement scope; the capability only
    affects what *kind* of packet the tool may craft."""

    NETWORK_VIA_PROXY = "network-via-proxy"
    """No added capabilities, but attaches to ``jinzo-egress`` so
    HTTP(S)-based tools (``httpx``, ``ffuf``, ``nuclei``) can reach
    the engagement scope through the egress proxy."""


@dataclass(frozen=True, slots=True)
class SandboxProfileSpec:
    """Concrete capability + network + resource shape behind a
    :class:`SandboxProfile` name."""

    name: SandboxProfile
    capabilities: tuple[AllowedCapability, ...] = ()
    proxy_required: bool = False
    """``True`` if the profile expects an egress-proxy URL on
    dispatch; the dispatch layer raises if the operator hasn't
    configured one and the profile demands it."""
    resources: ResourceLimits = field(default_factory=ResourceLimits)
    network: NetworkPolicy = field(default_factory=NetworkPolicy.deny_all)


# Profile registry — the canonical map from name → concrete spec. A
# tool wrapper only references the enum value; this dict is the
# single source of truth for "what does ``DEFAULT`` actually mean."
SANDBOX_PROFILES: Mapping[SandboxProfile, SandboxProfileSpec] = {
    SandboxProfile.DEFAULT: SandboxProfileSpec(
        name=SandboxProfile.DEFAULT,
    ),
    SandboxProfile.NMAP_RAW: SandboxProfileSpec(
        name=SandboxProfile.NMAP_RAW,
        capabilities=("NET_RAW",),
        proxy_required=False,
    ),
    SandboxProfile.NETWORK_VIA_PROXY: SandboxProfileSpec(
        name=SandboxProfile.NETWORK_VIA_PROXY,
        proxy_required=True,
    ),
}


# ─── Pydantic input / output bases ──────────────────────────────────


class ToolInput(BaseModel):
    """Base class for all tool input models.

    ``extra="forbid"`` rejects any field the tool does not declare —
    a model that hallucinates a ``--very-dangerous`` parameter cannot
    sneak it through. ``frozen=True`` keeps an instance immutable
    after construction so audit-bound copies of the inputs cannot
    drift (the audit hash and the dispatched call must reference the
    same bytes)."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=False,
        validate_assignment=True,
    )


class ToolOutput(BaseModel):
    """Base class for all tool output models.

    Every output carries a sandbox-emitted ``output_hash`` so the
    anti-soliloquy guard can prove the bytes the tool returned were
    produced inside the sandbox, not synthesised by the model
    (tech-stack.md §6). Concrete tool outputs add their parsed
    fields on top.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
    )

    output_hash: str = Field(
        ...,
        pattern=r"^sha256:[0-9a-f]{64}$",
        description="``sha256:<hex>`` of stdout || stderr || exit_code "
        "from the sandbox. Audit chain re-checks this on replay.",
    )
    exit_code: int = Field(
        0,
        ge=-128,
        le=255,
        description="Process exit code as observed inside the sandbox.",
    )
    duration_ms: int = Field(
        0,
        ge=0,
        description="Wall-clock duration of the sandbox exec, in ms.",
    )
    timed_out: bool = False


# ─── Tool spec ──────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """Static metadata for a tool — name, description, schemas,
    sandbox profile.

    The triple ``(name, input_model, output_model)`` is the LLM-
    facing contract; ``sandbox_profile`` is the operator-facing
    contract. Two tools with the same name in one registry is a
    programming error caught at registration; two tools with the
    same model class but different names is fine (alias dispatch).
    """

    name: str
    description: str
    input_model: type[ToolInput]
    output_model: type[ToolOutput]
    sandbox_profile: SandboxProfile = SandboxProfile.DEFAULT

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("ToolSpec.name must be a non-empty string")
        if not self.description or not self.description.strip():
            raise ValueError("ToolSpec.description must be a non-empty string")
        if not isinstance(self.input_model, type) or not issubclass(
            self.input_model, ToolInput
        ):
            raise TypeError(
                f"ToolSpec.input_model must subclass ToolInput, got {self.input_model!r}"
            )
        if not isinstance(self.output_model, type) or not issubclass(
            self.output_model, ToolOutput
        ):
            raise TypeError(
                f"ToolSpec.output_model must subclass ToolOutput, got {self.output_model!r}"
            )

    def to_llm_schema(self) -> dict[str, Any]:
        """Convert to the OpenAI / LiteLLM ``function`` tool schema.

        Pydantic's ``model_json_schema`` produces a JSON Schema
        compatible with every provider LiteLLM speaks; the OpenAI-
        flavoured wrapping ``{"type": "function", "function": {...}}``
        is the wire shape everyone agrees on.
        """
        params = self.input_model.model_json_schema()
        # Strip Pydantic's $defs into ``definitions`` if present —
        # OpenAI does not accept ``$defs`` at the top level of a
        # function schema. We keep ``$defs`` only when there are
        # nested models that genuinely need it.
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": params,
            },
        }


# ─── Call context ───────────────────────────────────────────────────


@dataclass(slots=True)
class ToolCallContext:
    """Per-call dispatch context.

    Created by the harness at tool-call time and handed to
    :meth:`Tool.run`. Tools never reach into the harness's own state;
    everything they need is on the context.

    ``audit_step_id`` is the trajectory step id the call corresponds
    to. The output's ``output_hash`` is committed to the audit chain
    under that id so replay can re-check the binding.
    """

    sandbox: Sandbox
    budget: Budget
    audit_step_id: int
    """Trajectory step id this call is associated with — anti-
    soliloquy hashes are committed under this id at audit time."""
    proxy_url: str | None = None
    """If set, sandboxes within this dispatch may route HTTP(S)
    egress through the engagement proxy. ``None`` keeps the deny-all
    default."""


# ─── Tool protocol + errors ─────────────────────────────────────────


@runtime_checkable
class Tool(Protocol):
    """Structural contract every tool must satisfy.

    The Protocol is intentionally minimal — a class attribute
    :attr:`spec` exposing the tool's :class:`ToolSpec`, and a single
    coroutine :meth:`run` that takes a validated input model and
    returns a typed output model. State (persistent shell sessions,
    cached parses, per-tool config) lives on the implementation class
    if needed; the Protocol does not impose constructor shape.
    """

    spec: ClassVar[ToolSpec]

    async def run(
        self,
        inp: ToolInput,
        ctx: ToolCallContext,
    ) -> ToolOutput: ...


class ToolError(Exception):
    """Base class for tool errors the harness handles cleanly.

    Tool implementations should subclass this rather than raising
    bare ``RuntimeError`` — the harness audits ``ToolError`` as a
    structured tool-call failure (recoverable) and bubbles other
    exceptions as a hard fault on the trajectory.
    """


class ToolValidationError(ToolError):
    """Validation failed at the tool boundary — either the model
    emitted a malformed input, or the registry could not resolve a
    requested tool name."""


class ToolDispatchError(ToolError):
    """Tool was found and inputs validated, but the dispatch itself
    failed (sandbox refused the call, scope violation, etc.).
    Distinguished from :class:`ToolValidationError` so the agent
    loop can report the right cause to the model."""


__all__ = [
    "SANDBOX_PROFILES",
    "SandboxProfile",
    "SandboxProfileSpec",
    "Tool",
    "ToolCallContext",
    "ToolDispatchError",
    "ToolError",
    "ToolInput",
    "ToolOutput",
    "ToolSpec",
    "ToolValidationError",
]
