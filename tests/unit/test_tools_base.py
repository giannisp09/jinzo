"""Unit tests for :mod:`jinzo.tools.base`.

The base module ships protocol shapes, not real tools. Tests here
prove the *contract* every concrete tool will inherit:

* :class:`ToolInput` rejects extra fields (``extra="forbid"``) and
  mutation after construction (``frozen=True``);
* :class:`ToolOutput` requires a sandbox-emitted ``output_hash`` of
  the right shape;
* :class:`ToolSpec` validates its arguments at construction;
* the LLM tool-schema rendering produces a dict the LiteLLM
  ``tools=[...]`` parameter will accept.

CLAUDE.md hard rule: every shipped tool requires a Hypothesis fuzz
test on its input validator. M1.3 ships only the *base class*; the
two property-based tests in this file are the template every M1.4+
tool's fuzz test inherits from.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import Field, ValidationError

from jinzo.tools.base import (
    SANDBOX_PROFILES,
    SandboxProfile,
    ToolInput,
    ToolOutput,
    ToolSpec,
)


class _ExampleInput(ToolInput):
    """Concrete subclass used purely as a test fixture."""

    target: str = Field(..., min_length=1, max_length=255)
    timeout_s: int = Field(30, ge=1, le=600)


class _ExampleOutput(ToolOutput):
    parsed_lines: int = 0


# ─── ToolInput contract ─────────────────────────────────────────


def test_tool_input_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError) as excinfo:
        _ExampleInput(target="lab.local", timeout_s=10, smuggled="oops")  # type: ignore[call-arg]
    assert "smuggled" in str(excinfo.value)


def test_tool_input_is_frozen() -> None:
    inp = _ExampleInput(target="lab.local")
    with pytest.raises(ValidationError):
        inp.target = "evil.example"  # type: ignore[misc]


def test_tool_input_validates_field_constraints() -> None:
    with pytest.raises(ValidationError):
        _ExampleInput(target="", timeout_s=10)
    with pytest.raises(ValidationError):
        _ExampleInput(target="lab.local", timeout_s=0)
    with pytest.raises(ValidationError):
        _ExampleInput(target="lab.local", timeout_s=10_000)


def test_tool_input_preserves_whitespace() -> None:
    """``str_strip_whitespace=False`` matters when a field is itself
    a payload (e.g. a probe template). Stripping silently would let
    a clever model embed boundary spaces a downstream parser
    relied on."""
    inp = _ExampleInput(target="  lab.local  ")
    assert inp.target == "  lab.local  "


# ─── ToolOutput contract ────────────────────────────────────────


def test_tool_output_requires_sha256_hash() -> None:
    with pytest.raises(ValidationError):
        _ExampleOutput()  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        _ExampleOutput(output_hash="not-a-hash")
    with pytest.raises(ValidationError):
        _ExampleOutput(output_hash="sha256:tooshort")


def test_tool_output_accepts_canonical_hash() -> None:
    h = "sha256:" + "a" * 64
    out = _ExampleOutput(output_hash=h, parsed_lines=12)
    assert out.output_hash == h
    assert out.parsed_lines == 12


def test_tool_output_clamps_exit_code_range() -> None:
    h = "sha256:" + "a" * 64
    with pytest.raises(ValidationError):
        _ExampleOutput(output_hash=h, exit_code=999)


def test_tool_output_is_frozen() -> None:
    h = "sha256:" + "a" * 64
    out = _ExampleOutput(output_hash=h)
    with pytest.raises(ValidationError):
        out.parsed_lines = 999  # type: ignore[misc]


# ─── ToolSpec validation + JSON Schema ──────────────────────────


def test_tool_spec_validates_name_and_description() -> None:
    with pytest.raises(ValueError, match="name"):
        ToolSpec(
            name="",
            description="x",
            input_model=_ExampleInput,
            output_model=_ExampleOutput,
        )
    with pytest.raises(ValueError, match="description"):
        ToolSpec(
            name="ok",
            description="   ",
            input_model=_ExampleInput,
            output_model=_ExampleOutput,
        )


def test_tool_spec_rejects_non_subclass_models() -> None:
    class _NotInput:
        pass

    with pytest.raises(TypeError, match="input_model"):
        ToolSpec(
            name="ok",
            description="ok",
            input_model=_NotInput,  # type: ignore[arg-type]
            output_model=_ExampleOutput,
        )


def test_tool_spec_default_profile_is_default() -> None:
    spec = ToolSpec(
        name="ex",
        description="example",
        input_model=_ExampleInput,
        output_model=_ExampleOutput,
    )
    assert spec.sandbox_profile is SandboxProfile.DEFAULT


def test_tool_spec_to_llm_schema_is_openai_shape() -> None:
    spec = ToolSpec(
        name="ex",
        description="An example tool.",
        input_model=_ExampleInput,
        output_model=_ExampleOutput,
    )
    schema = spec.to_llm_schema()
    assert schema["type"] == "function"
    assert schema["function"]["name"] == "ex"
    assert schema["function"]["description"] == "An example tool."
    params = schema["function"]["parameters"]
    assert params["type"] == "object"
    assert "target" in params["properties"]
    assert params["properties"]["target"]["minLength"] == 1


# ─── Sandbox profile catalogue ─────────────────────────────────


def test_sandbox_profile_catalogue_covers_every_enum_value() -> None:
    """Adding a profile to the enum without a concrete spec is a
    contract bug — the dispatch layer would resolve to ``None`` and
    silently fall back to the default."""
    assert set(SANDBOX_PROFILES.keys()) == set(SandboxProfile)


def test_sandbox_profile_default_is_deny_all_no_caps() -> None:
    spec = SANDBOX_PROFILES[SandboxProfile.DEFAULT]
    assert spec.capabilities == ()
    assert spec.network.mode == "deny"
    assert spec.proxy_required is False


def test_sandbox_profile_nmap_raw_adds_only_net_raw() -> None:
    spec = SANDBOX_PROFILES[SandboxProfile.NMAP_RAW]
    assert spec.capabilities == ("NET_RAW",)
    assert "SYS_ADMIN" not in spec.capabilities


def test_sandbox_profile_network_via_proxy_requires_proxy() -> None:
    spec = SANDBOX_PROFILES[SandboxProfile.NETWORK_VIA_PROXY]
    assert spec.proxy_required is True


# ─── Hypothesis fuzz on the input validator ────────────────────


@given(
    target=st.text(min_size=0, max_size=400),
    timeout=st.integers(min_value=-100, max_value=10_000),
    extra_keys=st.dictionaries(
        st.text(min_size=1, max_size=20),
        st.integers(),
        min_size=0,
        max_size=3,
    ),
)
def test_tool_input_fuzz_only_two_outcomes(
    target: str, timeout: int, extra_keys: dict[str, int]
) -> None:
    """For any input, ``_ExampleInput`` either constructs successfully
    (with the stored values inside their declared bounds) or raises
    :class:`ValidationError`. No other outcome is acceptable — a
    different exception type would mean Pydantic is leaking
    implementation errors to callers, which the harness must not
    let pass through to model context.
    """
    payload: dict[str, object] = {"target": target, "timeout_s": timeout}
    payload.update(extra_keys)
    try:
        inp = _ExampleInput(**payload)  # type: ignore[arg-type]
    except ValidationError:
        return
    # Constructed → fields satisfy declared bounds.
    assert 1 <= len(inp.target) <= 255
    assert 1 <= inp.timeout_s <= 600


@given(
    output_hash=st.text(min_size=0, max_size=200),
    exit_code=st.integers(min_value=-1_000, max_value=1_000),
    duration_ms=st.integers(min_value=-1_000, max_value=10_000_000),
)
def test_tool_output_fuzz_invariants(
    output_hash: str, exit_code: int, duration_ms: int
) -> None:
    """``ToolOutput`` rejects malformed hashes, out-of-range exit
    codes, and negative durations — under fuzz, every accepted
    instance must satisfy the declared invariants."""
    try:
        out = _ExampleOutput(
            output_hash=output_hash, exit_code=exit_code, duration_ms=duration_ms
        )
    except ValidationError:
        return
    assert out.output_hash.startswith("sha256:")
    assert -128 <= out.exit_code <= 255
    assert out.duration_ms >= 0
