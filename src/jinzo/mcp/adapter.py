"""MCP-routed tool adapter — satisfies the native :class:`Tool`
Protocol (M1.9, ADR 0006 + ADR 0008).

The adapter pairs a configured :class:`MCPServerConfig` + remote
tool name with a Pydantic input model and a Pydantic output model so
an MCP-routed call dispatches through ``tools/registry.py`` exactly
like a native tool. Three things make the audit shape parity hold:

1. **Pydantic input model.** The adapter's :attr:`spec.input_model`
   is a real ``ToolInput`` subclass — the agent loop validates the
   model's tool-call arguments against it before the adapter ever
   sees them. ``extra="forbid"`` + ``frozen=True`` are inherited
   from :class:`ToolInput`; the adapter does not relax them.
2. **Sandbox-style ``output_hash``.** :meth:`MCPCallResult.output_hash`
   computes ``sha256:<hex>`` over the canonical bytes of the wire
   result; the adapter copies that onto its
   :class:`ToolOutput`. Replay re-derives the same hash from the
   recorded blob.
3. **Same dispatch path.** The agent loop's
   ``tool.call.request`` / ``tool.call.result`` audit pair is keyed
   by tool *name*; an MCP-wrapped tool registers its name in the
   same :class:`ToolRegistry` as ``bash``.

The adapter does not hold a long-lived session. Each call opens a
fresh stdio session via :meth:`MCPClient.session`, dispatches the
remote ``call_tool``, and closes. This is wasteful for servers
whose startup is expensive (nuclei loading templates, for example);
a future milestone may add a per-run session pool, hooked off the
:class:`ToolCallContext` lifecycle. For M1.9 the per-call open
is the simplest contract that keeps the audit shape identical.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import Field

from jinzo.mcp.client import (
    MCPCallError,
    MCPCallResult,
    MCPClient,
    MCPError,
    MCPProtocolError,
    MCPStartupError,
)
from jinzo.tools.base import (
    SandboxProfile,
    ToolDispatchError,
    ToolInput,
    ToolOutput,
    ToolSpec,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jinzo.tools.base import ToolCallContext


# ─── Generic MCP output ─────────────────────────────────────────────


class MCPToolOutput(ToolOutput):
    """Default output model for MCP-routed tools.

    Concrete adapters can subclass this when they want to expose
    structured fields parsed from :attr:`structured`. The required
    fields — ``output_hash``, ``exit_code``, ``duration_ms``,
    ``timed_out`` — come from :class:`ToolOutput` and are bound to
    the wire result's canonical bytes by the adapter.
    """

    text: str = Field(
        default="",
        description=(
            "Concatenated UTF-8 view of every ``text``-typed content "
            "block from the MCP reply, in the server's declared order."
        ),
    )
    structured: Any | None = Field(
        default=None,
        description=(
            "Server's ``structuredContent`` field if it returned one. "
            "``None`` for text-only tools."
        ),
    )
    is_error: bool = Field(
        default=False,
        description=(
            "Mirrors ``CallToolResult.isError``; ``True`` only on "
            "tool-side soft failures the server chose to surface as "
            "an error result rather than a transport-level exception."
        ),
    )


# ─── Adapter ────────────────────────────────────────────────────────


class MCPToolAdapter:
    """Adapt one MCP-server tool to the native :class:`Tool` Protocol.

    The adapter is constructed with a fully-formed :class:`ToolSpec`
    (so the LLM-facing name/description/schema is whatever the operator
    chose — the remote name on the server side may differ) and an
    :class:`MCPClient`. The remote-side tool name is on
    :attr:`remote_name`; the adapter forwards the validated input's
    ``model_dump()`` as the ``arguments`` dict.

    Concrete subclasses (e.g. :class:`~jinzo.mcp.tools.nuclei.NucleiTool`)
    may override :meth:`_to_remote_arguments` to remap field names or
    drop locally-only fields, and :meth:`_build_output` to enrich the
    output model with parsed structured fields. The default
    implementations forward ``model_dump()`` and produce an
    :class:`MCPToolOutput`.
    """

    spec: ClassVar[ToolSpec]

    def __init__(
        self,
        *,
        spec: ToolSpec,
        remote_name: str,
        client: MCPClient,
    ) -> None:
        if not remote_name or not remote_name.strip():
            raise ValueError("remote_name must be a non-empty string")
        # Spec is also a class attribute on subclasses; instances bind
        # the same spec on ``self`` so the registry's
        # ``tool.spec`` lookup works whether the spec was set at the
        # class level or the instance level.
        self.spec = spec  # type: ignore[misc]
        self.remote_name = remote_name
        self.client = client

    # ── Run ──────────────────────────────────────────────────────

    async def run(
        self,
        inp: ToolInput,
        ctx: ToolCallContext,
    ) -> ToolOutput:
        arguments = self._to_remote_arguments(inp)
        started = time.monotonic_ns()

        try:
            async with self.client.session() as session:
                result = await session.call_tool(self.remote_name, arguments)
        except MCPStartupError as exc:
            raise ToolDispatchError(
                f"mcp server {self.client.config.name!r} failed to start: {exc}"
            ) from exc
        except MCPProtocolError as exc:
            raise ToolDispatchError(
                f"mcp call to {self.remote_name!r} failed: {exc}"
            ) from exc
        except MCPCallError as exc:
            raise ToolDispatchError(
                f"mcp tool {self.remote_name!r} reported error: {exc.message}"
            ) from exc
        except MCPError as exc:
            raise ToolDispatchError(
                f"mcp dispatch error for {self.remote_name!r}: {exc}"
            ) from exc

        duration_ms = max(0, (time.monotonic_ns() - started) // 1_000_000)
        ctx.budget.record_tool_call(latency_ms=duration_ms)
        return self._build_output(result, duration_ms=duration_ms)

    # ── Hooks for subclasses ─────────────────────────────────────

    def _to_remote_arguments(self, inp: ToolInput) -> Mapping[str, Any]:
        """Convert the validated Pydantic input into an MCP ``arguments``
        mapping.

        Default: ``model_dump(mode="json", exclude_none=True)``. JSON
        mode keeps tuples as lists and enums as their values, which
        is what every MCP server in the wild expects on the wire.
        Concrete adapters override to remap field names or omit
        local-only fields (e.g. an adapter-side ``timeout_s`` that
        the harness consumes but the server does not understand).
        """
        return inp.model_dump(mode="json", exclude_none=True)

    def _build_output(
        self,
        result: MCPCallResult,
        *,
        duration_ms: int,
    ) -> ToolOutput:
        """Translate the wire :class:`MCPCallResult` into the typed
        output model declared on :attr:`spec.output_model`.

        Default: construct :class:`MCPToolOutput` directly when the
        spec's ``output_model`` accepts the MCP-default fields
        (``text``, ``structured``, ``is_error``); otherwise dispatch
        to :meth:`spec.output_model.model_validate` with the same
        payload so a Pydantic-level error surfaces a misconfigured
        wrapper rather than a runtime ``TypeError``.

        Concrete subclasses override this method to populate their
        own parsed fields from ``result.structured``.
        """
        payload: dict[str, Any] = {
            "output_hash": result.output_hash(),
            "exit_code": 1 if result.is_error else 0,
            "duration_ms": duration_ms,
            "timed_out": False,
            "text": result.text,
            "structured": result.structured,
            "is_error": result.is_error,
        }
        model = self.spec.output_model
        if issubclass(model, MCPToolOutput):
            return model.model_validate(payload)
        # Drop MCP-only fields when the output_model is a plain
        # ToolOutput subclass that doesn't declare them. Subclasses
        # taking that path are expected to override _build_output.
        for key in ("text", "structured", "is_error"):
            payload.pop(key, None)
        return model.model_validate(payload)


# ─── Generic factory ────────────────────────────────────────────────


def make_generic_mcp_tool(
    *,
    name: str,
    description: str,
    input_model: type[ToolInput],
    remote_name: str | None = None,
    client: MCPClient,
    sandbox_profile: SandboxProfile = SandboxProfile.NETWORK_VIA_PROXY,
    output_model: type[ToolOutput] = MCPToolOutput,
) -> MCPToolAdapter:
    """Build a generic :class:`MCPToolAdapter` for a remote tool.

    Convenience used when the remote tool is text-shaped enough that
    :class:`MCPToolOutput` is sufficient — no structured-field parser
    is needed. The default :attr:`sandbox_profile` is
    ``NETWORK_VIA_PROXY`` because MCP-wrapped tools are typically
    network-touching scanners; tools that don't need network
    (filesystem-only servers, parsers) can override.

    The adapter pairs `name` (LLM-facing) with `remote_name` (server-
    side). When `remote_name` is omitted, the same name is used on
    both sides — matches the common case where the operator does not
    rename remote tools.
    """
    spec = ToolSpec(
        name=name,
        description=description,
        input_model=input_model,
        output_model=output_model,
        sandbox_profile=sandbox_profile,
    )
    return MCPToolAdapter(
        spec=spec,
        remote_name=remote_name or name,
        client=client,
    )


__all__ = [
    "MCPToolAdapter",
    "MCPToolOutput",
    "make_generic_mcp_tool",
]
