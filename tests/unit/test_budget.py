"""Unit tests for :mod:`jinzo.core.budget`.

The budget is a small synchronous accountant; we test:

* per-axis exceedance fires :class:`BudgetExceeded` with the right
  payload (axis, used, limit);
* recording model + tool calls accumulates correctly;
* ``snapshot`` is a frozen view that survives further mutation;
* the wall-clock cap fires lazily off ``time.monotonic`` so a paused
  loop does not undercount;
* property-based fuzzing (Hypothesis) on token/cost recording cannot
  produce a state that violates the snapshot invariants.
"""

from __future__ import annotations

import contextlib
import dataclasses
import math
import time

import pytest
from hypothesis import given
from hypothesis import strategies as st

from jinzo.core.budget import Budget, BudgetExceeded, BudgetSnapshot

# ─── Construction + step semantics ──────────────────────────────


def test_default_budget_matches_jinzo_toml_defaults() -> None:
    b = Budget()
    assert b.max_steps == 50
    assert b.max_cost_usd == 5.00
    assert b.steps == 0
    assert b.tool_calls == 0


def test_step_increments_and_caps() -> None:
    b = Budget(max_steps=2)
    b.step()
    b.step()
    assert b.steps == 2
    with pytest.raises(BudgetExceeded) as excinfo:
        b.step()
    assert excinfo.value.axis == "steps"
    assert excinfo.value.used == 2
    assert excinfo.value.limit == 2


# ─── record_model_call ──────────────────────────────────────────


def test_record_model_call_accumulates_tokens_and_cost() -> None:
    b = Budget(max_cost_usd=10.0)
    b.record_model_call(prompt_tokens=100, completion_tokens=50, cost_usd=0.25)
    b.record_model_call(prompt_tokens=200, completion_tokens=80, cost_usd=0.40)
    assert b.prompt_tokens == 300
    assert b.completion_tokens == 130
    assert math.isclose(b.cost_usd, 0.65, rel_tol=1e-9)


def test_record_model_call_handles_none_cost() -> None:
    b = Budget()
    b.record_model_call(prompt_tokens=10, completion_tokens=10, cost_usd=None)
    assert b.cost_usd == 0.0


def test_record_model_call_clamps_negative_inputs() -> None:
    """LiteLLM occasionally surfaces ``-1`` for unknown token counts;
    the accountant must treat them as zero rather than letting the
    accumulator drift below zero."""
    b = Budget()
    b.record_model_call(prompt_tokens=-5, completion_tokens=-3, cost_usd=-0.01)
    assert b.prompt_tokens == 0
    assert b.completion_tokens == 0
    assert b.cost_usd == 0.0


def test_cost_cap_at_limit_does_not_fire() -> None:
    """Spending *exactly* the configured cap is allowed; the cap is
    a maximum the operator approved up front."""
    b = Budget(max_cost_usd=1.0)
    b.record_model_call(prompt_tokens=0, completion_tokens=0, cost_usd=1.0)
    assert b.cost_usd == 1.0


def test_cost_cap_fires_with_axis_payload() -> None:
    b = Budget(max_cost_usd=1.0)
    with pytest.raises(BudgetExceeded) as excinfo:
        b.record_model_call(prompt_tokens=0, completion_tokens=0, cost_usd=1.5)
    assert excinfo.value.axis == "cost_usd"
    assert excinfo.value.used >= 1.5
    assert excinfo.value.limit == 1.0


def test_token_caps_optional_and_enforced_when_set() -> None:
    b = Budget(max_prompt_tokens=100, max_completion_tokens=100)
    b.record_model_call(prompt_tokens=60, completion_tokens=10, cost_usd=0.0)
    with pytest.raises(BudgetExceeded) as excinfo:
        b.record_model_call(prompt_tokens=50, completion_tokens=10, cost_usd=0.0)
    assert excinfo.value.axis == "prompt_tokens"


# ─── record_tool_call ───────────────────────────────────────────


def test_record_tool_call_accumulates_count_and_wall_clock() -> None:
    b = Budget()
    b.record_tool_call(latency_ms=300)
    b.record_tool_call(latency_ms=700)
    assert b.tool_calls == 2
    assert math.isclose(b.tool_wall_clock_s, 1.0, rel_tol=1e-9)


def test_tool_calls_cap_fires() -> None:
    b = Budget(max_tool_calls=1)
    b.record_tool_call(latency_ms=10)
    with pytest.raises(BudgetExceeded) as excinfo:
        b.record_tool_call(latency_ms=10)
    assert excinfo.value.axis == "tool_calls"


