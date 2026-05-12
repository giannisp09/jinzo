"""Unit tests for :class:`jinzo.tools.bash.BashTool` (M1.4).

The tool is the minimal wrapper that satisfies ADR 0006's contract.
Tests cover:

* Pydantic validator — ``extra="forbid"``, frozen, argv shape, NUL
  bytes, oversize tokens, timeout / cwd bounds.
* :meth:`BashTool.run` against a fake sandbox — dispatches the right
  argv, propagates the sandbox's ``output_hash``, charges the
  budget, and refuses out-of-scope targets *before* sandbox exec.
* Hypothesis property fuzz on the input validator (CLAUDE.md hard
  rule, ADR 0006's "only two outcomes" invariant).
"""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from jinzo.core.budget import Budget, BudgetExceeded
from jinzo.core.scope import Scope
from jinzo.sandbox.base import (
    ProcessResult,
    SandboxExecError,
    ScopeViolation,
)
from jinzo.sandbox.docker import compute_output_hash
from jinzo.tools.base import (
    SandboxProfile,
    ToolCallContext,
    ToolDispatchError,
)
from jinzo.tools.bash import (
    MAX_ARGV_LEN,
    MAX_ARGV_TOKEN_BYTES,
    MAX_TIMEOUT_S,
    BashInput,
    BashOutput,
    BashTool,
)

# ─── Fake sandbox ──────────────────────────────────────────────


class _FakeSandbox:
    """Records calls; returns a configurable ProcessResult."""

    backend = "docker"

    def __init__(
        self,
        result: ProcessResult | None = None,
        *,
        raise_exc: BaseException | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._result = result or _ok_result(("echo", "hi"))
        self._raise = raise_exc

    @property
    def spec(self) -> Any:  # not used by BashTool.run
        return None

    async def __aenter__(self) -> _FakeSandbox:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None: ...

    async def exec(
        self,
        cmd: list[str],
        *,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        timeout_s: float | None = None,
        stdin: bytes | None = None,
    ) -> ProcessResult:
        self.calls.append(
            {
                "cmd": tuple(cmd),
                "env": env,
                "cwd": cwd,
                "timeout_s": timeout_s,
                "stdin": stdin,
            }
        )
        if self._raise is not None:
            raise self._raise
        return self._result

    async def read_file(self, path: str) -> bytes:
        raise NotImplementedError

    async def write_file(self, path: str, data: bytes) -> None:
        raise NotImplementedError

    async def kill(self) -> None: ...
    async def cleanup(self) -> None: ...


def _ok_result(
    cmd: tuple[str, ...],
    *,
    stdout: bytes = b"hello\n",
    stderr: bytes = b"",
    exit_code: int = 0,
    duration_ms: int = 12,
) -> ProcessResult:
    return ProcessResult(
        cmd=cmd,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_ms=duration_ms,
        timed_out=False,
        output_hash=compute_output_hash(stdout, stderr, exit_code),
    )


def _ctx(sandbox: _FakeSandbox, *, budget: Budget | None = None) -> ToolCallContext:
    return ToolCallContext(
        sandbox=sandbox,  # type: ignore[arg-type]
        budget=budget or Budget(),
        audit_step_id=0,
    )


# ─── Validator: argv ───────────────────────────────────────────


def test_input_rejects_empty_argv() -> None:
    with pytest.raises(ValidationError):
        BashInput(argv=[])


def test_input_rejects_empty_program_name() -> None:
    with pytest.raises(ValidationError, match="non-empty"):
        BashInput(argv=[""])


def test_input_rejects_argv_too_long() -> None:
    with pytest.raises(ValidationError):
        BashInput(argv=["nmap", *(["x"] * MAX_ARGV_LEN)])


def test_input_rejects_oversize_token() -> None:
    huge = "A" * (MAX_ARGV_TOKEN_BYTES + 1)
    with pytest.raises(ValidationError, match="token cap"):
        BashInput(argv=["echo", huge])


def test_input_rejects_nul_byte_in_argv() -> None:
    with pytest.raises(ValidationError, match="NUL"):
        BashInput(argv=["echo", "a\x00b"])


def test_input_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError):
        BashInput(argv=["echo"], smuggled="oops")  # type: ignore[call-arg]


