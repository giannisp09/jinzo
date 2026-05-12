"""MCP-routed tool wrappers — one Pydantic-typed adapter per
remote tool the harness ships.

Each wrapper pairs a remote MCP tool name with a Jinzo-side
:class:`~jinzo.tools.base.ToolInput` / :class:`~jinzo.tools.base.ToolOutput`
pair so the LLM-facing schema is locked at adapter construction.
The wrappers compose with :class:`~jinzo.mcp.adapter.MCPToolAdapter`
— concrete tools subclass it when they want to scope-check inputs
or parse structured output, and use it directly otherwise.

M1.9 ships :mod:`.nuclei` as the first MCP-routed tool.
"""

from jinzo.mcp.tools.nuclei import (
    NucleiFinding,
    NucleiInput,
    NucleiOutput,
    NucleiTool,
    make_nuclei_tool,
)

__all__ = [
    "NucleiFinding",
    "NucleiInput",
    "NucleiOutput",
    "NucleiTool",
    "make_nuclei_tool",
]
