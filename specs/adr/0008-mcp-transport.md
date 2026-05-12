# ADR 0008 — MCP transport for v1: stdio

- **Status:** Accepted
- **Date:** 2026-05-07
- **Phase:** 1 (M1.9)

## Context

`tech-stack.md` §6 splits the tool layer into two:

* **Layer A** — the harness's own native tool wrappers (`bash`,
  `submit_report`).
* **Layer B** — every other tool, reached over the Model Context
  Protocol so the harness does not have to vendor wrappers for the
  long tail of cybersecurity tooling.

M1.9 lands the first MCP-routed tool. Two transport choices are on
the table for the v1 CLI:

| Transport | Pre-1.0 SDK label | Post-1.0 label | Shape |
|---|---|---|---|
| **stdio** | `stdio` | `stdio` | Server is a subprocess; JSON-RPC over its stdin/stdout. |
| **streamable HTTP** | (replaced HTTP+SSE in spec 2025-03-26) | `streamable-http` | Server is a long-lived HTTP service; client speaks JSON-RPC over a streamable POST/GET pair. |

The MCP spec deprecated the old HTTP+SSE transport in favour of
streamable HTTP in March 2025. Streamable HTTP is the right transport
for *server mode* (Phase 6), where a multi-tenant Jinzo deployment
exposes MCP servers as long-lived HTTP services with their own
auth + tenancy. It is the wrong transport for v1 — the local CLI
already has a process model, and adding an HTTP layer in front of a
server that the operator launched seconds ago is pure ceremony.

`risk #11` and the closely related `R-1.C` (MCP SDK churn) tilt the
balance further toward stdio: it is the transport every reference
MCP server in the wild ships with first; HTTP transports are usually
optional and lag. Pinning Jinzo to stdio for v1 means we get to lift
the SDK *minimum* version less often.

## Decision

For Jinzo v1 (`jinzo run` local CLI mode), the only supported MCP
transport is **stdio**.

### What that buys us

- **Reuses the OS process model.** The harness already manages
  sandbox container lifecycles via `asyncio.create_subprocess_exec`
  (sandbox/docker.py). MCP server lifecycle is the same shape: spawn
  a subprocess on session open, pipe JSON-RPC over its stdio, kill
  on cleanup. No HTTP ports, no new auth surface, no extra
  fail-modes when the network is down.
- **Matches the SDK's primary path.** The `mcp` Python package
  exposes `mcp.client.stdio.stdio_client(StdioServerParameters)` as
  the canonical client entry. Streamable HTTP is also there
  (`mcp.client.streamable_http`) but with its own version-skew
  surface; sticking to one transport keeps SDK upgrades cheaper.
- **Engagement-scope continuity.** A stdio server inherits the
  harness's egress-allowlist defaults — no extra firewall rules to
  reason about. Streamable HTTP requires us to allow outbound HTTP
  to the server, which interacts non-trivially with the
  `egress-proxy` policy from M1.1.
- **Local-first by design.** v1's mission is "the local CLI works
  end-to-end." Stdio is the transport that needs zero deployment to
  satisfy that.

### What we explicitly defer

- **Streamable HTTP** lands in **Phase 6** (server mode). Server
  mode is the first time we actually have HTTP infrastructure
  (FastAPI surface, LiteLLM Proxy, multi-tenant auth) where exposing
  MCP servers as HTTP services pays for the additional surface.
- **HTTP+SSE** (the pre-2025-03-26 transport) is **rejected**
  outright. It is deprecated in the MCP spec; standing it up now
  would be a maintenance liability.

### SDK pin

`pyproject.toml` pins the `mcp` SDK to a tight minor range
(`mcp>=1.27,<1.28`). Bumping is one line of code review per release
— deliberate friction, since the SDK changes ABI in a way the
release notes do not always advertise. The bump always re-runs
`tests/unit/test_mcp_client.py` and `tests/unit/test_mcp_adapter.py`
which exercise the import-surface we depend on.

### Wrapper boundary

Everything we use from the SDK lives behind
`src/jinzo/mcp/client.py`. The rest of the codebase imports
`MCPClient`, `MCPServerConfig`, and the typed result models from
that module — never `mcp.client.session.ClientSession` directly. A
future swap of SDK or transport rewrites that file without rippling
into tools, registry, or agent loop. Risk R-1.C's mitigation says
exactly this: *"hide the SDK behind `mcp/client.py` so any rewrite
stays local."*

