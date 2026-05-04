"""Server mode — future FastAPI surface (Phase 6).

Exposes the same operations the CLI invokes (Pydantic-typed
JSON-RPC/HTTP). LiteLLM Proxy in front for virtual keys and per-tenant
budgets; MCP servers via streamable-HTTP; per-tenant audit logs and
evolution archives. Layer C harness sandboxing becomes mandatory in
this mode (tech-stack.md §13; roadmap.md Phase 6).
"""
