"""Unit tests for :mod:`jinzo.mcp.client` (M1.9, ADR 0008).

Covers:

* :class:`MCPServerConfig` validation — extra-forbid, frozen,
  transport='stdio'-only, no NUL bytes in args.
* :class:`MCPCallResult` canonical_bytes / output_hash invariants —
  same input bytes always yield the same hash; structured payload
  contributes; isError flips a single byte.
* :class:`MCPSession` translation against a fake raw session —
  list_tools and call_tool surface the SDK's types as wire-stable
  Jinzo types and translate exceptions.
* :class:`MCPClient.session` opens via the injected factory and
  translates startup failures into :class:`MCPStartupError`.
"""

from __future__ import annotations

import base64
import contextlib
import json
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from jinzo.mcp.client import (
    MCPCallResult,
    MCPClient,
    MCPContentBlock,
    MCPProtocolError,
    MCPServerConfig,
    MCPSession,
    MCPStartupError,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# ─── MCPServerConfig ────────────────────────────────────────────────


def test_server_config_accepts_minimal_payload() -> None:
    cfg = MCPServerConfig(name="nuclei", command="/usr/bin/nuclei-mcp")
    assert cfg.name == "nuclei"
    assert cfg.command == "/usr/bin/nuclei-mcp"
    assert cfg.args == ()
    assert cfg.env == {}
    assert cfg.cwd is None
    assert cfg.transport == "stdio"


def test_server_config_rejects_unknown_transport() -> None:
    with pytest.raises(ValidationError, match="not supported"):
        MCPServerConfig(name="x", command="/bin/true", transport="streamable-http")


def test_server_config_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError):
        MCPServerConfig(  # type: ignore[call-arg]
            name="x", command="/bin/true", smuggled="oops"
        )


def test_server_config_is_frozen() -> None:
    cfg = MCPServerConfig(name="x", command="/bin/true")
    with pytest.raises(ValidationError):
        cfg.command = "/bin/false"


def test_server_config_rejects_nul_in_args() -> None:
    with pytest.raises(ValidationError, match="NUL"):
        MCPServerConfig(name="x", command="/bin/true", args=("a\x00b",))


@pytest.mark.parametrize("bad", ["", "Foo", "with space", "-leading", "trailing-"])
def test_server_config_rejects_bad_name(bad: str) -> None:
    with pytest.raises(ValidationError):
        MCPServerConfig(name=bad, command="/bin/true")


# ─── MCPCallResult ──────────────────────────────────────────────────


def test_call_result_canonical_bytes_is_stable() -> None:
    r1 = MCPCallResult(
        is_error=False,
        content=(MCPContentBlock(kind="text", data=b"hello"),),
    )
    r2 = MCPCallResult(
        is_error=False,
        content=(MCPContentBlock(kind="text", data=b"hello"),),
    )
    assert r1.canonical_bytes() == r2.canonical_bytes()
    assert r1.output_hash() == r2.output_hash()
    assert r1.output_hash().startswith("sha256:")


def test_call_result_text_concatenates_text_blocks_only() -> None:
    r = MCPCallResult(
        is_error=False,
        content=(
            MCPContentBlock(kind="text", data=b"hello "),
            MCPContentBlock(kind="image", data=b"\x89PNG"),
            MCPContentBlock(kind="text", data=b"world"),
        ),
    )
    assert r.text == "hello world"


def test_call_result_canonical_bytes_includes_non_text_blocks() -> None:
    """Non-text blocks contribute to the audit hash even though they
    don't show up in ``.text``. The hash is over *every* block."""
    r_text_only = MCPCallResult(
        is_error=False,
        content=(MCPContentBlock(kind="text", data=b"hello"),),
    )
    r_with_image = MCPCallResult(
        is_error=False,
        content=(
            MCPContentBlock(kind="text", data=b"hello"),
            MCPContentBlock(kind="image", data=b"\x89PNG"),
        ),
    )
    assert r_text_only.output_hash() != r_with_image.output_hash()


