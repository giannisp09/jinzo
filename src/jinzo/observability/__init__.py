"""Observability — Langfuse + OpenTelemetry GenAI semconv + structlog.

Self-hosting is mandatory: trajectories may contain attacker-style
payloads, exploit code, target IPs, and incident data we cannot send
to a SaaS. LiteLLM → Langfuse is one-line
(``litellm.success_callback = ["langfuse"]``); OTel GenAI semconv is
opt-in experimental (``OTEL_SEMCONV_STABILITY_OPT_IN=
gen_ai_latest_experimental``); structlog handles in-process logs
(tech-stack.md §12; risk #15, #19).

Public surface re-exported from :mod:`jinzo.observability.setup`.
"""

from jinzo.observability.setup import (
    SERVICE_NAME,
    SERVICE_VERSION,
    bind_run_context,
    bootstrap_observability,
    clear_run_context,
    configure_langfuse,
    configure_otel,
    configure_structlog,
    get_tracer,
    reset_observability_for_tests,
)

__all__ = [
    "SERVICE_NAME",
    "SERVICE_VERSION",
    "bind_run_context",
    "bootstrap_observability",
    "clear_run_context",
    "configure_langfuse",
    "configure_otel",
    "configure_structlog",
    "get_tracer",
    "reset_observability_for_tests",
]
