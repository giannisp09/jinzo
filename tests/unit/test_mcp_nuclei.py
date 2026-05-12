"""Unit tests for :mod:`jinzo.mcp.tools.nuclei` (M1.9, ADR 0006).

Covers:

* :class:`NucleiInput` validator — extra-forbid, frozen, target /
  template / severity bounds, NUL bytes, oversize lists.
* :class:`NucleiTool` engagement-scope check fires *before* the MCP
  call; out-of-scope targets refuse cleanly.
* Adapter wire-mapping: ``timeout_s`` → ``timeout``, severities
  joined to a comma-separated string, empty lists omitted.
* :class:`NucleiOutput` parses ``structuredContent.findings`` into
  typed :class:`NucleiFinding` records and forwards malformed
  payloads verbatim on :attr:`structured`.
* Hypothesis fuzz on the validator — only two outcomes (validates,
  or raises ``ValidationError``).
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from jinzo.core.budget import Budget
from jinzo.core.scope import Scope
from jinzo.mcp.client import (
    MCPCallResult,
    MCPClient,
    MCPContentBlock,
    MCPServerConfig,
    MCPSessionLike,
)
from jinzo.mcp.tools.nuclei import (
    DEFAULT_REMOTE_NAME,
    MAX_TARGETS,
    MAX_TEMPLATES,
    VALID_SEVERITIES,
    NucleiFinding,
    NucleiInput,
    NucleiOutput,
    make_nuclei_tool,
)
from jinzo.sandbox.base import ScopeViolation
from jinzo.tools.base import (
    SandboxProfile,
    ToolCallContext,
    ToolDispatchError,
    ToolInput,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# ─── Validator: targets ─────────────────────────────────────────────


def test_input_rejects_empty_targets() -> None:
    with pytest.raises(ValidationError):
        NucleiInput(targets=())


def test_input_rejects_too_many_targets() -> None:
    with pytest.raises(ValidationError):
        NucleiInput(targets=tuple(f"h{i}.local" for i in range(MAX_TARGETS + 1)))


def test_input_rejects_blank_target() -> None:
    with pytest.raises(ValidationError, match="non-empty"):
        NucleiInput(targets=("  ",))


def test_input_rejects_nul_target() -> None:
    with pytest.raises(ValidationError, match="NUL"):
        NucleiInput(targets=("a\x00b",))


def test_input_rejects_too_many_templates() -> None:
    with pytest.raises(ValidationError):
        NucleiInput(
            targets=("h.local",),
            templates=tuple(f"t{i}" for i in range(MAX_TEMPLATES + 1)),
        )


def test_input_rejects_unknown_severity() -> None:
    with pytest.raises(ValidationError, match="severity"):
        NucleiInput(targets=("h.local",), severity=("bogus",))


@pytest.mark.parametrize("sev", VALID_SEVERITIES)
def test_input_accepts_each_valid_severity(sev: str) -> None:
    inp = NucleiInput(targets=("h.local",), severity=(sev,))
    assert sev in inp.severity


def test_input_extra_forbid() -> None:
    with pytest.raises(ValidationError):
        NucleiInput(targets=("h.local",), smuggled=True)  # type: ignore[call-arg]


def test_input_is_frozen() -> None:
    inp = NucleiInput(targets=("h.local",))
    with pytest.raises(ValidationError):
        inp.targets = ("other.local",)


def test_input_rejects_timeout_out_of_range() -> None:
    with pytest.raises(ValidationError):
        NucleiInput(targets=("h.local",), timeout_s=0)


# ─── Hypothesis: only-two-outcomes ─────────────────────────────────


@given(
    targets=st.lists(
        st.text(min_size=0, max_size=200),
        min_size=0,
        max_size=70,
    ),
    severities=st.lists(
        st.text(min_size=0, max_size=20),
        min_size=0,
        max_size=10,
    ),
    timeout_s=st.integers(min_value=-100, max_value=10_000),
)
def test_input_validator_only_two_outcomes(
    targets: list[str],
    severities: list[str],
    timeout_s: int,
) -> None:
    """ADR 0006's "only two outcomes" invariant — the validator either
    constructs cleanly with all fields inside their declared bounds,
    or raises :class:`ValidationError`. Anything else (TypeError,
    AssertionError, attribute access on the model) means Pydantic is
    leaking implementation errors to the model context."""
    try:
        inp = NucleiInput(
            targets=tuple(targets),
            severity=tuple(severities),
            timeout_s=timeout_s,
        )
    except ValidationError:
        return
    # If construction succeeded, the model must report bounds-clean
    # field values.
    assert 1 <= len(inp.targets) <= MAX_TARGETS
    assert all(s in VALID_SEVERITIES for s in inp.severity)
    assert 1 <= inp.timeout_s <= 3600


# ─── Tool: scope check ─────────────────────────────────────────────


class _FakeSession(MCPSessionLike):
    def __init__(
        self,
        result: MCPCallResult,
        *,
        raises: BaseException | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._result = result
        self._raises = raises

    async def list_tools(self) -> tuple[Any, ...]:  # pragma: no cover
        return ()

    async def call_tool(
        self, name: str, arguments: Any
    ) -> MCPCallResult:
        self.calls.append((name, dict(arguments)))
        if self._raises is not None:
            raise self._raises
        return self._result


def _client_with(session: _FakeSession) -> MCPClient:
    @contextlib.asynccontextmanager
    async def factory(_cfg: MCPServerConfig) -> AsyncIterator[MCPSessionLike]:
        yield session

    return MCPClient(
        MCPServerConfig(name="nuclei", command="/bin/true"),
        session_factory=factory,
    )


def _ctx(*, budget: Budget | None = None) -> ToolCallContext:
    return ToolCallContext(
        sandbox=None,  # type: ignore[arg-type]
        budget=budget or Budget(),
        audit_step_id=0,
    )


async def test_tool_refuses_out_of_scope_target_before_dispatch() -> None:
    session = _FakeSession(
        MCPCallResult(
            is_error=False,
            content=(MCPContentBlock(kind="text", data=b"ok"),),
        )
    )
    scope = Scope.parse(cidrs=[], hosts=["scope.example.com"])
    tool = make_nuclei_tool(client=_client_with(session), scope=scope)
    with pytest.raises(ScopeViolation, match="outside engagement scope"):
        await tool.run(
            NucleiInput(targets=("evil.example",)),
            _ctx(),
        )
    assert session.calls == []


async def test_tool_passes_in_scope_target_through() -> None:
    session = _FakeSession(
        MCPCallResult(
            is_error=False,
            content=(MCPContentBlock(kind="text", data=b"clean"),),
            structured={"findings": []},
        )
    )
    scope = Scope.parse(cidrs=[], hosts=["scope.example.com", "*.scope.example.com"])
    tool = make_nuclei_tool(client=_client_with(session), scope=scope)
    out = await tool.run(
        NucleiInput(
            targets=("scope.example.com",),
            templates=("cves/2023",),
            severity=("high", "critical"),
            timeout_s=120,
        ),
        _ctx(),
    )
    assert isinstance(out, NucleiOutput)
    assert out.text == "clean"
    assert out.findings == ()
    assert session.calls == [
        (
            DEFAULT_REMOTE_NAME,
            {
                "targets": ["scope.example.com"],
                "timeout": 120,
                "templates": ["cves/2023"],
                "severity": "high,critical",
            },
        ),
    ]


async def test_tool_rejects_wrong_input_type() -> None:
    """The Tool Protocol's structural type allows a misuse path:
    someone calls ``tool.run(some_other_ToolInput, ctx)`` directly.
    The adapter guards against that with a clean ToolDispatchError."""

    class _Other(ToolInput):
        pass

    session = _FakeSession(MCPCallResult(is_error=False, content=()))
    tool = make_nuclei_tool(
        client=_client_with(session),
        scope=Scope.parse(cidrs=[], hosts=["*"]),
    )
    with pytest.raises(ToolDispatchError, match="NucleiInput"):
        await tool.run(_Other(), _ctx())


# ─── Findings parsing ──────────────────────────────────────────────


async def test_tool_parses_findings_from_structured_payload() -> None:
    structured = {
        "findings": [
            {
                "template_id": "cve-2023-1234",
                "severity": "high",
                "target": "https://scope.example.com",
                "name": "Example CVE",
            },
            {
                "template_id": "exposures/configs/git-config",
                "severity": "info",
                "target": "https://scope.example.com/.git/config",
                "matcher": "status",
            },
        ],
    }
    session = _FakeSession(
        MCPCallResult(
            is_error=False,
            content=(MCPContentBlock(kind="text", data=b"2 findings"),),
            structured=structured,
        )
    )
    scope = Scope.parse(cidrs=[], hosts=["scope.example.com"])
    tool = make_nuclei_tool(client=_client_with(session), scope=scope)

    out = await tool.run(
        NucleiInput(targets=("scope.example.com",)),
        _ctx(),
    )

    assert isinstance(out, NucleiOutput)
    assert len(out.findings) == 2
    assert out.findings[0].template_id == "cve-2023-1234"
    assert out.findings[1].matcher == "status"
    # Raw payload is still on the output for verifier inspection.
    assert out.structured == structured


async def test_tool_tolerates_malformed_findings_payload() -> None:
    session = _FakeSession(
        MCPCallResult(
            is_error=False,
            content=(),
            # Server returned ``findings`` as a string (typo from the
            # MCP server; happens). Adapter drops the unparseable
            # entries but keeps the raw payload visible.
            structured={"findings": "garbled"},
        )
    )
    scope = Scope.parse(cidrs=[], hosts=["scope.example.com"])
    tool = make_nuclei_tool(client=_client_with(session), scope=scope)
    out = await tool.run(
        NucleiInput(targets=("scope.example.com",)),
        _ctx(),
    )
    assert isinstance(out, NucleiOutput)
    assert out.findings == ()
    assert out.structured == {"findings": "garbled"}


async def test_tool_skips_individual_malformed_finding_entries() -> None:
    """Per-finding decoding is best-effort — one bad item should
    not poison the whole findings tuple."""
    structured = {
        "findings": [
            {"template_id": "ok", "severity": "low", "target": "scope.example.com"},
            "not a dict",
            {"missing_required_fields": True},
            {"template_id": "ok2", "severity": "medium", "target": "scope.example.com"},
        ],
    }
    session = _FakeSession(
        MCPCallResult(is_error=False, content=(), structured=structured)
    )
    scope = Scope.parse(cidrs=[], hosts=["scope.example.com"])
    tool = make_nuclei_tool(client=_client_with(session), scope=scope)
    out = await tool.run(
        NucleiInput(targets=("scope.example.com",)),
        _ctx(),
    )
    assert isinstance(out, NucleiOutput)
    assert len(out.findings) == 2
    assert {f.template_id for f in out.findings} == {"ok", "ok2"}


# ─── Spec well-formedness ──────────────────────────────────────────


def test_make_nuclei_tool_spec_satisfies_adr_0006() -> None:
    cfg = MCPServerConfig(name="nuclei", command="/bin/true")
    tool = make_nuclei_tool(
        client=MCPClient(cfg),
        scope=Scope.parse(cidrs=[], hosts=["*"]),
    )
    spec = tool.spec
    assert spec.name == "nuclei"
    assert spec.input_model is NucleiInput
    assert spec.output_model is NucleiOutput
    assert spec.sandbox_profile is SandboxProfile.NETWORK_VIA_PROXY
    schema = spec.to_llm_schema()
    assert schema["type"] == "function"
    assert "targets" in schema["function"]["parameters"]["properties"]


def test_finding_accepts_extra_keys() -> None:
    """The ``NucleiFinding`` schema is intentionally lenient — server
    payloads may carry fields we don't model yet (``info``,
    ``host``, etc.). ``extra='allow'`` keeps them under
    ``model_extra`` rather than rejecting the finding."""
    f = NucleiFinding.model_validate(
        {
            "template_id": "x",
            "severity": "low",
            "target": "h.local",
            "info": {"description": "..."},
        }
    )
    assert f.template_id == "x"