def test_input_rejects_unsafe_cwd() -> None:
    with pytest.raises(ValidationError):
        BashInput(argv=["echo"], cwd="/work/../etc")


def test_input_accepts_canonical_call() -> None:
    inp = BashInput(argv=["nmap", "-sV", "lab.local"], cwd="/work", timeout_s=30)
    assert inp.argv == ["nmap", "-sV", "lab.local"]
    assert inp.cwd == "/work"
    assert inp.timeout_s == 30


def test_input_is_frozen() -> None:
    inp = BashInput(argv=["echo"])
    with pytest.raises(ValidationError):
        inp.argv = ["rm", "-rf", "/"]  # type: ignore[misc]


# ─── Validator: timeout / stdin ────────────────────────────────


@pytest.mark.parametrize("bad", [0, -1, MAX_TIMEOUT_S + 1])
def test_input_rejects_timeout_out_of_range(bad: int) -> None:
    with pytest.raises(ValidationError):
        BashInput(argv=["echo"], timeout_s=bad)


def test_input_accepts_stdin_bytes() -> None:
    inp = BashInput(argv=["cat"], stdin=b"payload")
    assert inp.stdin == b"payload"


# ─── Spec contract ─────────────────────────────────────────────


def test_spec_satisfies_adr_0006_contract() -> None:
    spec = BashTool.spec
    assert spec.name == "bash"
    assert spec.input_model is BashInput
    assert spec.output_model is BashOutput
    assert spec.sandbox_profile is SandboxProfile.DEFAULT


def test_spec_renders_to_llm_schema() -> None:
    schema = BashTool.spec.to_llm_schema()
    assert schema["type"] == "function"
    assert schema["function"]["name"] == "bash"
    params = schema["function"]["parameters"]
    assert "argv" in params["properties"]


# ─── run() — happy path ────────────────────────────────────────


async def test_run_dispatches_to_sandbox_with_canonical_args() -> None:
    sb = _FakeSandbox(_ok_result(("echo", "hi"), stdout=b"hi\n"))
    scope = Scope(cidrs=(), hosts=("*",))  # permit-all for this test
    tool = BashTool(scope)
    inp = BashInput(argv=["echo", "hi"], cwd="/work", timeout_s=10)

    out = await tool.run(inp, _ctx(sb))

    assert sb.calls == [
        {
            "cmd": ("echo", "hi"),
            "env": None,
            "cwd": "/work",
            "timeout_s": 10.0,
            "stdin": None,
        }
    ]
    assert out.cmd == ("echo", "hi")
    assert out.stdout == "hi\n"
    assert out.stderr == ""
    assert out.exit_code == 0
    assert out.output_hash.startswith("sha256:")
    assert out.timed_out is False


async def test_run_uses_default_cwd_when_none() -> None:
    sb = _FakeSandbox()
    tool = BashTool(Scope(cidrs=(), hosts=("*",)))
    await tool.run(BashInput(argv=["echo"]), _ctx(sb))
    assert sb.calls[0]["cwd"] == "/work"


async def test_run_charges_budget_for_tool_call() -> None:
    sb = _FakeSandbox(_ok_result(("echo",), duration_ms=125))
    budget = Budget()
    tool = BashTool(Scope(cidrs=(), hosts=("*",)))
    await tool.run(BashInput(argv=["echo"]), _ctx(sb, budget=budget))
    assert budget.tool_calls == 1
    assert budget.tool_wall_clock_s == pytest.approx(0.125, rel=1e-9)


async def test_run_propagates_budget_exceeded() -> None:
    """If the budget cap is tripped while charging, ``BudgetExceeded``
    propagates so the agent loop can finalise cleanly — same path as
    the model-call accountant."""
    sb = _FakeSandbox()
    budget = Budget(max_tool_calls=0)  # next call exceeds
    tool = BashTool(Scope(cidrs=(), hosts=("*",)))
    with pytest.raises(BudgetExceeded) as excinfo:
        await tool.run(BashInput(argv=["echo"]), _ctx(sb, budget=budget))
    assert excinfo.value.axis == "tool_calls"


