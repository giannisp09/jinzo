"""Message and turn data structures used by the agent loop.

Pydantic models for prompt assembly, model output parsing, and
tool-call/result rounds. Designed to be LiteLLM-shape-compatible at the
boundary so a future swap to direct provider SDKs does not ripple
through the harness (tech-stack.md §2, §3).
"""
