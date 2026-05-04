"""MCP client — connects to MCP servers over stdio or streamable HTTP.

Wraps the official ``mcp`` Python SDK so MCP-exposed tools route
through the same agent loop and audit chain as native Python wrappers
(tech-stack.md §6).
"""
