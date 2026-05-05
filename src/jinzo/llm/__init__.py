"""LLM client layer.

Wraps LiteLLM behind ``jinzo.llm.Client`` — a thin internal interface
(``complete``, ``stream``, ``tool_call_round``) so a future swap to
direct provider SDKs does not ripple through the rest of the harness
(tech-stack.md §2). Native Ollama and vLLM bridging means local
inference is a model-string change.
"""

from jinzo.llm.client import (
    Client,
    CompletionChunk,
    CompletionResult,
    ToolCall,
    Usage,
)

__all__ = [
    "Client",
    "CompletionChunk",
    "CompletionResult",
    "ToolCall",
    "Usage",
]