def test_tool_wall_clock_cap_fires() -> None:
    b = Budget(max_tool_wall_clock_s=1.0)
    with pytest.raises(BudgetExceeded) as excinfo:
        b.record_tool_call(latency_ms=2_000)
    assert excinfo.value.axis == "tool_wall_clock_s"


# ─── Wall clock ────────────────────────────────────────────────


def test_wall_clock_cap_fires_on_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patching ``time.monotonic`` lets us move time deterministically
    without a sleep."""
    fake_t = [1000.0]

    def _fake_monotonic() -> float:
        return fake_t[0]

    monkeypatch.setattr("jinzo.core.budget.time.monotonic", _fake_monotonic)
    b = Budget(max_wall_clock_s=10.0)
    fake_t[0] += 5.0
    b.step()  # under the cap
    fake_t[0] += 6.0  # cumulative 11s
    with pytest.raises(BudgetExceeded) as excinfo:
        b.step()
    assert excinfo.value.axis == "wall_clock_s"


def test_reset_clock_re_anchors() -> None:
    b = Budget()
    time.sleep(0.01)
    before = b.wall_clock_s
    b.reset_clock()
    after = b.wall_clock_s
    # ``after`` must be smaller than ``before`` after reset.
    assert after <= before


# ─── snapshot ──────────────────────────────────────────────────


def test_snapshot_is_frozen_and_complete() -> None:
    b = Budget(
        max_steps=10,
        max_cost_usd=1.0,
        max_tool_calls=20,
        max_tool_wall_clock_s=30.0,
        max_prompt_tokens=1000,
        max_completion_tokens=500,
        max_wall_clock_s=60.0,
    )
    b.record_model_call(prompt_tokens=10, completion_tokens=5, cost_usd=0.001)
    b.record_tool_call(latency_ms=100)
    snap = b.snapshot()
    assert isinstance(snap, BudgetSnapshot)
    assert snap.steps == 0
    assert snap.prompt_tokens == 10
    assert snap.completion_tokens == 5
    assert snap.tool_calls == 1
    assert math.isclose(snap.tool_wall_clock_s, 0.1, rel_tol=1e-9)
    assert snap.max_steps == 10
    assert snap.max_completion_tokens == 500

    # Snapshot must not move when the live budget keeps recording.
    b.record_model_call(prompt_tokens=10, completion_tokens=10, cost_usd=0.0)
    assert snap.prompt_tokens == 10
    with pytest.raises(dataclasses.FrozenInstanceError):
        snap.prompt_tokens = 999  # type: ignore[misc]


# ─── BudgetExceeded payload shape ──────────────────────────────


def test_budget_exceeded_payload_is_introspectable() -> None:
    err = BudgetExceeded("steps", used=5, limit=5)
    assert err.axis == "steps"
    assert err.used == 5
    assert err.limit == 5
    assert "steps" in str(err)
    assert "used=5" in str(err)


# ─── Hypothesis fuzz ───────────────────────────────────────────


@given(
    prompt=st.integers(min_value=-1_000, max_value=1_000_000),
    completion=st.integers(min_value=-1_000, max_value=1_000_000),
    cost=st.floats(
        min_value=-10.0,
        max_value=1_000.0,
        allow_nan=False,
        allow_infinity=False,
    ),
)
def test_record_model_call_invariants(prompt: int, completion: int, cost: float) -> None:
    """For any input, accumulators stay non-negative and either the
    call returns or raises :class:`BudgetExceeded` — never any other
    exception type, never a state with negative counters.
    """
    b = Budget(
        max_cost_usd=10_000.0,  # high enough that finite inputs rarely trip
        max_prompt_tokens=2_000_000,
        max_completion_tokens=2_000_000,
    )
    # ``BudgetExceeded`` is the only valid escape route. Any other
    # exception type would be a bug — pytest will surface it.
    with contextlib.suppress(BudgetExceeded):
        b.record_model_call(
            prompt_tokens=prompt, completion_tokens=completion, cost_usd=cost
        )
    assert b.prompt_tokens >= 0
    assert b.completion_tokens >= 0
    assert b.cost_usd >= 0.0


@given(
    latency_ms=st.integers(min_value=-1_000, max_value=10_000_000),
    cap_calls=st.integers(min_value=1, max_value=100),
)
def test_record_tool_call_invariants(latency_ms: int, cap_calls: int) -> None:
    b = Budget(max_tool_calls=cap_calls)
    raised_axis: str | None = None
    try:
        b.record_tool_call(latency_ms=latency_ms)
    except BudgetExceeded as exc:
        raised_axis = exc.axis
    if raised_axis is not None:
        assert raised_axis in {"tool_calls", "tool_wall_clock_s", "wall_clock_s"}
    assert b.tool_calls >= 0
    assert b.tool_wall_clock_s >= 0.0