# ─── run() — refusals ──────────────────────────────────────────


async def test_run_refuses_out_of_scope_target_before_sandbox() -> None:
    sb = _FakeSandbox()
    scope = Scope.parse(cidrs=[], hosts=["scope.example.com"])
    tool = BashTool(scope)
    with pytest.raises(ScopeViolation, match=r"evil\.example\.com"):
        await tool.run(
            BashInput(argv=["curl", "https://evil.example.com/x"]),
            _ctx(sb),
        )
    assert sb.calls == []  # never reached the sandbox


async def test_run_refuses_denied_binary() -> None:
    sb = _FakeSandbox()
    scope = Scope(cidrs=(), hosts=("*",))
    tool = BashTool(scope, denied_binaries=["rm"])
    with pytest.raises(ToolDispatchError, match="denied"):
        await tool.run(BashInput(argv=["rm", "-rf", "/"]), _ctx(sb))
    assert sb.calls == []


async def test_run_refuses_binary_not_in_skill_allowlist() -> None:
    sb = _FakeSandbox()
    scope = Scope(cidrs=(), hosts=("*",))
    tool = BashTool(scope, allowed_binaries=["nmap", "httpx"])
    with pytest.raises(ToolDispatchError, match="allowed-tools"):
        await tool.run(BashInput(argv=["sqlmap", "-u", "lab.local"]), _ctx(sb))


async def test_run_translates_sandbox_failure_to_dispatch_error() -> None:
    sb = _FakeSandbox(raise_exc=SandboxExecError("daemon timeout"))
    tool = BashTool(Scope(cidrs=(), hosts=("*",)))
    with pytest.raises(ToolDispatchError, match="sandbox exec failed"):
        await tool.run(BashInput(argv=["echo"]), _ctx(sb))


# ─── Output decoding ───────────────────────────────────────────


async def test_run_replaces_invalid_utf8_in_output() -> None:
    """nmap and friends sometimes emit non-UTF-8 bytes (terminal
    escapes, binary banners). Decoding with ``errors='replace'``
    keeps the audit chain intact (the canonical record is the
    byte-level hash; the decoded text is for the model)."""
    sb = _FakeSandbox(_ok_result(("nmap",), stdout=b"\xff\xfe\x00ok"))
    tool = BashTool(Scope(cidrs=(), hosts=("*",)))
    out = await tool.run(BashInput(argv=["nmap"]), _ctx(sb))
    # ``�`` is the Unicode replacement character.
    assert "�" in out.stdout
    assert "ok" in out.stdout


# ─── Hypothesis fuzz ───────────────────────────────────────────


@given(
    argv=st.lists(
        st.text(
            alphabet=st.characters(
                blacklist_categories=("Cs",),  # surrogates upset Pydantic
            ),
            min_size=0,
            max_size=200,
        ),
        min_size=0,
        max_size=80,
    ),
    timeout=st.integers(min_value=-100, max_value=10_000),
    cwd=st.one_of(st.none(), st.text(min_size=0, max_size=200)),
)
def test_input_fuzz_only_two_outcomes(
    argv: list[str], timeout: int, cwd: str | None
) -> None:
    """ADR 0006's universal property: every input either constructs
    successfully (with declared bounds satisfied) or raises
    :class:`ValidationError`. Any other outcome is a Pydantic
    leak — the harness must not let those reach model context."""
    payload: dict[str, Any] = {"argv": argv, "timeout_s": timeout}
    if cwd is not None:
        payload["cwd"] = cwd
    try:
        inp = BashInput(**payload)
    except ValidationError:
        return
    # Constructed → fields satisfy declared bounds.
    assert 1 <= len(inp.argv) <= MAX_ARGV_LEN
    assert 1 <= inp.timeout_s <= MAX_TIMEOUT_S
    assert inp.argv[0]
    assert all("\x00" not in t for t in inp.argv)
