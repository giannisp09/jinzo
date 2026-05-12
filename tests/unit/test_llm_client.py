"""Unit tests for ``jinzo.llm.client`` — mocked LiteLLM."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import litellm
import pytest

from jinzo.llm.client import Client, CompletionChunk, CompletionResult, ToolCall

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


# ─── Fake response builders ───────────────────────────────────────


def _fake_response(
    *,
    content: str = "hello",
    tool_calls: list[Any] | None = None,
    finish_reason: str = "stop",
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
    model: str = "ollama_chat/llama3.2",
    response_id: str = "resp_test",
) -> SimpleNamespace:
    msg = SimpleNamespace(
        content=content, role="assistant", tool_calls=tool_calls or []
    )
    choice = SimpleNamespace(message=msg, finish_reason=finish_reason)
    usage = SimpleNamespace(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
    )
    return SimpleNamespace(
        choices=[choice], usage=usage, model=model, id=response_id
    )


def _fake_tool_call(
    *, id_: str, name: str, arguments: str
) -> SimpleNamespace:
    return SimpleNamespace(
        id=id_, type="function", function=SimpleNamespace(name=name, arguments=arguments)
    )


def _fake_chunk(content: str = "", finish_reason: str | None = None) -> SimpleNamespace:
    delta = SimpleNamespace(content=content, tool_calls=None)
    choice = SimpleNamespace(delta=delta, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice])


class _FakeStream:
    """Stand-in for LiteLLM's streaming wrapper."""

    def __init__(self, chunks: list[SimpleNamespace]) -> None:
        self._chunks = list(chunks)

    def __aiter__(self) -> AsyncIterator[SimpleNamespace]:
        return self

    async def __anext__(self) -> SimpleNamespace:
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)


# ─── Fixtures ─────────────────────────────────────────────────────


@pytest.fixture
def patch_acompletion(monkeypatch: pytest.MonkeyPatch):
    """Yield a (set_response, captured) pair.

    ``set_response`` swaps in a coroutine returning the given fake.
    ``captured`` is a dict that grows with the kwargs of every call.
    """
    captured: dict[str, Any] = {}

    def install(response_factory):
        async def fake_acompletion(**kwargs: Any) -> Any:
            captured.clear()
            captured.update(kwargs)
            return response_factory()

        monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    return install, captured


@pytest.fixture(autouse=True)
def disable_cost_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """``litellm.completion_cost`` hits a pricing table; force the
    best-effort failure path so tests are deterministic."""

    def boom(**_: Any) -> float:
        raise RuntimeError("no pricing for fake model")

    monkeypatch.setattr(litellm, "completion_cost", boom)


# ─── Tests ────────────────────────────────────────────────────────


async def test_complete_forwards_basic_kwargs(patch_acompletion) -> None:
    install, captured = patch_acompletion
    install(lambda: _fake_response(content="ok"))

    client = Client("ollama_chat/llama3.2")
    result = await client.complete(
        [{"role": "user", "content": "hi"}],
        max_tokens=64,
        temperature=0.2,
    )

    assert isinstance(result, CompletionResult)
    assert result.content == "ok"
    assert result.role == "assistant"
    assert result.finish_reason == "stop"
    assert result.usage.prompt_tokens == 10
    assert result.usage.completion_tokens == 5
    assert result.usage.total_tokens == 15
    assert result.cost_usd is None  # cost lookup disabled

    assert captured["model"] == "ollama_chat/llama3.2"
    assert captured["messages"] == [{"role": "user", "content": "hi"}]
    assert captured["stream"] is False
    assert captured["max_tokens"] == 64
    assert captured["temperature"] == 0.2
    assert captured["num_retries"] == 2  # default
    assert "fallbacks" not in captured  # not set on this client


async def test_complete_forwards_fallbacks_and_api_base(patch_acompletion) -> None:
    install, captured = patch_acompletion
    install(_fake_response)

    client = Client(
        "ollama_chat/llama3.2",
        fallback_models=["openai/gpt-4o-mini", "anthropic/claude-haiku-4-5"],
        api_base="http://localhost:11434",
        max_retries=5,
    )
    await client.complete([{"role": "user", "content": "hi"}])

    assert captured["fallbacks"] == [
        "openai/gpt-4o-mini",
        "anthropic/claude-haiku-4-5",
    ]
    assert captured["api_base"] == "http://localhost:11434"
    assert captured["num_retries"] == 5


async def test_per_call_model_overrides_client_default(patch_acompletion) -> None:
    install, captured = patch_acompletion
    install(lambda: _fake_response(model="anthropic/claude-haiku-4-5"))

    client = Client("ollama_chat/llama3.2")
    await client.complete(
        [{"role": "user", "content": "hi"}], model="anthropic/claude-haiku-4-5"
    )
    assert captured["model"] == "anthropic/claude-haiku-4-5"


