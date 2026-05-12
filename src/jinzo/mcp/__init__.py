"""MCP integration — Layer B of the tool system.

Uses the official ``mcp`` Python SDK. Transport: **stdio** for v1
(ADR 0008); streamable HTTP is deferred to Phase 6 server mode.

Public surface:

* :class:`MCPClient`, :class:`MCPServerConfig` — open a session
  against a configured server.
* :class:`MCPSession` / :class:`MCPSessionLike` — typed view onto a
  live session (list_tools, call_tool).
* :class:`MCPCallResult`, :class:`MCPRemoteTool`,
  :class:`MCPContentBlock` — wire-stable result types, used by
  :mod:`jinzo.mcp.adapter` to satisfy ADR 0006's anti-soliloquy
  hash binding.
"""

from jinzo.mcp.client import (
    MCPCallError,
    MCPCallResult,
    MCPClient,
    MCPContentBlock,
    MCPError,
    MCPProtocolError,
    MCPRemoteTool,
    MCPServerConfig,
    MCPSession,
    MCPSessionLike,
    MCPStartupError,
    SessionFactory,
)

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
