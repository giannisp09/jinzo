"""``submit_report`` — the run-terminating structured-outcome tool (M1.7).

The skill (``recon-broad`` in M1.7, others in later milestones) ends
its turn by calling ``submit_report`` with a typed Pydantic record.
The agent loop:

1. Validates the call's arguments against the tool's input model —
   any malformed report is rejected with a structured error before
   it can land in the trajectory.
2. Runs the tool, which emits an ``output_hash`` over the canonical
   JSON bytes of the report. The audit chain commits to those bytes
   so a tampered ``outcome_details`` is caught on replay.
3. Records the report dict into the trajectory's ``outcome_details``
   under the matching ``outcome_kind``.
4. Terminates the multi-turn loop.

Unlike :class:`~jinzo.tools.bash.BashTool`, this tool is **not
sandbox-bound** — it is a harness-level meta-tool that converts a
validated Pydantic record into an audited terminal observation. It
still satisfies the four-part :class:`~jinzo.tools.base.Tool`
contract (Pydantic input + Pydantic output + sandbox-style hash +
typed dispatch) so the registry, audit shape, and replay re-derivation
treat it identically to every other tool.

See ``specs/adr/0009-multi-turn-agent-loop.md`` for the contract and
``specs/roadmap.md`` §M1.7 for the milestone.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from pydantic import Field

from jinzo.sandbox.docker import compute_output_hash
from jinzo.skills.recon import ReconReport  # noqa: TC001 - Pydantic needs this at runtime
from jinzo.tools.base import (
    SandboxProfile,
    ToolInput,
    ToolOutput,
    ToolSpec,
)

if TYPE_CHECKING:
    from jinzo.tools.base import ToolCallContext


# ─── Constants ──────────────────────────────────────────────────────


RECON_REPORT_KIND = "recon_report"
"""``outcome_kind`` value the agent loop uses when it sees a
:class:`ReconReport` come through ``submit_report``."""


# ─── Pydantic input / output ────────────────────────────────────────


class SubmitReportInput(ToolInput):
    """One submitted run-terminating report.

    The wrapping ``report`` field keeps the JSON-Schema shape the
    model sees uniform — it always emits ``{"report": {...}}`` —
    regardless of which concrete report type the skill ends with.
    M1.7 ships a single shape (:class:`ReconReport`); a Phase-2
    expansion would lift this to a discriminated union without
    breaking the tool's name or wire schema.
    """

    report: ReconReport = Field(
        ...,
        description=(
            "The structured run-terminating report. Must validate "
            "against the active skill's expected report schema."
        ),
    )


class SubmitReportOutput(ToolOutput):
    """Acknowledgement of a successful report submission.

    The :attr:`output_hash` inherited from
    :class:`~jinzo.tools.base.ToolOutput` is the anti-soliloquy
    binding — it commits the audit chain to the canonical JSON bytes
    of the submitted report. ``trace replay --verify`` re-derives it
    from the trajectory's ``outcome_details`` and refuses any drift.
    """

    accepted: bool = Field(
        default=True,
        description="Always ``True`` when the tool returns; failures raise.",
    )
    outcome_kind: str = Field(
        ...,
        description=(
            "Routing tag for the report (e.g. ``recon_report``). The "
            "agent loop copies this onto the trajectory."
        ),
    )


# ─── Tool implementation ────────────────────────────────────────────


class SubmitReportTool:
    """Run-terminating structured-outcome tool.

    Stateless — one instance is reusable across runs. The tool does
    *not* itself write to the trajectory; it returns the validated
    record (via the typed input passed back through the
    :class:`ToolCallContext`'s ``last_report`` slot) and lets the
    agent loop persist it. That keeps the audit shape uniform: every
    tool returns a typed output, the loop is the place where outcomes
    are recorded.
    """

    spec: ClassVar[ToolSpec] = ToolSpec(
        name="submit_report",
        description=(
            "Submit the run's final structured report and end the agent "
            "loop. Pass the typed report under ``report``. The harness "
            "validates it, commits its canonical JSON to the audit "
            "chain, records it into the trajectory's outcome_details, "
            "and terminates the loop. Call this once, when you are "
            "confident the report is complete; further tool calls after "
            "this one are not dispatched."
        ),
        input_model=SubmitReportInput,
        output_model=SubmitReportOutput,
        sandbox_profile=SandboxProfile.DEFAULT,
    )

    async def run(
        self,
        inp: SubmitReportInput,
        ctx: ToolCallContext,  # noqa: ARG002 - kept for protocol uniformity
    ) -> SubmitReportOutput:
        canonical = inp.report.model_dump_json().encode("utf-8")
        return SubmitReportOutput(
            output_hash=compute_output_hash(canonical, b"", 0),
            exit_code=0,
            duration_ms=0,
            timed_out=False,
            accepted=True,
            outcome_kind=RECON_REPORT_KIND,
        )


__all__ = [
    "RECON_REPORT_KIND",
    "SubmitReportInput",
    "SubmitReportOutput",
    "SubmitReportTool",
]