### Audit shape parity

An MCP-routed tool dispatches through `tools/registry.py` like a
native tool: validator → `Tool.run` → `ToolOutput` with
`output_hash`. The agent loop's `tool.call.request` /
`tool.call.result` audit pair is byte-identical regardless of
transport. The `output_hash` for an MCP call is computed by the
adapter over the canonical bytes of the MCP `CallToolResult.content`
joined in declared order. Replay re-derives the hash from the
recorded blob exactly as it does for `bash`.

The adapter does not get to *generate* synthetic results — if the
SDK's `ClientSession.call_tool` raises, the agent loop sees a
`ToolDispatchError` and the audit chain records a `tool.call.error`
event. The model never sees a tool result that did not come back
through the SDK.

## Consequences

- **One transport, one set of fail-modes.** Subprocess didn't
  start; stdin/stdout pipe broke; server returned a malformed
  response. The matrix is small.
- **`jinzo skill add <path>` writes a stdio config.** The on-disk
  format in `~/.jinzo/skills.toml` is a TOML mapping with
  `command`, `args`, `env`. Adding streamable HTTP later is a new
  table key (`transport = "streamable-http"`) — additive, no
  breaking change.
- **Sandbox boundary unchanged.** The MCP server itself runs as a
  trusted subprocess of the harness — *not* inside the engagement
  sandbox. Tools that the MCP server invokes against engagement
  targets must still go through the engagement sandbox; the server
  is a translator, not a target. This is the same trust model the
  Anthropic reference servers (filesystem, fetch) use.
- **Performance.** stdio adds one process boundary per call —
  measured at <5 ms on a warm subprocess. The session is held open
  for the run, so per-tool-call overhead is JSON-RPC encoding only.
- **Streaming results** are supported by the SDK on stdio; the v1
  adapter consumes them eagerly into a single `MCPCallResult`. A
  future change for tools that legitimately stream (long-running
  scans) is local to `jinzo.mcp.client`.

## Anti-decisions (explicit)

- **Do not** support HTTP+SSE — it is the deprecated transport.
- **Do not** support streamable HTTP in v1 — defer to Phase 6.
- **Do not** bypass `jinzo.mcp.client`. Direct `mcp` SDK imports
  outside that module are a review-blocker.
- **Do not** treat the MCP server as a sandbox. Layer A (the
  engagement sandbox) is where target traffic happens. The MCP
  server runs in the harness's own process tree.
- **Do not** synthesise MCP tool descriptors. The adapter calls
  `list_tools()` on the live session; the typed input/output models
  it pairs with a remote tool come from the `tools/mcp/` module the
  operator (or a future skill) explicitly registered.

## Alternatives considered

- **Streamable HTTP for v1.** Rejected: adds an HTTP layer in front
  of a subprocess that the operator just launched. The threat model
  has more moving parts (port collisions, auth, egress allowlist
  interactions) and the win — multi-tenant servers — does not
  materialise until Phase 6.
- **HTTP+SSE.** Rejected: deprecated in MCP spec 2025-03-26.
- **Drop MCP entirely; require all tools as native wrappers.**
  Rejected: §6's bash-first rationale already concedes that the
  long tail of Kali tooling cannot be vendored. MCP is the
  community-standard escape hatch and Anthropic-blessed.
- **Wrap the SDK so the harness exposes its own RPC.** Rejected:
  reinvents the wheel. The SDK is the standard surface every other
  MCP-aware client (Claude Code, Codex CLI, ...) speaks.

## References

- `specs/tech-stack.md` §6 — layered tool system; MCP for breadth.
- `specs/roadmap.md` Phase 1 — M1.9 deliverables and exit criteria.
- `specs/roadmap.md` risk R-1.C — MCP SDK churn mitigation.
- `specs/adr/0006-tool-wrapper-contract.md` — the four-part contract
  every Jinzo tool satisfies, native or MCP-routed.
- MCP spec 2025-03-26 — streamable HTTP supersedes HTTP+SSE.
- `src/jinzo/mcp/client.py` — single SDK boundary.
- `src/jinzo/mcp/adapter.py` — `MCPToolAdapter`; satisfies the
  `Tool` Protocol so MCP-routed tools dispatch through
  `tools/registry.py` identically.
