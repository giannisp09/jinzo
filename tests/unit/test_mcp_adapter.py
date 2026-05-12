"""Unit tests for :class:`jinzo.mcp.adapter.MCPToolAdapter` (M1.9).

Covers:

* Generic adapter dispatches via :class:`MCPClient`, propagates the
  call result's ``output_hash`` onto the typed
  :class:`MCPToolOutput`, and charges the budget once per call.
* Error translation — startup, protocol, and call-side errors all
  surface as :class:`ToolDispatchError` so the agent loop's existing
  handling path takes over (ADR 0006).
* :func:`make_generic_mcp_tool` produces a registry-ready tool
  whose spec is well-formed (ADR 0006 four-part contract).
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import Field

from jinzo.core.budget import Budget
from jinzo.mcp.adapter import (
    MCPToolAdapter,
    MCPToolOutput,
    make_generic_mcp_tool,
)
from jinzo.mcp.client import (
    MCPCallError,
    MCPCallResult,
    MCPClient,
    MCPContentBlock,
    MCPError,
    MCPProtocolError,
    MCPServerConfig,
    MCPSessionLike,
    MCPStartupError,
)
from jinzo.tools.base import (
    SandboxProfile,
    ToolCallContext,
    ToolDispatchError,
    ToolInput,
    ToolOutput,
    ToolSpec,
)
from jinzo.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# ─── A minimal Pydantic input we can drive ─────────────────────────


class _DemoInput(ToolInput):
    target: str = Field(..., min_length=1)
    flag: bool = False


# ─── Fakes ─────────────────────────────────────────────────────────


class _FakeSession(MCPSessionLike):
    """Records call_tool invocations; returns a configured result."""

    def __init__(
        self,
        result: MCPCallResult,
        *,
        raises: BaseException | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._result = result
        self._raises = raises

    async def list_tools(self) -> tuple[Any, ...]:  # pragma: no cover - unused
        return ()

    async def call_tool(
        self, name: str, arguments: Any
    ) -> MCPCallResult:
        self.calls.append((name, dict(arguments)))
        if self._raises is not None:
            raise self._raises
        return self._result


def _client(
    session: _FakeSession,
    *,
    factory_raises: BaseException | None = None,
) -> MCPClient:
    @contextlib.asynccontextmanager
    async def factory(_cfg: MCPServerConfig) -> AsyncIterator[MCPSessionLike]:
        if factory_raises is not None:
            raise factory_raises
        yield session

    cfg = MCPServerConfig(name="demo", command="/bin/true")
    return MCPClient(cfg, session_factory=factory)


def _ctx(*, budget: Budget | None = None) -> ToolCallContext:
    return ToolCallContext(
        sandbox=None,  # type: ignore[arg-type]  # adapter never touches it
        budget=budget or Budget(),
        audit_step_id=0,
    )


def _spec(*, output_model: type[MCPToolOutput] = MCPToolOutput) -> ToolSpec:
    return ToolSpec(
        name="demo",
        description="demo tool",
        input_model=_DemoInput,
        output_model=output_model,
        sandbox_profile=SandboxProfile.DEFAULT,
    )


# ─── happy path ────────────────────────────────────────────────────


async def test_adapter_dispatches_to_remote_with_validated_args() -> None:
    text = MCPCallResult(
        is_error=False,
        content=(MCPContentBlock(kind="text", data=b"ok"),),
    )
    session = _FakeSession(text)
    adapter = MCPToolAdapter(
        spec=_spec(),
        remote_name="demo.do",
        client=_client(session),
    )

    out = await adapter.run(_DemoInput(target="lab.local"), _ctx())

    assert isinstance(out, MCPToolOutput)
    assert out.output_hash == text.output_hash()
    assert out.text == "ok"
    assert out.is_error is False
    # The wire arguments mirror the validated input — flag default
    # is False, so exclude_none and JSON dump preserve the field.
    assert session.calls == [("demo.do", {"target": "lab.local", "flag": False})]


async def test_adapter_charges_budget_once_per_call() -> None:
    session = _FakeSession(
        MCPCallResult(is_error=False, content=())
    )
    adapter = MCPToolAdapter(
        spec=_spec(),
        remote_name="demo.do",
        client=_client(session),
    )
    budget = Budget()
    await adapter.run(_DemoInput(target="x"), _ctx(budget=budget))
    assert budget.tool_calls == 1


async def test_adapter_marks_is_error_in_exit_code() -> None:
    """When the server returns ``isError=True`` we surface it on the
    output's ``exit_code`` so verifiers and the agent loop see a
    non-zero termination, even though the *transport* succeeded.
    """
    err = MCPCallResult(
        is_error=True,
        content=(MCPContentBlock(kind="text", data=b"failed"),),
    )
    session = _FakeSession(err)
    adapter = MCPToolAdapter(
        spec=_spec(),
        remote_name="demo.do",
        client=_client(session),
    )
    out = await adapter.run(_DemoInput(target="x"), _ctx())
    assert isinstance(out, MCPToolOutput)
    assert out.exit_code == 1
    assert out.is_error is True
    assert out.output_hash == err.output_hash()


# ─── error translation ────────────────────────────────────────────


async def test_adapter_translates_startup_error() -> None:
    session = _FakeSession(MCPCallResult(is_error=False, content=()))
    adapter = MCPToolAdapter(
        spec=_spec(),
        remote_name="demo.do",
        client=_client(
            session,
            factory_raises=MCPStartupError("subprocess refused to launch"),
        ),
    )
    with pytest.raises(ToolDispatchError, match="failed to start"):
        await adapter.run(_DemoInput(target="x"), _ctx())


async def test_adapter_translates_protocol_error() -> None:
    session = _FakeSession(
        MCPCallResult(is_error=False, content=()),
        raises=MCPProtocolError("garbled response"),
    )
    adapter = MCPToolAdapter(
        spec=_spec(),
        remote_name="demo.do",
        client=_client(session),
    )
    with pytest.raises(ToolDispatchError, match=r"mcp call to 'demo\.do'"):
        await adapter.run(_DemoInput(target="x"), _ctx())


async def test_adapter_translates_call_error() -> None:
    """An :class:`MCPCallError` (server-side ``isError=True`` raised
    via the typed exception path) maps to ``ToolDispatchError`` with
    the server's message preserved."""
    session = _FakeSession(
        MCPCallResult(is_error=False, content=()),
        raises=MCPCallError("template not found"),
    )
    adapter = MCPToolAdapter(
        spec=_spec(),
        remote_name="demo.do",
        client=_client(session),
    )
    with pytest.raises(ToolDispatchError, match="reported error: template not found"):
        await adapter.run(_DemoInput(target="x"), _ctx())


