"""``jinzo.llm.Client`` — LiteLLM wrapper.

Provides ``complete``, ``stream``, and ``tool_call_round`` over the
LiteLLM Python SDK with tool-call normalisation, structured outputs,
streaming, and provider-feature probes. Native Ollama and vLLM
bridging means local inference is a config-string change
(tech-stack.md §2).
"""