def test_call_result_structured_payload_contributes_to_hash() -> None:
    base = MCPCallResult(is_error=False, content=())
    structured = MCPCallResult(is_error=False, content=(), structured={"k": "v"})
    assert base.output_hash() != structured.output_hash()


def test_call_result_structured_canonicalisation_sort_keys() -> None:
    a = MCPCallResult(is_error=False, content=(), structured={"a": 1, "b": 2})
    b = MCPCallResult(is_error=False, content=(), structured={"b": 2, "a": 1})
    # Canonical JSON sort_keys → identical bytes regardless of dict order.
    assert a.canonical_bytes() == b.canonical_bytes()


def test_call_result_is_error_flips_hash() -> None:
    ok = MCPCallResult(
        is_error=False,
        content=(MCPContentBlock(kind="text", data=b"x"),),
    )
    err = MCPCallResult(
        is_error=True,
        content=(MCPContentBlock(kind="text", data=b"x"),),
    )
    assert ok.output_hash() != err.output_hash()


def test_call_result_empty_content_still_hashable() -> None:
    r = MCPCallResult(is_error=False, content=())
    h = r.output_hash()
    assert h.startswith("sha256:")
    assert len(h) == len("sha256:") + 64


# ─── MCPSession against a fake raw session ─────────────────────────


class _FakeTool:
    """Minimal stand-in for ``mcp.types.Tool``."""

    def __init__(
        self,
        *,
        name: str,
        description: str = "",
        input_schema: dict[str, Any] | None = None,
        output_schema: dict[str, Any] | None = None,
    ) -> None:
        self.name = name
        self.description = description
        self.inputSchema = input_schema or {"type": "object"}
        self.outputSchema = output_schema


class _FakeListToolsResult:
    def __init__(self, tools: list[_FakeTool]) -> None:
        self.tools = tools


class _FakeTextContent:
    def __init__(self, text: str) -> None:
        self.type = "text"
        self.text = text


class _FakeImageContent:
    def __init__(self, data: str) -> None:
        self.type = "image"
        self.data = data


class _FakeCallToolResult:
    def __init__(
        self,
        *,
        content: list[Any],
        is_error: bool = False,
        structured: Any = None,
    ) -> None:
        self.content = content
        self.isError = is_error
        self.structuredContent = structured


class _FakeRawSession:
    """Fake :class:`mcp.ClientSession`. Only the surface
    :class:`MCPSession` actually calls is implemented."""

    def __init__(
        self,
        *,
        list_tools_result: _FakeListToolsResult | None = None,
        call_tool_result: _FakeCallToolResult | None = None,
        list_tools_raises: BaseException | None = None,
        call_tool_raises: BaseException | None = None,
    ) -> None:
        self._list = list_tools_result
        self._call = call_tool_result
        self._list_raises = list_tools_raises
        self._call_raises = call_tool_raises
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(self) -> _FakeListToolsResult:
        if self._list_raises is not None:
            raise self._list_raises
        return self._list or _FakeListToolsResult([])

    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> _FakeCallToolResult:
        self.calls.append((name, arguments))
        if self._call_raises is not None:
            raise self._call_raises
        assert self._call is not None
        return self._call


async def test_session_list_tools_translates_remote_descriptors() -> None:
    raw = _FakeRawSession(
        list_tools_result=_FakeListToolsResult(
            [
                _FakeTool(
                    name="nuclei.scan",
                    description="run nuclei",
                    input_schema={"type": "object", "properties": {"x": {"type": "string"}}},
                ),
            ]
        ),
    )
    session = MCPSession(raw)
    tools = await session.list_tools()
    assert len(tools) == 1
    assert tools[0].name == "nuclei.scan"
    assert tools[0].description == "run nuclei"
    assert tools[0].input_schema["properties"]["x"]["type"] == "string"


async def test_session_list_tools_wraps_sdk_exception() -> None:
    raw = _FakeRawSession(list_tools_raises=RuntimeError("transport gone"))
    session = MCPSession(raw)
    with pytest.raises(MCPProtocolError, match="list_tools failed"):
        await session.list_tools()


