"""LLM client layer.

Wraps LiteLLM behind ``jinzo.llm.Client`` — a thin internal interface
(``complete``, ``stream``, ``tool_call_round``) so a future swap to
direct provider SDKs does not ripple through the rest of the harness
(tech-stack.md §2).
"""