async def test_tool_calls_parsed_from_json_string(patch_acompletion) -> None:
    install, _captured = patch_acompletion
    install(
        lambda: _fake_response(
            content="",
            tool_calls=[
                _fake_tool_call(
                    id_="tc_1",
                    name="run_nmap",
                    arguments='{"target": "10.0.0.1", "ports": [22, 80]}',
                )
            ],
            finish_reason="tool_calls",
        )
    )

    client = Client("ollama_chat/llama3.2")
    result = await client.complete([{"role": "user", "content": "scan it"}])

    assert result.finish_reason == "tool_calls"
    assert len(result.tool_calls) == 1
    tc = result.tool_calls[0]
    assert isinstance(tc, ToolCall)
    assert tc.id == "tc_1"
    assert tc.name == "run_nmap"
    assert tc.arguments == {"target": "10.0.0.1", "ports": [22, 80]}
    assert '"target"' in tc.arguments_raw  # raw preserved


async def test_malformed_tool_call_args_fall_back_to_unparsed(
    patch_acompletion,
) -> None:
    install, _ = patch_acompletion
    install(
        lambda: _fake_response(
            content="",
            tool_calls=[
                _fake_tool_call(id_="tc_1", name="x", arguments="not-valid-json{"),
            ],
            finish_reason="tool_calls",
        )
    )

    client = Client("ollama_chat/llama3.2")
    result = await client.complete([{"role": "user", "content": "x"}])
    assert result.tool_calls[0].arguments == {"_unparsed": "not-valid-json{"}
    assert result.tool_calls[0].arguments_raw == "not-valid-json{"


async def test_pre_decoded_dict_arguments_accepted(patch_acompletion) -> None:
    install, _ = patch_acompletion
    install(
        lambda: _fake_response(
            tool_calls=[
                SimpleNamespace(
                    id="tc_2",
                    type="function",
                    function=SimpleNamespace(name="x", arguments={"k": "v"}),
                )
            ],
            finish_reason="tool_calls",
        )
    )
    client = Client("ollama_chat/llama3.2")
    result = await client.complete([{"role": "user", "content": "x"}])
    assert result.tool_calls[0].arguments == {"k": "v"}


async def test_tool_call_round_forwards_tools(patch_acompletion) -> None:
    install, captured = patch_acompletion
    install(_fake_response)

    tools = [
        {
            "type": "function",
            "function": {
                "name": "run_nmap",
                "description": "Scan host with nmap",
                "parameters": {
                    "type": "object",
                    "properties": {"target": {"type": "string"}},
                    "required": ["target"],
                },
            },
        }
    ]
    client = Client("ollama_chat/llama3.2")
    await client.tool_call_round([{"role": "user", "content": "scan"}], tools=tools)
    assert captured["tools"] == tools


async def test_stream_yields_parsed_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    chunks = [
        _fake_chunk(content="hel"),
        _fake_chunk(content="lo "),
        _fake_chunk(content="world"),
        _fake_chunk(finish_reason="stop"),
    ]

    async def fake_acompletion(**_: Any) -> _FakeStream:
        return _FakeStream(chunks)

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = Client("ollama_chat/llama3.2")
    received: list[CompletionChunk] = []
    async for chunk in client.stream([{"role": "user", "content": "hi"}]):
        received.append(chunk)

    assert "".join(c.content for c in received) == "hello world"
    assert received[-1].finish_reason == "stop"


async def test_response_format_passed_through(patch_acompletion) -> None:
    install, captured = patch_acompletion
    install(lambda: _fake_response(content='{"answer": "yes"}'))

    client = Client("ollama_chat/llama3.2")
    await client.complete(
        [{"role": "user", "content": "x"}],
        response_format={"type": "json_object"},
    )
    assert captured["response_format"] == {"type": "json_object"}


async def test_cost_extracted_when_lookup_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_acompletion(**_: Any) -> SimpleNamespace:
        return _fake_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    monkeypatch.setattr(litellm, "completion_cost", lambda **_: 0.000123)

    client = Client("openai/gpt-4o-mini")
    result = await client.complete([{"role": "user", "content": "x"}])
    assert result.cost_usd == pytest.approx(0.000123)


async def test_extra_kwargs_forwarded(patch_acompletion) -> None:
    install, captured = patch_acompletion
    install(_fake_response)

    client = Client("ollama_chat/llama3.2")
    await client.complete(
        [{"role": "user", "content": "x"}],
        custom_provider_param="surprise",
    )
    assert captured["custom_provider_param"] == "surprise"


async def test_dict_shaped_response_parses(patch_acompletion) -> None:
    """LiteLLM responses are sometimes dicts after JSON round-trip;
    the parser supports both attribute and key access."""
    install, _ = patch_acompletion
    install(
        lambda: {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "from-dict",
                        "tool_calls": [],
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 1,
                "completion_tokens": 2,
                "total_tokens": 3,
            },
            "model": "ollama_chat/llama3.2",
            "id": "x",
        }
    )

    client = Client("ollama_chat/llama3.2")
    result = await client.complete([{"role": "user", "content": "x"}])
    assert result.content == "from-dict"
    assert result.usage.completion_tokens == 2


def test_client_properties() -> None:
    client = Client(
        "ollama_chat/llama3.2",
        fallback_models=["openai/gpt-4o-mini"],
    )
    assert client.model == "ollama_chat/llama3.2"
    assert client.fallbacks == ["openai/gpt-4o-mini"]
    # Returned list is a copy — mutation does not bleed back.
    client.fallbacks.append("x")
    assert client.fallbacks == ["openai/gpt-4o-mini"]
