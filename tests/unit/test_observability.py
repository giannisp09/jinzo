"""Unit tests for ``jinzo.observability``."""

from __future__ import annotations

import io
import json
import logging

import litellm
import pytest
import structlog
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from jinzo.observability import (
    bind_run_context,
    bootstrap_observability,
    clear_run_context,
    configure_langfuse,
    configure_otel,
    configure_structlog,
    get_tracer,
    reset_observability_for_tests,
)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch):
    """Each test starts with a clean structlog/Langfuse state."""
    yield
    reset_observability_for_tests()


# ─── structlog ────────────────────────────────────────────────────


def test_structlog_emits_json_to_stream() -> None:
    buf = io.StringIO()
    configure_structlog(stream=buf, level=logging.DEBUG)
    log = structlog.get_logger("test")
    log.info("hello", k1="v1", n=7)

    line = buf.getvalue().strip()
    payload = json.loads(line)
    assert payload["event"] == "hello"
    assert payload["k1"] == "v1"
    assert payload["n"] == 7
    assert payload["level"] == "info"
    assert "ts" in payload  # ISO-8601 timestamp processor present


def test_bind_run_context_threads_into_log() -> None:
    buf = io.StringIO()
    configure_structlog(stream=buf, level=logging.DEBUG)
    log = structlog.get_logger("test")

    bind_run_context(trajectory_id="tr_abc", model="ollama_chat/x")
    log.info("session.start")
    clear_run_context()
    log.info("session.start")

    lines = [json.loads(line) for line in buf.getvalue().strip().splitlines()]
    assert lines[0]["trajectory_id"] == "tr_abc"
    assert lines[0]["model"] == "ollama_chat/x"
    assert "trajectory_id" not in lines[1]


def test_log_level_filters_below() -> None:
    buf = io.StringIO()
    configure_structlog(stream=buf, level=logging.WARNING)
    log = structlog.get_logger("test")
    log.info("info-event")
    log.warning("warn-event")
    output = buf.getvalue()
    assert "info-event" not in output
    assert "warn-event" in output


# ─── OpenTelemetry ────────────────────────────────────────────────


def test_configure_otel_installs_real_provider() -> None:
    configure_otel(force=True)
    provider = trace.get_tracer_provider()
    assert isinstance(provider, TracerProvider)


def test_get_tracer_emits_spans_with_gen_ai_attributes() -> None:
    """The agent loop sets ``gen_ai.*`` attributes on its run span;
    this confirms they survive into the SDK's span data."""
    configure_otel(force=True)
    exporter = InMemorySpanExporter()
    provider = trace.get_tracer_provider()
    assert isinstance(provider, TracerProvider)
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    tracer = get_tracer("test")
    with tracer.start_as_current_span("jinzo.agent.run") as span:
        span.set_attribute("gen_ai.operation.name", "chat")
        span.set_attribute("gen_ai.request.model", "ollama_chat/test")
        span.set_attribute("gen_ai.usage.input_tokens", 10)
        span.set_attribute("gen_ai.usage.output_tokens", 5)

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    attrs = dict(spans[0].attributes or {})
    assert attrs["gen_ai.operation.name"] == "chat"
    assert attrs["gen_ai.request.model"] == "ollama_chat/test"
    assert attrs["gen_ai.usage.input_tokens"] == 10
    assert attrs["gen_ai.usage.output_tokens"] == 5


def test_configure_otel_idempotent_unless_forced() -> None:
    configure_otel(force=True)
    first = trace.get_tracer_provider()
    configure_otel()  # should be a no-op
    assert trace.get_tracer_provider() is first


# ─── Langfuse ─────────────────────────────────────────────────────


def test_configure_langfuse_skipped_without_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    litellm.success_callback = []
    assert configure_langfuse() is False
    assert "langfuse" not in litellm.success_callback


def test_configure_langfuse_wires_callback_when_keys_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk_test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk_test")
    litellm.success_callback = []
    assert configure_langfuse() is True
    assert "langfuse" in litellm.success_callback
    # Idempotent: second call still returns True, callback list unchanged.
    assert configure_langfuse() is True
    assert litellm.success_callback.count("langfuse") == 1


# ─── Composite bootstrap ──────────────────────────────────────────


def test_bootstrap_observability_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    bootstrap_observability()
    bootstrap_observability()  # second call must not raise
    # Tracer provider is real after bootstrap.
    assert isinstance(trace.get_tracer_provider(), TracerProvider)
