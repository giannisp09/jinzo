"""Observability bootstrap — structlog + OTel + Langfuse callback.

Three layers wired by :func:`bootstrap_observability`:

* **structlog** — JSON to stdout, ISO-8601 UTC timestamps, contextvars
  binding so ``trajectory_id`` / ``run_id`` flows through nested calls.
* **OpenTelemetry** — a real :class:`TracerProvider` so ``get_tracer``
  returns spans with ``gen_ai.*`` semantic-convention attributes
  (opt-in experimental, gated by
  ``OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_latest_experimental``). If
  ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set, an OTLP HTTP/protobuf
  exporter is attached.
* **Langfuse** — LiteLLM ``success_callback`` is appended only when
  ``LANGFUSE_PUBLIC_KEY`` and ``LANGFUSE_SECRET_KEY`` are present.
  Self-hosting is mandatory; this is just the wire.

The function is idempotent and safe to call from the CLI, tests, or
a future server bootstrap (tech-stack.md §12).
"""

from __future__ import annotations

import logging
import os
import sys
from typing import TYPE_CHECKING, TextIO

import litellm
import structlog
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider

if TYPE_CHECKING:
    from opentelemetry.trace import Tracer


SERVICE_NAME = "jinzo"
SERVICE_VERSION = "0.0.0"
_TRACER_PROVIDER_INSTALLED = False
_LANGFUSE_ENABLED = False


# ─── structlog ────────────────────────────────────────────────────


def configure_structlog(
    *, level: int = logging.INFO, stream: TextIO | None = None
) -> None:
    """Send all in-process logs to a stream as JSON (default: stderr).

    Stderr keeps logs out of the way of the CLI's Rich-formatted user
    output on stdout, which is the conventional Unix split. Pass
    ``stream=sys.stdout`` (or any file-like) to override; in tests,
    pass an :class:`io.StringIO` to capture the JSON.

    Uses contextvars-based binding so a single
    ``structlog.contextvars.bind_contextvars(trajectory_id=...)`` at
    the start of a run threads the ID through every subsequent log
    call without explicit passing.
    """
    target = stream if stream is not None else sys.stderr
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True, key="ts"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(file=target),
        cache_logger_on_first_use=True,
    )


def bind_run_context(**kv: str | int | float | bool) -> None:
    """Attach key/value pairs to every subsequent structlog event.

    Typically called once at the top of a run with ``trajectory_id``,
    ``model``, ``task_id``. Use :func:`clear_run_context` at run end.
    """
    structlog.contextvars.bind_contextvars(**kv)


def clear_run_context() -> None:
    """Drop all contextvars bindings (paired with :func:`bind_run_context`)."""
    structlog.contextvars.clear_contextvars()


# ─── OpenTelemetry ────────────────────────────────────────────────


def configure_otel(
    *,
    service_name: str = SERVICE_NAME,
    service_version: str = SERVICE_VERSION,
    otlp_endpoint: str | None = None,
    force: bool = False,
) -> None:
    """Install a :class:`TracerProvider`.

    If ``otlp_endpoint`` (or ``OTEL_EXPORTER_OTLP_ENDPOINT``) is set,
    an OTLP HTTP/protobuf exporter is attached via a batch span
    processor. Otherwise spans are emitted to a no-op processor — the
    SDK is still installed so ``get_tracer`` returns real (not proxy)
    spans, which lets us assert ``gen_ai.*`` attributes in tests.
    """
    global _TRACER_PROVIDER_INSTALLED  # noqa: PLW0603
    if _TRACER_PROVIDER_INSTALLED and not force:
        return

    resource = Resource.create(
        {
            "service.name": service_name,
            "service.version": service_version,
        }
    )
    provider = TracerProvider(resource=resource)

    endpoint = otlp_endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if endpoint:
        # Lazy import — keeps the OTLP HTTP exporter optional at import time.
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (  # noqa: PLC0415
            OTLPSpanExporter,
        )
        from opentelemetry.sdk.trace.export import BatchSpanProcessor  # noqa: PLC0415

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))

    trace.set_tracer_provider(provider)
    _TRACER_PROVIDER_INSTALLED = True


