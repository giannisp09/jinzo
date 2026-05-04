"""Observability — Langfuse + OpenTelemetry GenAI semconv + structlog.

Self-hosting is mandatory: trajectories may contain attacker-style
payloads, exploit code, target IPs, and incident data we cannot send
to a SaaS. LiteLLM → Langfuse is one-line
(``litellm.success_callback = ["langfuse"]``); OTel GenAI semconv is
opt-in experimental (``OTEL_SEMCONV_STABILITY_OPT_IN=
gen_ai_latest_experimental``); structlog handles in-process logs
(tech-stack.md §12; risk #15, #19).
"""
