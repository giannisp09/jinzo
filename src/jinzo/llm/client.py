"""``jinzo.llm.Client`` — LiteLLM wrapper.

Provides ``complete``, ``stream``, and ``tool_call_round`` over the
LiteLLM Python SDK with tool-call normalisation, structured outputs,
streaming, fallbacks, retries, and best-effort cost tracking.
Native Ollama and vLLM bridging means local inference is a model-string
change (``ollama_chat/<name>``, ``openai/<name>`` with custom
``api_base``); see tech-stack.md §2.

Outputs are typed Pydantic records (:class:`CompletionResult`,
:class:`CompletionChunk`) so downstream code does not need to crawl
LiteLLM's ``ModelResponse`` shape, and so a future swap to direct
provider SDKs only needs to re-implement the parser.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import litellm
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


# ─── Result types ─────────────────────────────────────────────────


class Usage(BaseModel):
    model_config = ConfigDict(extra="ignore")
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ToolCall(BaseModel):
    """A model-emitted tool-call request, normalised across providers.

    ``arguments`` is the JSON-decoded dict; ``arguments_raw`` is the
    original string the model emitted (preserved for audit / replay).
    If the raw string fails to parse, ``arguments`` is
    ``{"_unparsed": <raw>}`` and the failure is non-fatal — the
    dispatching layer can decide whether to refuse the call.
    """

    model_config = ConfigDict(extra="ignore")
    id: str
    name: str
    arguments: dict[str, Any]
    arguments_raw: str


class CompletionResult(BaseModel):
    """One model turn, parsed.

    Carries everything the agent loop needs to take the next step:
    text, parsed tool calls, finish reason, usage, and (best-effort)
    cost in USD.
    """

    model_config = ConfigDict(extra="forbid")
    content: str = ""
    role: str = "assistant"
    tool_calls: list[ToolCall] = Field(default_factory=list)
    finish_reason: str | None = None
    usage: Usage = Field(default_factory=Usage)
    cost_usd: float | None = None
    model: str = ""
    response_id: str | None = None


class CompletionChunk(BaseModel):
    """One streaming delta."""

    model_config = ConfigDict(extra="ignore")
    content: str = ""
    finish_reason: str | None = None
    tool_call_delta: list[dict[str, Any]] | None = None


# ─── Client ───────────────────────────────────────────────────────


class Client:
    """LiteLLM-backed model client.

    Construction is cheap; one :class:`Client` per primary model is
    the expected pattern. Per-call overrides (``model=...``) let the
    same Client target a different model for one request without
    re-instantiating.
    """

    def __init__(
        self,
        model: str,
        *,
        fallback_models: list[str] | None = None,
        max_retries: int = 2,
        api_base: str | None = None,
        timeout: float | None = 600.0,
    ) -> None:
        self._model = model
        self._fallbacks = list(fallback_models or [])
        self._max_retries = max_retries
        self._api_base = api_base
        self._timeout = timeout

    @property
    def model(self) -> str:
        return self._model

    @property
    def fallbacks(self) -> list[str]:
        return list(self._fallbacks)

    # ─── Public async API ─────────────────────────────────────────

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        response_format: Any = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        seed: int | None = None,
        model: str | None = None,
        **extra: Any,
    ) -> CompletionResult:
        """One-shot completion."""
        kwargs = self._build_kwargs(
            messages=messages,
            tools=tools,
            response_format=response_format,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            seed=seed,
            model=model,
            stream=False,
            extra=extra,
        )
        response = await litellm.acompletion(**kwargs)
        return self._parse_response(response)

    async def tool_call_round(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        model: str | None = None,
        **extra: Any,
    ) -> CompletionResult:
        """One model turn that may emit tool calls.

        Equivalent to :meth:`complete` with ``tools`` always set, but
        named to match the agent-loop primitive in tech-stack.md §2.
        Callers dispatch ``result.tool_calls`` against the sandbox and
        feed the results back as new messages.
        """
        return await self.complete(
            messages,
            tools=tools,
            max_tokens=max_tokens,
            temperature=temperature,
            model=model,
            **extra,
        )

    async def stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        model: str | None = None,
        **extra: Any,
    ) -> AsyncIterator[CompletionChunk]:
        """Streaming completion — async-iterate :class:`CompletionChunk` deltas."""
        kwargs = self._build_kwargs(
            messages=messages,
            tools=tools,
            response_format=None,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=None,
            seed=None,
            model=model,
            stream=True,
            extra=extra,
        )
        response = await litellm.acompletion(**kwargs)
        async for chunk in response:
            yield self._parse_chunk(chunk)

    # ─── Internals ────────────────────────────────────────────────

    def _build_kwargs(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        response_format: Any,
        max_tokens: int | None,
        temperature: float | None,
        top_p: float | None,
        seed: int | None,
        model: str | None,
        stream: bool,
        extra: dict[str, Any],
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": model or self._model,
            "messages": messages,
            "num_retries": self._max_retries,
            "stream": stream,
        }
        if self._fallbacks:
            kwargs["fallbacks"] = self._fallbacks
        if tools is not None:
            kwargs["tools"] = tools
        if response_format is not None:
            kwargs["response_format"] = response_format
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if temperature is not None:
            kwargs["temperature"] = temperature
        if top_p is not None:
            kwargs["top_p"] = top_p
        if seed is not None:
            kwargs["seed"] = seed
        if self._api_base is not None:
            kwargs["api_base"] = self._api_base
        if self._timeout is not None:
            kwargs["timeout"] = self._timeout
        kwargs.update(extra)
        return kwargs

    @staticmethod
    def _parse_response(response: Any) -> CompletionResult:
        choices = _attr_or_key(response, "choices", None) or []
        if not choices:
            raise ValueError("LLM response has no choices")
        choice = choices[0]
        msg = _attr_or_key(choice, "message", None)
        content = _attr_or_key(msg, "content", "") or ""
        role = _attr_or_key(msg, "role", "assistant") or "assistant"
        finish = _attr_or_key(choice, "finish_reason", None)

        tool_calls_raw = _attr_or_key(msg, "tool_calls", None) or []
        tool_calls = [_parse_tool_call(tc) for tc in tool_calls_raw]

        usage_raw = _attr_or_key(response, "usage", None)
        usage = Usage(
            prompt_tokens=int(_attr_or_key(usage_raw, "prompt_tokens", 0) or 0),
            completion_tokens=int(_attr_or_key(usage_raw, "completion_tokens", 0) or 0),
            total_tokens=int(_attr_or_key(usage_raw, "total_tokens", 0) or 0),
        )

        cost = _safe_completion_cost(response)

        return CompletionResult(
            content=content,
            role=role,
            tool_calls=tool_calls,
            finish_reason=finish,
            usage=usage,
            cost_usd=cost,
            model=_attr_or_key(response, "model", "") or "",
            response_id=_attr_or_key(response, "id", None),
        )

    @staticmethod
    def _parse_chunk(chunk: Any) -> CompletionChunk:
        choices = _attr_or_key(chunk, "choices", None) or []
        if not choices:
            return CompletionChunk()
        choice = choices[0]
        delta = _attr_or_key(choice, "delta", None)
        content = _attr_or_key(delta, "content", "") or "" if delta else ""
        finish = _attr_or_key(choice, "finish_reason", None)
        tool_delta = _attr_or_key(delta, "tool_calls", None) if delta else None
        return CompletionChunk(
            content=content,
            finish_reason=finish,
            tool_call_delta=list(tool_delta) if tool_delta else None,
        )


# ─── Free helpers ─────────────────────────────────────────────────


def _attr_or_key(obj: Any, name: str, default: Any) -> Any:
    """LiteLLM responses are sometimes attribute-shaped, sometimes
    dict-shaped (esp. when round-tripped through JSON). This helper
    accepts both without forcing a specific type at parse time."""
    if obj is None:
        return default
    if hasattr(obj, name):
        return getattr(obj, name)
    if isinstance(obj, dict):
        return obj.get(name, default)
    return default


def _parse_tool_call(tc: Any) -> ToolCall:
    fn = _attr_or_key(tc, "function", None)
    name = _attr_or_key(fn, "name", "") or ""
    args_raw = _attr_or_key(fn, "arguments", "") or ""
    tc_id = _attr_or_key(tc, "id", "") or ""

    if isinstance(args_raw, dict):
        # Some providers (and some LiteLLM paths) pre-decode the JSON.
        args = args_raw
        args_raw_str = json.dumps(args_raw)
    else:
        args_raw_str = str(args_raw)
        try:
            args = json.loads(args_raw_str) if args_raw_str else {}
        except json.JSONDecodeError:
            args = {"_unparsed": args_raw_str}

    return ToolCall(
        id=tc_id, name=name, arguments=args, arguments_raw=args_raw_str
    )


def _safe_completion_cost(response: Any) -> float | None:
    """``litellm.completion_cost`` raises for models without pricing
    data (Ollama, vLLM, custom). Treat as best-effort."""
    try:
        cost = litellm.completion_cost(completion_response=response)
    except Exception:
        return None
    if cost is None:
        return None
    try:
        return float(cost)
    except (TypeError, ValueError):
        return None


__all__ = [
    "Client",
    "CompletionChunk",
    "CompletionResult",
    "ToolCall",
    "Usage",
]
