"""Per-run budget accounting + ``BudgetExceeded`` signal.

A :class:`Budget` is the single accountant for one run: every model
turn and every tool call is recorded against its accumulators
(prompt/completion tokens, cost USD, wall-clock, step count, tool
call count, tool wall-clock). When any cap is reached or exceeded the
relevant ``record_*`` method raises :class:`BudgetExceeded`; the
agent loop catches it and finalises the trajectory with
``termination_reason="budget_exceeded"``.

The accountant is deliberately small and synchronous — every call
site already holds the relevant numbers in hand and a global lock
would only matter if budgets were being read mid-flight by a
side-channel. We add async safety only when the harness loop demands
it (Phase 2 sub-agents).

Tech-stack.md §15 enumerates the user-facing limits
(``[agent].max_steps``, ``[agent].max_cost_usd``); roadmap.md
risk #10 motivates the per-axis caps for evolution-mode runs that
can otherwise burn $500+ on meta-agent calls.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Literal

# Axes the agent loop tracks. Adding a new axis is two lines
# (Literal extension + dataclass field) plus a record_* call site.
BudgetAxis = Literal[
    "steps",
    "prompt_tokens",
    "completion_tokens",
    "cost_usd",
    "wall_clock_s",
    "tool_calls",
    "tool_wall_clock_s",
]


class BudgetExceeded(Exception):  # noqa: N818 — event-style name; matches ScopeViolation
    """One budget cap was reached.

    The agent loop catches this between tool/model rounds and
    finalises the trajectory with ``termination_reason=
    "budget_exceeded"``. Carrying the axis + used + limit lets the
    operator (and the trajectory record) report which cap fired
    without parsing the message.
    """

    def __init__(self, axis: BudgetAxis, used: float, limit: float) -> None:
        super().__init__(
            f"budget exceeded on axis={axis!r}: used={used} limit={limit}"
        )
        self.axis: BudgetAxis = axis
        self.used: float = used
        self.limit: float = limit


@dataclass(slots=True)
class Budget:
    """Bounds + accumulators for one run.

    ``None`` on a cap means "unbounded for this axis". The two
    user-facing required caps are ``max_steps`` and ``max_cost_usd``
    (per ``[agent]`` defaults in ``jinzo.toml``); the rest are opt-in
    safety belts for long-running evolution loops.

    Construction is cheap; ``snapshot`` returns a frozen view suitable
    for writing into a trajectory record at finalize time.
    """

    # ── Caps ─────────────────────────────────────────────────────
    max_steps: int = 50
    max_cost_usd: float = 5.00
    max_wall_clock_s: float | None = None
    max_tool_calls: int | None = None
    max_tool_wall_clock_s: float | None = None
    max_prompt_tokens: int | None = None
    max_completion_tokens: int | None = None

    # ── Accumulators ─────────────────────────────────────────────
    steps: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    tool_calls: int = 0
    tool_wall_clock_s: float = 0.0

    # Wall clock is anchored at construction; ``wall_clock_s`` is a
    # property derived from time.monotonic so a paused/resumed loop
    # does not undercount. ``time.monotonic`` is looked up in
    # ``__post_init__`` rather than via ``default_factory`` so test
    # patches of ``time.monotonic`` apply (the factory reference
    # would otherwise be captured at class-definition time).
    _t0: float = field(init=False)

    def __post_init__(self) -> None:
        self._t0 = time.monotonic()

    # ── Bookkeeping ──────────────────────────────────────────────

    @property
    def wall_clock_s(self) -> float:
        return time.monotonic() - self._t0

    def reset_clock(self) -> None:
        """Re-anchor the wall-clock to now. Phase-2 sub-agents that
        live across multiple parent steps need this so their own
        wall-clock cap is independent of the parent's."""
        self._t0 = time.monotonic()

    def step(self) -> None:
        """Begin a new agent turn. Raises if the next step would
        cross the ``max_steps`` ceiling.

        Counts pre-increment: ``max_steps=N`` permits exactly N steps
        total; the (N+1)-th call raises before any state changes."""
        if self.steps >= self.max_steps:
            raise BudgetExceeded("steps", self.steps, self.max_steps)
        self.steps += 1
        self._check_wall_clock()

    def record_model_call(
        self,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float | None,
    ) -> None:
        """Account for one model turn. ``cost_usd=None`` is treated
        as zero (some providers do not surface cost; LiteLLM's
        callback fills it in best-effort)."""
        self.prompt_tokens += max(prompt_tokens, 0)
        self.completion_tokens += max(completion_tokens, 0)
        if cost_usd:
            self.cost_usd += max(cost_usd, 0.0)
        self._check_token_caps()
        self._check_cost_cap()
        self._check_wall_clock()

    def record_tool_call(self, *, latency_ms: int) -> None:
        """Account for one tool call. Latency is taken from the
        sandbox's ``ProcessResult.duration_ms`` so the budget tracks
        actual wall time inside the tool, not Python overhead."""
        self.tool_calls += 1
        self.tool_wall_clock_s += max(latency_ms, 0) / 1000.0
        self._check_tool_caps()
        self._check_wall_clock()

    # ── Snapshot ─────────────────────────────────────────────────

    def snapshot(self) -> BudgetSnapshot:
        """Frozen view used by trajectory finalisation.

        Includes derived ``remaining_*`` values so post-hoc audit
        does not need to re-compute them; the trajectory schema
        (``jinzo.trajectory.v1``) carries them under
        ``budget.snapshot``.
        """
        return BudgetSnapshot(
            steps=self.steps,
            max_steps=self.max_steps,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            cost_usd=self.cost_usd,
            max_cost_usd=self.max_cost_usd,
            wall_clock_s=self.wall_clock_s,
            max_wall_clock_s=self.max_wall_clock_s,
            tool_calls=self.tool_calls,
            max_tool_calls=self.max_tool_calls,
            tool_wall_clock_s=self.tool_wall_clock_s,
            max_tool_wall_clock_s=self.max_tool_wall_clock_s,
            max_prompt_tokens=self.max_prompt_tokens,
            max_completion_tokens=self.max_completion_tokens,
        )

    # ── Internals ────────────────────────────────────────────────

    # Post-record caps fire on *strictly* exceeding the cap, not on
    # reaching it: ``max_cost_usd=1.0`` permits exactly $1.00 and
    # raises on $1.01; ``max_tool_calls=N`` permits N calls and
    # raises on the (N+1)-th. ``step()`` is the exception — it
    # checks pre-increment with ``>=``.

    def _check_wall_clock(self) -> None:
        if self.max_wall_clock_s is None:
            return
        used = self.wall_clock_s
        if used > self.max_wall_clock_s:
            raise BudgetExceeded("wall_clock_s", used, self.max_wall_clock_s)

    def _check_cost_cap(self) -> None:
        if self.cost_usd > self.max_cost_usd:
            raise BudgetExceeded("cost_usd", self.cost_usd, self.max_cost_usd)

    def _check_token_caps(self) -> None:
        if self.max_prompt_tokens is not None and self.prompt_tokens > self.max_prompt_tokens:
            raise BudgetExceeded(
                "prompt_tokens", self.prompt_tokens, self.max_prompt_tokens
            )
        if (
            self.max_completion_tokens is not None
            and self.completion_tokens > self.max_completion_tokens
        ):
            raise BudgetExceeded(
                "completion_tokens",
                self.completion_tokens,
                self.max_completion_tokens,
            )

    def _check_tool_caps(self) -> None:
        if self.max_tool_calls is not None and self.tool_calls > self.max_tool_calls:
            raise BudgetExceeded("tool_calls", self.tool_calls, self.max_tool_calls)
        if (
            self.max_tool_wall_clock_s is not None
            and self.tool_wall_clock_s > self.max_tool_wall_clock_s
        ):
            raise BudgetExceeded(
                "tool_wall_clock_s",
                self.tool_wall_clock_s,
                self.max_tool_wall_clock_s,
            )


@dataclass(frozen=True, slots=True)
class BudgetSnapshot:
    """Immutable view of a :class:`Budget` at one point in time.

    All ``max_*`` fields are echoed for completeness so a downstream
    consumer (trajectory replay, the CLI's run summary) does not need
    access to the live :class:`Budget` to render a useful report.
    """

    steps: int
    max_steps: int
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    max_cost_usd: float
    wall_clock_s: float
    max_wall_clock_s: float | None
    tool_calls: int
    max_tool_calls: int | None
    tool_wall_clock_s: float
    max_tool_wall_clock_s: float | None
    max_prompt_tokens: int | None
    max_completion_tokens: int | None


__all__ = [
    "Budget",
    "BudgetAxis",
    "BudgetExceeded",
    "BudgetSnapshot",
]