def get_tracer(name: str = SERVICE_NAME) -> Tracer:
    """Get a tracer; safe to call before :func:`configure_otel`
    (returns a NoOp tracer in that case)."""
    return trace.get_tracer(name, SERVICE_VERSION)


# ─── Langfuse ─────────────────────────────────────────────────────


def _langfuse_callback_works() -> bool:
    """Pre-flight LiteLLM's LangFuseLogger init.

    LiteLLM instantiates LangFuseLogger lazily on the first model
    call, so a version skew between litellm and the langfuse SDK
    surfaces as a crash inside the first turn rather than at boot.
    We import + construct the logger here so any incompatibility
    fails *before* the callback is registered; the caller logs and
    falls back to "no langfuse".
    """
    try:
        from litellm.integrations.langfuse.langfuse import (  # noqa: PLC0415
            LangFuseLogger,
        )

        LangFuseLogger()  # type: ignore[no-untyped-call]
    except Exception:
        return False
    return True


def configure_langfuse() -> bool:
    """Wire LiteLLM → Langfuse success callback, if env keys are present
    and the SDKs on disk are mutually compatible.

    Returns ``True`` iff the callback was installed. No-op otherwise so
    Jinzo runs against any LLM provider with zero observability config.
    """
    global _LANGFUSE_ENABLED  # noqa: PLW0603
    if _LANGFUSE_ENABLED:
        return True
    have_keys = bool(
        os.environ.get("LANGFUSE_PUBLIC_KEY")
        and os.environ.get("LANGFUSE_SECRET_KEY")
    )
    if not have_keys:
        return False
    if not _langfuse_callback_works():
        # Swallow rather than crash: the user's LangFuse keys are set
        # but the installed SDK pair is incompatible. Surfacing this as
        # a structlog warning lets the operator see it without losing
        # the run.
        structlog.get_logger().warning(
            "langfuse.callback.disabled",
            reason="litellm/langfuse SDK incompatibility",
            hint="check `uv pip show litellm langfuse` versions",
        )
        return False
    callbacks = list(getattr(litellm, "success_callback", []) or [])
    if "langfuse" not in callbacks:
        callbacks.append("langfuse")
        litellm.success_callback = callbacks
    _LANGFUSE_ENABLED = True
    return True


# ─── Composite bootstrap ──────────────────────────────────────────


def bootstrap_observability(
    *,
    log_level: int = logging.INFO,
    otlp_endpoint: str | None = None,
) -> None:
    """One-shot setup for the CLI / test / server bootstrap path.

    Idempotent. Order matters: structlog first so OTel/Langfuse setup
    messages are JSON-encoded; OTel before Langfuse because
    LiteLLM's Langfuse callback may emit OTel spans.
    """
    configure_structlog(level=log_level)
    configure_otel(otlp_endpoint=otlp_endpoint)
    configure_langfuse()


def reset_observability_for_tests() -> None:
    """Test helper — drop our wiring flags so the next call to
    :func:`bootstrap_observability` re-runs.

    OTel's global tracer provider is monotonic in the public API; this
    helper toggles our install flag and strips the Langfuse callback,
    but the OTel provider itself is replaced via
    ``configure_otel(force=True)`` rather than mutated directly.
    """
    global _TRACER_PROVIDER_INSTALLED, _LANGFUSE_ENABLED  # noqa: PLW0603
    _TRACER_PROVIDER_INSTALLED = False
    _LANGFUSE_ENABLED = False
    callbacks = list(getattr(litellm, "success_callback", []) or [])
    litellm.success_callback = [c for c in callbacks if c != "langfuse"]
    structlog.contextvars.clear_contextvars()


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