async def test_session_call_tool_translates_text_and_structured() -> None:
    raw = _FakeRawSession(
        call_tool_result=_FakeCallToolResult(
            content=[_FakeTextContent("hello\n")],
            structured={"findings": []},
            is_error=False,
        ),
    )
    session = MCPSession(raw)
    result = await session.call_tool("nuclei.scan", {"targets": ["lab.local"]})
    assert result.is_error is False
    assert result.text == "hello\n"
    assert result.structured == {"findings": []}
    assert raw.calls == [("nuclei.scan", {"targets": ["lab.local"]})]


async def test_session_call_tool_translates_image_content_via_b64() -> None:
    payload = b"\x89PNG\r\n\x1a\n"
    encoded = base64.b64encode(payload).decode()
    raw = _FakeRawSession(
        call_tool_result=_FakeCallToolResult(
            content=[_FakeImageContent(encoded)],
        ),
    )
    session = MCPSession(raw)
    result = await session.call_tool("img.gen", {})
    assert result.content[0].kind == "image"
    assert result.content[0].data == payload


async def test_session_call_tool_unknown_block_falls_back_to_json() -> None:
    """Anything we don't have first-class support for serialises to
    canonical JSON so the audit hash still binds. Smoke this with a
    bare object that has neither ``type`` nor ``model_dump``."""

    class _Weird:
        # No .type, no .model_dump — exercises the repr() fallback.
        pass

    raw = _FakeRawSession(
        call_tool_result=_FakeCallToolResult(content=[_Weird()]),
    )
    session = MCPSession(raw)
    result = await session.call_tool("x", {})
    assert result.content[0].kind == "raw"
    assert result.content[0].data
    json.loads(result.content[0].data.decode("utf-8"))  # round-trips as JSON


async def test_session_call_tool_wraps_sdk_exception() -> None:
    raw = _FakeRawSession(call_tool_raises=RuntimeError("eof on stdin"))
    session = MCPSession(raw)
    with pytest.raises(MCPProtocolError, match=r"call_tool\('x'\) failed"):
        await session.call_tool("x", {})


# ─── MCPClient.session ──────────────────────────────────────────────


async def test_client_session_yields_through_factory() -> None:
    raw = _FakeRawSession(
        list_tools_result=_FakeListToolsResult([_FakeTool(name="t")]),
    )

    @contextlib.asynccontextmanager
    async def factory(_cfg: MCPServerConfig) -> AsyncIterator[MCPSession]:
        yield MCPSession(raw)

    cfg = MCPServerConfig(name="t", command="/bin/true")
    client = MCPClient(cfg, session_factory=factory)
    async with client.session() as session:
        tools = await session.list_tools()
    assert tools[0].name == "t"


async def test_client_session_translates_factory_failure() -> None:
    @contextlib.asynccontextmanager
    async def factory(
        _cfg: MCPServerConfig,
    ) -> AsyncIterator[MCPSession]:  # pragma: no cover - never yields
        raise RuntimeError("subprocess died")
        yield

    cfg = MCPServerConfig(name="t", command="/bin/false")
    client = MCPClient(cfg, session_factory=factory)
    with pytest.raises(MCPStartupError, match="failed to open"):
        async with client.session():
            pass  # pragma: no cover


async def test_client_session_propagates_mcp_errors_unchanged() -> None:
    """An :class:`MCPError` raised inside the factory should bubble
    out as-is, not get re-wrapped as :class:`MCPStartupError` (which
    would lose the typed error category)."""

    @contextlib.asynccontextmanager
    async def factory(
        _cfg: MCPServerConfig,
    ) -> AsyncIterator[MCPSession]:  # pragma: no cover - never yields
        raise MCPProtocolError("handshake malformed")
        yield

    cfg = MCPServerConfig(name="t", command="/bin/true")
    client = MCPClient(cfg, session_factory=factory)
    with pytest.raises(MCPProtocolError):
        async with client.session():
            pass  # pragma: no cover
