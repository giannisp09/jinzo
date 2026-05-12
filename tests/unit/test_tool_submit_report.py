"""Tests for :mod:`jinzo.tools.submit_report` — input validation, output
hash binding, and Hypothesis fuzz on the validator (CLAUDE.md hard rule)."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from jinzo.core.budget import Budget
from jinzo.skills.recon import ReconReport
from jinzo.tools.base import ToolCallContext
from jinzo.tools.submit_report import (
    RECON_REPORT_KIND,
    SubmitReportInput,
    SubmitReportOutput,
    SubmitReportTool,
)

if TYPE_CHECKING:
    from jinzo.sandbox.base import Sandbox

pytestmark = pytest.mark.asyncio


# ─── Validator ────────────────────────────────────────────────────


def test_input_accepts_minimal_report() -> None:
    inp = SubmitReportInput(report=ReconReport(target_scope=("lab.local",)))
    assert inp.report.target_scope == ("lab.local",)


def test_input_rejects_missing_target_scope() -> None:
    with pytest.raises(ValidationError):
        SubmitReportInput.model_validate({"report": {"target_scope": []}})


def test_input_rejects_extra_top_level() -> None:
    with pytest.raises(ValidationError, match="extra"):
        SubmitReportInput.model_validate(
            {"report": {"target_scope": ["x"]}, "rogue": True}
        )


def test_input_is_frozen() -> None:
    inp = SubmitReportInput(report=ReconReport(target_scope=("lab.local",)))
    with pytest.raises(ValidationError):
        inp.report = ReconReport(target_scope=("other",))  # type: ignore[misc]


# ─── Hypothesis fuzz on validator ─────────────────────────────────


@given(
    target=st.lists(
        st.text(alphabet=st.characters(blacklist_categories=("Cs",)), min_size=1, max_size=64),
        min_size=1,
        max_size=4,
    ),
    notes=st.text(max_size=512),
)
@settings(max_examples=80, suppress_health_check=[HealthCheck.too_slow], deadline=None)
def test_input_validator_property_holds(target: list[str], notes: str) -> None:
    """Property: any ``ReconReport`` with a non-empty target_scope and
    no oversized fields validates to a ``SubmitReportInput`` whose
    ``report.target_scope`` is the same tuple."""
    inp = SubmitReportInput.model_validate(
        {"report": {"target_scope": target, "notes": notes}}
    )
    assert inp.report.target_scope == tuple(target)
    assert inp.report.notes == notes


# ─── Tool execution ───────────────────────────────────────────────


class _NullSandbox:
    """Sandbox stub — the tool never calls into it, so the methods
    that the protocol promises raise if exercised."""

    backend = "docker"
    spec = None  # type: ignore[assignment]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def exec(self, *_args: object, **_kw: object) -> None:
        raise RuntimeError("submit_report must not call sandbox.exec")


@pytest.fixture
def sandbox() -> Sandbox:
    return _NullSandbox()  # type: ignore[return-value]


@pytest.fixture
def ctx(sandbox: Sandbox) -> ToolCallContext:
    return ToolCallContext(sandbox=sandbox, budget=Budget(), audit_step_id=0)


async def test_submit_report_returns_acknowledgement(ctx: ToolCallContext) -> None:
    tool = SubmitReportTool()
    inp = SubmitReportInput(report=ReconReport(target_scope=("lab.local",)))
    out = await tool.run(inp, ctx)
    assert isinstance(out, SubmitReportOutput)
    assert out.accepted is True
    assert out.outcome_kind == RECON_REPORT_KIND
    assert out.exit_code == 0
    assert out.timed_out is False


async def test_output_hash_binds_to_canonical_report_bytes(
    ctx: ToolCallContext,
) -> None:
    """Anti-soliloquy: replay re-derives the hash from the recorded
    report JSON. Two equal reports MUST produce the same hash."""
    report = ReconReport(target_scope=("lab.local",), notes="r1")
    inp = SubmitReportInput(report=report)
    out = await SubmitReportTool().run(inp, ctx)

    expected_bytes = report.model_dump_json().encode("utf-8")
    h = hashlib.sha256()
    h.update(expected_bytes)
    h.update(b"")  # stderr
    h.update(b"0")  # exit_code
    assert out.output_hash == "sha256:" + h.hexdigest()


async def test_distinct_reports_produce_distinct_hashes(
    ctx: ToolCallContext,
) -> None:
    a = SubmitReportInput(report=ReconReport(target_scope=("a.lab",)))
    b = SubmitReportInput(report=ReconReport(target_scope=("b.lab",)))
    out_a = await SubmitReportTool().run(a, ctx)
    out_b = await SubmitReportTool().run(b, ctx)
    assert out_a.output_hash != out_b.output_hash


# ─── ToolSpec ─────────────────────────────────────────────────────


def test_tool_spec_renders_llm_schema() -> None:
    schema = SubmitReportTool.spec.to_llm_schema()
    assert schema["type"] == "function"
    assert schema["function"]["name"] == "submit_report"
    # ``report`` is required and references the nested ReconReport
    # schema (through $defs or inline) — either is acceptable.
    params = schema["function"]["parameters"]
    assert "report" in params["properties"]
