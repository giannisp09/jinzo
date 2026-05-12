"""Unit tests for :class:`jinzo.tools.ToolRegistry`.

The registry is dispatch + capability gate. We test:

* registration is collision-checked;
* lookup returns the right instance and raises
  :class:`ToolValidationError` on miss;
* subset views obey allow/deny semantics — including the rule that
  ``deny`` always wins and chained subsets only ever tighten;
* sub-agent views are read-only (cannot register through them);
* LLM tool-schema rendering covers exactly the visible names in
  sorted order (deterministic for replay).
"""

from __future__ import annotations

from typing import Any, ClassVar

import pytest

from jinzo.tools.base import (
    SandboxProfile,
    ToolInput,
    ToolOutput,
    ToolSpec,
    ToolValidationError,
)
from jinzo.tools.registry import ToolRegistry


class _StubInput(ToolInput):
    pass


class _StubOutput(ToolOutput):
    pass


def _make_tool(name: str) -> Any:
    """Build a Protocol-conforming stub tool. Keeps tests free of
    sandbox/budget plumbing — the registry only inspects ``spec``."""

    class _Stub:
        spec: ClassVar[ToolSpec] = ToolSpec(
            name=name,
            description=f"stub {name}",
            input_model=_StubInput,
            output_model=_StubOutput,
            sandbox_profile=SandboxProfile.DEFAULT,
        )

        async def run(self, inp: _StubInput, ctx: Any) -> _StubOutput:
            raise NotImplementedError

    return _Stub()


# ─── Registration ──────────────────────────────────────────────


def test_register_and_get_round_trip() -> None:
    reg = ToolRegistry()
    tool = _make_tool("nmap")
    reg.register(tool)
    assert reg.get("nmap") is tool
    assert "nmap" in reg
    assert len(reg) == 1


def test_collision_raises() -> None:
    reg = ToolRegistry()
    reg.register(_make_tool("nmap"))
    with pytest.raises(ToolValidationError, match="collision"):
        reg.register(_make_tool("nmap"))


def test_register_all_iterates_in_order() -> None:
    reg = ToolRegistry()
    reg.register_all([_make_tool("alpha"), _make_tool("bravo")])
    assert reg.names() == ("alpha", "bravo")


def test_get_unknown_raises_validation_error() -> None:
    reg = ToolRegistry()
    with pytest.raises(ToolValidationError, match="unknown tool"):
        reg.get("ghost")


def test_contains_with_non_string_returns_false() -> None:
    reg = ToolRegistry()
    reg.register(_make_tool("nmap"))
    assert (123 in reg) is False  # type: ignore[operator]


# ─── Sorted name ordering ──────────────────────────────────────


def test_names_are_sorted_for_deterministic_replay() -> None:
    """LLMs are sensitive to the order tools appear in the prompt;
    sorted names keep the request bytes byte-stable across runs and
    let trace-replay diff cleanly."""
    reg = ToolRegistry()
    reg.register_all([_make_tool("zulu"), _make_tool("alpha"), _make_tool("mike")])
    assert reg.names() == ("alpha", "mike", "zulu")


# ─── Subset semantics ──────────────────────────────────────────


def test_subset_with_allow_filters_visible_names() -> None:
    reg = ToolRegistry()
    reg.register_all([_make_tool("nmap"), _make_tool("ffuf"), _make_tool("nuclei")])
    sub = reg.subset(allow=["nmap", "nuclei"])
    assert sub.names() == ("nmap", "nuclei")
    assert "ffuf" not in sub
    with pytest.raises(ToolValidationError):
        sub.get("ffuf")


def test_subset_with_deny_excludes_named_tools() -> None:
    reg = ToolRegistry()
    reg.register_all([_make_tool("nmap"), _make_tool("ffuf")])
    sub = reg.subset(deny=["ffuf"])
    assert sub.names() == ("nmap",)


def test_subset_deny_wins_over_allow() -> None:
    """A child cannot allowlist a tool the parent has denied. The
    Phase-2 sub-agent threat model: a parent's deny is a hard wall."""
    reg = ToolRegistry()
    reg.register_all([_make_tool("nmap"), _make_tool("ffuf")])
    sub = reg.subset(allow=["nmap", "ffuf"], deny=["ffuf"])
    assert sub.names() == ("nmap",)


def test_chained_subset_only_tightens() -> None:
    reg = ToolRegistry()
    reg.register_all([_make_tool("a"), _make_tool("b"), _make_tool("c")])
    parent_view = reg.subset(allow=["a", "b"])
    # Asking for "c" through a parent view that doesn't include it
    # must NOT widen visibility.
    child_view = parent_view.subset(allow=["b", "c"])
    assert child_view.names() == ("b",)


def test_subset_inherits_parent_deny() -> None:
    """A grandchild inherits its grandparent's deny set even when
    the intermediate subset doesn't restate it."""
    reg = ToolRegistry()
    reg.register_all([_make_tool("a"), _make_tool("b")])
    s1 = reg.subset(deny=["a"])
    s2 = s1.subset()  # no further restrictions
    assert "a" not in s2


def test_subset_view_sees_later_registrations_within_allow() -> None:
    """Subset is a *view*. Phase 2 spawns subsets immediately before
    the child; any later parent registration whose name is in the
    allowlist is visible to the child. The dispatcher's
    responsibility is to take the subset at the right moment, not
    the registry's responsibility to freeze it."""
    reg = ToolRegistry()
    reg.register(_make_tool("nmap"))
    sub = reg.subset(allow=["nmap", "nuclei"])
    assert "nuclei" not in sub
    reg.register(_make_tool("nuclei"))
    assert "nuclei" in sub


def test_register_through_subset_view_raises() -> None:
    reg = ToolRegistry()
    sub = reg.subset(allow=["nmap"])
    with pytest.raises(ToolValidationError, match="subset view"):
        sub.register(_make_tool("nmap"))


# ─── LLM tool-schema rendering ─────────────────────────────────


def test_to_llm_schema_renders_visible_names_in_order() -> None:
    reg = ToolRegistry()
    reg.register_all([_make_tool("zulu"), _make_tool("alpha")])
    schemas = reg.to_llm_schema()
    assert [s["function"]["name"] for s in schemas] == ["alpha", "zulu"]


def test_to_llm_schema_respects_subset() -> None:
    reg = ToolRegistry()
    reg.register_all([_make_tool("nmap"), _make_tool("ffuf"), _make_tool("nuclei")])
    sub = reg.subset(allow=["nmap"])
    schemas = sub.to_llm_schema()
    assert [s["function"]["name"] for s in schemas] == ["nmap"]
