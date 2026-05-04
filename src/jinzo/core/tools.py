"""Tool registry and dispatch for the agent loop.

Routes tool calls to native Python wrappers (:mod:`jinzo.tools`) or to
MCP-backed tools (:mod:`jinzo.mcp`). Enforces budget accounting,
engagement scope, and the anti-soliloquy hash binding that rejects any
synthetic observation not carrying a sandbox-emitted hash
(tech-stack.md §6).
"""
