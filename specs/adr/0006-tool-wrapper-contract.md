# ADR 0006 — Tool wrapper contract

- **Status:** Accepted
- **Date:** 2026-05-05
- **Phase:** 1 (M1.3, refines through M1.5)

## Context

Phase 1 needs a single dispatch path for the harness's tools, whether
those are the default `bash` wrapper, the small set of specialised
wrappers `tech-stack.md` §6 admits (stateful sessions; output the
model can't parse), or MCP-routed tools. Two reasons it matters that
the contract is fixed before the first concrete tool lands:

1. **Audit shape**. Replay (Phase 0) and verifiers (Phase 3) both
   read the audit chain by event type. If two tools produce different
   `tool.call.request`/`tool.call.result` shapes the chain becomes
   parser-specific and replay drifts.
2. **Anti-soliloquy**. The model is allowed to *request* a tool call
   but never to *fabricate* one. The only way to enforce this is for
   every tool's output to commit a sandbox-emitted hash to the audit
   chain that replay can re-check. The contract has to require that
   hash at the type level — making it a convention is one
   well-meaning refactor away from being optional.

CLAUDE.md's hard rules already pin two of the four properties: every
new tool wrapper requires a Pydantic input/output model, and a
Hypothesis fuzz test on the input validator. This ADR makes the
remaining two — sandbox dispatch and anti-soliloquy hashing —
load-bearing.

## Decision

Every Jinzo tool satisfies a four-part contract.

### 1. Pydantic input model — the validator

A class that subclasses `ToolInput` (in `src/jinzo/tools/base.py`).
Two settings are non-negotiable:

| Setting | Reason |
|---|---|
| `extra="forbid"` | An LLM that hallucinates `--very-dangerous` cannot smuggle it through. |
| `frozen=True` | The audit-bound copy of the input cannot drift from the dispatched call. |

`str_strip_whitespace=False` is on by design: payload-shaped fields
sometimes have semantically meaningful boundary spaces (probe
templates, raw HTTP bodies) and stripping silently is a footgun.

A Hypothesis property test on the validator is a CLAUDE.md hard
rule. The minimum invariant — and the one we cover at the base
level — is *only two outcomes*: every input either constructs
successfully (with all fields inside their declared bounds) or
raises `ValidationError`. Any third outcome means Pydantic is
leaking implementation errors to model context.

### 2. Pydantic output model — the parsed result

A class that subclasses `ToolOutput`. Carries three required fields
plus the parsed content:

```python
class ToolOutput(BaseModel):
    output_hash: str           # sha256:<hex>, 64 hex chars
    exit_code: int             # -128..255
    duration_ms: int           # >= 0
    timed_out: bool = False
```

`output_hash` is the **anti-soliloquy binding**. It is computed
inside the sandbox — not by the wrapper, not by the model — over
`stdout || stderr || exit_code`. Replay re-checks the hash against
the recorded blob; a tampered or fabricated observation fails the
chain. The class-level constraint (`pattern=r"^sha256:[0-9a-f]{64}$"`)
means a wrapper that forgets to set it cannot produce a valid
`ToolOutput`.

### 3. `ToolSpec` — the wire metadata

```python
spec = ToolSpec(
    name="bash",
    description="...",
    input_model=BashInput,
    output_model=BashOutput,
    sandbox_profile=SandboxProfile.DEFAULT,
)
```

The triple `(name, input_model, output_model)` is the LLM-facing
contract; `sandbox_profile` is the operator-facing contract. The
profile names a pre-approved capability + network + resource shape
(`SANDBOX_PROFILES` in `tools/base.py`); a tool wrapper may not
synthesise a custom profile inline. Adding a new profile is
deliberately a code change in `tools/base.py`, reviewed alongside
this ADR.

`ToolSpec.to_llm_schema()` renders the OpenAI-style `{"type":
"function", "function": {...}}` envelope LiteLLM expects. Every
provider LiteLLM speaks accepts the same shape; a future swap of
SDK only re-implements this method.

### 4. `Tool` Protocol — the runtime

```python
class Tool(Protocol):
    spec: ClassVar[ToolSpec]
    async def run(self, inp: ToolInput, ctx: ToolCallContext) -> ToolOutput: ...
```

Structural conformance, no inheritance requirement. State (persistent
shell sessions, cached parses) lives on the implementation class.
The `ToolCallContext` carries the sandbox to run in, the budget to
charge, and the trajectory step id for audit binding — tools never
reach into the harness's other state.

`ToolError` (with `ToolValidationError` and `ToolDispatchError`
subclasses) is the structured failure path. The harness audits a
`ToolError` as a recoverable tool-call failure; any other exception
type is a hard fault on the trajectory.

## Consequences

- **Replay can be tool-agnostic.** Every tool emits the same audit
  shape and binds the same kind of hash; replay walks the chain
  without per-tool special-cases.
- **Sub-agent isolation gets a free check.** The registry's
  `subset(allow=…, deny=…)` filters by name; a sub-agent that asks
  for an unauthorised tool fails *before* dispatch — at audit time,
  not at sandbox time.
- **Hypothesis fuzzing is cheap.** The `_ExampleInput` template in
  `tests/unit/test_tools_base.py` is the pattern every M1.4+ tool
  copies; the fuzz invariant ("only two outcomes") is universal.
- **Output hash is a contract, not a convention.** The Pydantic
  pattern means a wrapper that forgets to bind the hash cannot
  return a valid output. Replay regression tests (M1.4+) re-derive
  the hash from the recorded blob and compare.

## Anti-decisions (explicit)

- **Do not** subclass `ToolInput` to relax `extra` or `frozen`. The
  whole contract leans on those settings; relaxing either is the
  beginning of soliloquy attacks.
- **Do not** synthesise `output_hash` outside the sandbox. The
  binding is meaningful precisely because the kernel saw the bytes;
  a wrapper-side hash of the same bytes proves nothing.
- **Do not** add inline custom sandbox profiles. Profiles are
  reviewed and named; the universe of allowed (capability, network,
  resource) shapes is auditable in one file.
- **Do not** bypass the registry. Every dispatch goes through
  `ToolRegistry.get(name)` so name resolution + capability filtering
  + audit shape happen in one place.
- **Do not** treat `ToolError` as a debug primitive. If a tool's
  failure mode is "the model got the input wrong", that's
  `ToolValidationError`. If it's "the sandbox refused to run the
  exec", that's `ToolDispatchError`. Other exception types are
  fatal.

## Alternatives considered

- **`@tool` decorator-style registration** (LangChain pattern). We
  read the shape but rejected it: the decorator hides validation
  behaviour from the call site, and our security story depends on
  validation being explicit on the type.
- **JSON Schema authored by hand**. Rejected — keeping the LLM
  schema and the runtime validator in sync by hand drifts within
  a week. Pydantic's `model_json_schema` is the single source.
- **Inheritance over Protocol** (`class FooTool(BaseTool)`). Rejected
  for the usual reason: it forces a constructor shape on tools
  that have legitimately different lifecycles (one-shot vs
  stateful shell session).
- **Optional `output_hash`**. Rejected: any field that is "usually
  set" becomes "sometimes forgotten" within months. The hash is
  the entire reason replay is meaningful.

## References

- `specs/tech-stack.md` §6 — layered tool system + anti-soliloquy
- `specs/roadmap.md` Phase 1 — M1.3..M1.5 deliverables and exit criteria
- `specs/roadmap.md` risk #3 — meta-agent reward hacking via
  fabricated tool output
- `CLAUDE.md` — Pydantic + Hypothesis hard rules
- `src/jinzo/tools/base.py` — Protocol, Pydantic bases, `ToolSpec`,
  sandbox profiles
- `src/jinzo/tools/registry.py` — name → tool resolution + subset
- `src/jinzo/core/budget.py` — `Budget`, `BudgetExceeded`
- `tests/unit/test_tools_base.py` — Hypothesis template
- `tests/unit/test_tools_registry.py` — subset semantics
