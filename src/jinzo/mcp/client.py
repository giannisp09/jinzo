"""MCP client — single SDK boundary for the harness (M1.9, ADR 0008).

The agent loop, tool registry, and adapter never import from the
``mcp`` SDK directly. Everything below is the *only* place in the
codebase that knows about :class:`mcp.ClientSession`,
:func:`mcp.client.stdio.stdio_client`, or the SDK's wire types. A
future swap of SDK or transport rewrites this module without
rippling into the rest of the harness — risk R-1.C's mitigation
("hide the SDK behind ``mcp/client.py`` so any rewrite stays local")
is enforced by code, not by convention.

Three public surfaces:

* :class:`MCPServerConfig` — typed, frozen description of a server
  the harness can spawn.
* :class:`MCPClient` — async context manager that spawns the server
  via stdio, hands back an :class:`MCPSession`.
* :class:`MCPSession` — typed view onto an active session: list the
  remote tools, call one, get a typed :class:`MCPCallResult` back
  whose canonical bytes feed the anti-soliloquy ``output_hash``
  (ADR 0006).

The session factory is injectable so unit tests do not need to
spawn a real subprocess: pass ``session_factory=fake`` and the
client yields whatever the fake returns. The default factory uses
:func:`mcp.client.stdio.stdio_client` + :class:`mcp.ClientSession`,
which is the only SDK call site Jinzo has.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

# ─── Errors ─────────────────────────────────────────────────────────


class MCPError(Exception):
    """Base class for MCP transport / protocol failures.

    Distinct from :class:`jinzo.tools.base.ToolError` because the
    adapter (``jinzo.mcp.adapter``) is the place where MCP failures
    get translated into the tool-layer error taxonomy. Lower in the
    stack we keep MCP errors typed so the adapter can choose."""


class MCPStartupError(MCPError):
    """The MCP server subprocess failed to start, or the SDK refused
    to open a session against it (bad command, missing executable,
    handshake timeout)."""


class MCPProtocolError(MCPError):
    """The server returned a malformed message, or the SDK raised
    during a call. The remote may still be alive — the adapter
    decides whether to surface this as a recoverable
    :class:`ToolDispatchError` or a hard fault."""


class MCPCallError(MCPError):
    """A call_tool reply carried ``isError=True``. The error text is
    on :attr:`message`; the original content blocks (often the
    server's stderr-style explanation) are on :attr:`content`."""

    def __init__(
        self,
        message: str,
        *,
        content: tuple[MCPContentBlock, ...] = (),
    ) -> None:
        super().__init__(message)
        self.message = message
        self.content = content


# ─── Server config ──────────────────────────────────────────────────


class MCPServerConfig(BaseModel):
    """Spawn-spec for one stdio MCP server.

    The on-disk shape (``~/.jinzo/skills.toml``) is a TOML mapping
    that round-trips to this model — see
    :func:`jinzo.mcp.skills_config.load_skills_config`. ``transport``
    is fixed to ``"stdio"`` for v1 (ADR 0008); the field exists so a
    future Phase-6 streamable-HTTP path is an additive change rather
    than a breaking schema bump.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        populate_by_name=True,
    )

    name: str = Field(
        ...,
        min_length=1,
        max_length=64,
        pattern=r"^[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?$",
        description="Server identifier — lowercase letters, digits, "
        "hyphens, or underscores.",
    )
    command: str = Field(
        ...,
        min_length=1,
        description="Executable to spawn (looked up on PATH).",
    )
    args: tuple[str, ...] = Field(
        default=(),
        description="Positional arguments handed to the executable.",
    )
    env: Mapping[str, str] = Field(
        default_factory=dict,
        description=(
            "Environment overlay merged on top of the SDK's "
            "minimal default environment. Useful for API tokens "
            "the server needs."
        ),
    )
    cwd: str | None = Field(
        default=None,
        description="Working directory for the server; default is "
        "the harness's cwd.",
    )
    transport: str = Field(
        default="stdio",
        description="Transport. v1 only supports stdio (ADR 0008).",
    )

    @field_validator("transport")
    @classmethod
    def _only_stdio(cls, v: str) -> str:
        if v != "stdio":
            raise ValueError(
                f"transport={v!r} not supported in v1; only 'stdio' "
                "(ADR 0008 defers streamable-http to Phase 6)"
            )
        return v

    @field_validator("args")
    @classmethod
    def _no_nul_in_args(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        for i, a in enumerate(v):
            if "\x00" in a:
                raise ValueError(f"args[{i}] contains a NUL byte")
        return v


# ─── Wire-result types ──────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class MCPContentBlock:
    """One block of a tool result.

    The SDK speaks a discriminated union (``TextContent`` |
    ``ImageContent`` | ``AudioContent`` | ``ResourceLink`` |
    ``EmbeddedResource``); the adapter only ever needs ``kind`` and
    a byte-faithful ``data`` representation. We canonicalise to
    those two so :meth:`MCPCallResult.canonical_bytes` is stable
    across SDK type-tweaks.
    """

    kind: str
    """``text``, ``image``, ``audio``, ``resource_link``, ``resource``."""
    data: bytes
    """Bytes that contributed to the audit hash. For text content
    this is the UTF-8-encoded string; for binary content it is the
    raw bytes; for links/resources it is the canonical JSON of the
    block (so the link itself is hashed, not the dereferenced
    content)."""


@dataclass(frozen=True, slots=True)
class MCPCallResult:
    """Typed view of a ``CallToolResult`` from the server.

    The adapter reads :attr:`text` for the model-facing payload, and
    :attr:`canonical_bytes` for the audit hash. ``structured`` is
    the server's ``structuredContent`` field if it returned one —
    used by tools whose schema declares structured output (e.g. a
    JSON-typed nuclei finding list).
    """

    is_error: bool
    content: tuple[MCPContentBlock, ...]
    structured: Any | None = None
    """Server-side ``structuredContent`` if present. ``None`` for
    text-only tools."""

    @property
    def text(self) -> str:
        """Concatenated UTF-8 view of every text block, in declared
        order. Non-text blocks are skipped — their bytes are still
        committed to :attr:`canonical_bytes`."""
        parts: list[str] = []
        for block in self.content:
            if block.kind == "text":
                parts.append(block.data.decode("utf-8", errors="replace"))
        return "".join(parts)

    def canonical_bytes(self) -> bytes:
        """Bytes the adapter feeds to the audit hash.

        Format: ``<kind1>\\n<len1>\\n<bytes1>\\n<kind2>...`` with
        kinds and lengths as ASCII. The format is content-addressed
        — change it and the on-disk audit hashes for previously
        recorded MCP calls become un-replayable, so it is part of
        the wire contract.

        ``structured`` content, if any, is appended after the blocks
        as ``structured\\n<canonical_json_len>\\n<canonical_json_bytes>``
        with sorted keys so the same dict yields the same bytes
        across runs. ``isError`` is the final byte (``0`` or ``1``).
        """
        chunks: list[bytes] = []
        for block in self.content:
            chunks.append(block.kind.encode("ascii"))
            chunks.append(b"\n")
            chunks.append(str(len(block.data)).encode("ascii"))
            chunks.append(b"\n")
            chunks.append(block.data)
            chunks.append(b"\n")
        if self.structured is not None:
            payload = json.dumps(
                self.structured,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
            chunks.append(b"structured\n")
            chunks.append(str(len(payload)).encode("ascii"))
            chunks.append(b"\n")
            chunks.append(payload)
            chunks.append(b"\n")
        chunks.append(b"isError=1" if self.is_error else b"isError=0")
        return b"".join(chunks)

    def output_hash(self) -> str:
        """Anti-soliloquy hash binding (ADR 0006).

        Returns ``sha256:<hex>`` over :meth:`canonical_bytes`. The
        adapter copies this onto its :class:`ToolOutput` so the
        agent loop's ``tool.call.result`` audit event commits to
        the same bytes the model saw."""
        return f"sha256:{hashlib.sha256(self.canonical_bytes()).hexdigest()}"


@dataclass(frozen=True, slots=True)
class MCPRemoteTool:
    """A remote tool descriptor — what ``list_tools`` returns.

    Carries the JSON Schema the server declares; the adapter pairs
    it with a Pydantic input model so the LLM-facing schema and the
    runtime validator stay in sync."""

    name: str
    description: str
    input_schema: Mapping[str, Any]
    output_schema: Mapping[str, Any] | None = None


# ─── Session protocol + facade ──────────────────────────────────────


class MCPSessionLike:
    """The narrow protocol the adapter uses against a live session.

    Defined as a class (not :class:`Protocol`) so unit tests can
    construct fakes via ``isinstance``-friendly subclassing without
    paying for the runtime-protocol cost.

    The real implementation in :class:`MCPSession` wraps a
    :class:`mcp.ClientSession`; tests substitute a :class:`FakeSession`.
    """

    async def list_tools(self) -> tuple[MCPRemoteTool, ...]:
        raise NotImplementedError

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any],
    ) -> MCPCallResult:
        raise NotImplementedError


class MCPSession(MCPSessionLike):
    """Adapter around an open :class:`mcp.ClientSession`.

    Created by :meth:`MCPClient.session`. Translates SDK types into
    Jinzo's wire-stable ones so nothing else in the codebase
    imports from ``mcp.types``.
    """

    def __init__(self, raw: Any) -> None:
        self._raw = raw

    async def list_tools(self) -> tuple[MCPRemoteTool, ...]:
        try:
            result = await self._raw.list_tools()
        except Exception as exc:
            raise MCPProtocolError(f"list_tools failed: {exc}") from exc
        return tuple(_translate_tool(t) for t in result.tools)

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any],
    ) -> MCPCallResult:
        try:
            result = await self._raw.call_tool(name, dict(arguments))
        except Exception as exc:
            raise MCPProtocolError(
                f"call_tool({name!r}) failed: {exc}"
            ) from exc
        return _translate_call_result(result)


# ─── Client ─────────────────────────────────────────────────────────


SessionFactory = Callable[
    [MCPServerConfig], "contextlib.AbstractAsyncContextManager[MCPSessionLike]"
]
"""Factory shape for opening a session.

The default is :func:`_default_session_factory` (stdio + SDK
:class:`ClientSession`). Tests inject a fake to avoid spawning real
subprocesses."""


class MCPClient:
    """Per-server client; opens one session at a time.

    Usage::

        client = MCPClient(server_config)
        async with client.session() as session:
            tools = await session.list_tools()
            result = await session.call_tool("nuclei.scan", {...})

    A new session per ``async with`` block is the right shape for
    the v1 CLI: agent runs are short-lived and we want the server
    process to be torn down with the run. The Phase-6 server-mode
    rewrite (streamable HTTP) will keep the same surface and amortise
    server processes across runs.
    """

    def __init__(
        self,
        config: MCPServerConfig,
        *,
        session_factory: SessionFactory | None = None,
    ) -> None:
        self.config = config
        self._factory: SessionFactory = (
            session_factory
            if session_factory is not None
            else _default_session_factory
        )

    @contextlib.asynccontextmanager
    async def session(self) -> AsyncIterator[MCPSessionLike]:
        """Open a session against the configured server, yield, close.

        Translates SDK exceptions on startup into
        :class:`MCPStartupError`; the adapter can then audit a clean
        ``tool.call.error`` event with ``reason="mcp_startup"``."""
        try:
            async with self._factory(self.config) as session:
                yield session
        except MCPError:
            raise
        except Exception as exc:
            raise MCPStartupError(
                f"failed to open MCP session for {self.config.name!r}: {exc}"
            ) from exc


# ─── Default (real) session factory ─────────────────────────────────


@contextlib.asynccontextmanager
async def _default_session_factory(
    config: MCPServerConfig,
) -> AsyncIterator[MCPSessionLike]:
    """Open a real stdio session against the configured server.

    Imports of ``mcp`` are localised here so the rest of Jinzo can
    be imported on a host without the SDK installed (handy for
    sub-environments that ship only a parser of the trajectory
    format)."""
    # Local import keeps the module-level import surface free of
    # ``mcp`` so static analyses on the trajectory-only profile
    # don't drag the SDK in.
    from mcp import ClientSession  # noqa: PLC0415
    from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: PLC0415

    params = StdioServerParameters(
        command=config.command,
        args=list(config.args),
        env=dict(config.env) if config.env else None,
        cwd=config.cwd,
    )
    async with (
        stdio_client(params) as (read_stream, write_stream),
        ClientSession(read_stream, write_stream) as raw,
    ):
        await raw.initialize()
        yield MCPSession(raw)


# ─── SDK type translation ───────────────────────────────────────────


def _translate_tool(t: Any) -> MCPRemoteTool:
    """Translate ``mcp.types.Tool`` → :class:`MCPRemoteTool`."""
    return MCPRemoteTool(
        name=t.name,
        description=t.description or "",
        input_schema=dict(t.inputSchema or {}),
        output_schema=dict(t.outputSchema) if t.outputSchema else None,
    )


def _translate_call_result(r: Any) -> MCPCallResult:
    """Translate ``mcp.types.CallToolResult`` → :class:`MCPCallResult`.

    Content blocks are normalised to (kind, bytes) so the audit
    hash is independent of SDK class identity. Unknown block types
    fall back to a JSON encoding of the block, keyed by ``kind="raw"``.
    """
    blocks: list[MCPContentBlock] = []
    for c in r.content or ():
        kind = getattr(c, "type", None)
        if kind == "text":
            blocks.append(
                MCPContentBlock(
                    kind="text",
                    data=(c.text or "").encode("utf-8"),
                )
            )
            continue
        if kind == "image":
            blocks.append(
                MCPContentBlock(
                    kind="image",
                    data=_b64_to_bytes(getattr(c, "data", "")),
                )
            )
            continue
        if kind == "audio":
            blocks.append(
                MCPContentBlock(
                    kind="audio",
                    data=_b64_to_bytes(getattr(c, "data", "")),
                )
            )
            continue
        # ResourceLink, EmbeddedResource, anything else: serialise to
        # canonical JSON. The audit binding still holds — replay
        # rebuilds the exact bytes from the recorded blob.
        try:
            payload = c.model_dump_json(by_alias=True)
        except AttributeError:
            payload = json.dumps(_to_jsonable(c), sort_keys=True)
        blocks.append(
            MCPContentBlock(
                kind=kind or "raw",
                data=payload.encode("utf-8"),
            )
        )
    return MCPCallResult(
        is_error=bool(getattr(r, "isError", False)),
        content=tuple(blocks),
        structured=getattr(r, "structuredContent", None),
    )


def _b64_to_bytes(s: str) -> bytes:
    """Decode a base64 string to bytes; tolerate empty input."""
    import base64  # noqa: PLC0415

    if not s:
        return b""
    try:
        return base64.b64decode(s, validate=True)
    except (ValueError, TypeError):
        # Some servers emit padding-incorrect base64; fall back to the
        # bytes of the encoded form so the audit chain still binds.
        return s.encode("utf-8")


def _to_jsonable(obj: Any) -> Any:
    """Best-effort serialisation for non-Pydantic SDK content blocks."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump(by_alias=True)
    if isinstance(obj, dict):
        return {k: _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(x) for x in obj]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return repr(obj)


__all__ = [
    "MCPCallError",
    "MCPCallResult",
    "MCPClient",
    "MCPContentBlock",
    "MCPError",
    "MCPProtocolError",
    "MCPRemoteTool",
    "MCPServerConfig",
    "MCPSession",
    "MCPSessionLike",
    "MCPStartupError",
    "SessionFactory",
]