async def test_adapter_translates_unknown_mcp_error() -> None:
    """The catch-all :class:`MCPError` branch maps to
    ``ToolDispatchError`` so a future SDK error type still surfaces
    cleanly through the agent loop."""

    class _NovelMCPError(MCPError):
        pass

    session = _FakeSession(
        MCPCallResult(is_error=False, content=()),
        raises=_NovelMCPError("unexpected"),
    )
    adapter = MCPToolAdapter(
        spec=_spec(),
        remote_name="demo.do",
        client=_client(session),
    )
    with pytest.raises(ToolDispatchError, match="dispatch error"):
        await adapter.run(_DemoInput(target="x"), _ctx())


# ─── _build_output fallback for plain ToolOutput subclasses ──────


async def test_adapter_build_output_for_plain_tooloutput_subclass() -> None:
    """When ``spec.output_model`` is a plain :class:`ToolOutput`
    subclass that does *not* extend :class:`MCPToolOutput`, the
    adapter drops MCP-only fields (``text``, ``structured``,
    ``is_error``) before validation so the model still constructs.

    Concrete adapters whose output model takes that shape are
    expected to override ``_build_output`` to populate their parsed
    fields, but the default fallback must not crash."""

    class _PlainOutput(ToolOutput):
        # No extra fields — just the ToolOutput base.
        pass

    spec = ToolSpec(
        name="plain",
        description="plain output",
        input_model=_DemoInput,
        output_model=_PlainOutput,
        sandbox_profile=SandboxProfile.DEFAULT,
    )
    session = _FakeSession(
        MCPCallResult(
            is_error=False,
            content=(MCPContentBlock(kind="text", data=b"x"),),
        )
    )
    adapter = MCPToolAdapter(
        spec=spec,
        remote_name="plain.do",
        client=_client(session),
    )
    out = await adapter.run(_DemoInput(target="x"), _ctx())
    assert isinstance(out, _PlainOutput)
    assert out.output_hash.startswith("sha256:")


# ─── factory + spec well-formedness ────────────────────────────────


def test_make_generic_mcp_tool_produces_well_formed_spec() -> None:
    cfg = MCPServerConfig(name="x", command="/bin/true")
    client = MCPClient(cfg)
    tool = make_generic_mcp_tool(
        name="echo",
        description="echo back",
        input_model=_DemoInput,
        client=client,
    )
    schema = tool.spec.to_llm_schema()
    assert schema["function"]["name"] == "echo"
    assert tool.remote_name == "echo"
    assert tool.spec.input_model is _DemoInput
    assert issubclass(tool.spec.output_model, MCPToolOutput)


def test_adapter_rejects_blank_remote_name() -> None:
    cfg = MCPServerConfig(name="x", command="/bin/true")
    with pytest.raises(ValueError, match="remote_name"):
        MCPToolAdapter(spec=_spec(), remote_name="  ", client=MCPClient(cfg))


# ─── Registry parity (M1.9 done-when) ──────────────────────────────


async def test_mcp_adapter_dispatches_via_native_tool_registry() -> None:
    """The exit criterion for M1.9: an MCP-wrapped tool flows through
    the same :class:`ToolRegistry` lookup + ``tool.spec.input_model``
    validation + ``tool.run`` dispatch path as a native tool. The
    test registers an adapter, simulates the agent loop's three
    dispatch steps, and verifies the output carries the
    sandbox-style ``output_hash`` for the audit chain."""
    session = _FakeSession(
        MCPCallResult(
            is_error=False,
            content=(MCPContentBlock(kind="text", data=b"ok"),),
        )
    )
    adapter = make_generic_mcp_tool(
        name="echo-mcp",
        description="echo over MCP",
        input_model=_DemoInput,
        client=_client(session),
    )

    # 1. Registry resolves the tool by name (same path bash uses).
    registry = ToolRegistry()
    registry.register(adapter)
    assert registry.get("echo-mcp") is adapter
    assert "echo-mcp" in {t["function"]["name"] for t in registry.to_llm_schema()}

    # 2. Validate caller-provided arguments via the registered tool's
    # input model (this is what ``Agent._dispatch_tool_calls`` does).
    raw_args = {"target": "lab.local", "flag": True}
    inp = registry.get("echo-mcp").spec.input_model.model_validate(raw_args)
    assert isinstance(inp, _DemoInput)

    # 3. Dispatch — output_hash is sandbox-style (sha256:<hex>) so the
    # ``tool.call.result`` audit event commits to the same canonical
    # bytes a native tool would.
    out = await registry.get("echo-mcp").run(inp, _ctx())
    assert out.output_hash.startswith("sha256:")
    assert len(out.output_hash) == len("sha256:") + 64
