# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# packages/core/otel.py
"""OpenTelemetry tracing setup.

Provides "just enough" tracing for API + worker with automatic
correlation of run/step/device IDs as span attributes.
"""

from __future__ import annotations

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

from .logging_ctx import current_log_context
from .settings import get_settings
from .version import HEGEMONY_VERSION


def setup_tracing(service_name: str) -> None:
    """
    Initialize OpenTelemetry tracing.

    Exporter selection:
    - ``OTEL_EXPORTER_OTLP_ENDPOINT`` set -> export to that OTLP collector.
    - else ``OTEL_TRACES_EXPORTER=console`` -> print spans to stdout (opt-in).
    - otherwise -> no exporter: spans are still created for in-process
      correlation, but nothing is emitted.

    The console exporter prints every span as a multiline JSON blob, which
    floods logs with health-check / heartbeat / tick traffic, so it is opt-in
    rather than the default fallback.
    """
    settings = get_settings()

    resource = Resource.create(
        {
            "service.name": service_name,
            "service.version": HEGEMONY_VERSION,
            "deployment.environment": settings.environment,
        }
    )
    provider = TracerProvider(resource=resource)
    trace.set_tracer_provider(provider)

    endpoint = settings.otel_exporter_otlp_endpoint
    if endpoint:
        # Only import OTLP exporter if we're using it
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    elif settings.otel_traces_exporter.strip().lower() == "console":
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))


def get_tracer(name: str) -> trace.Tracer:
    """Get a tracer instance for creating spans."""
    return trace.get_tracer(name)


def add_context_to_span(span: trace.Span) -> None:
    """Add current log context as span attributes."""
    ctx = current_log_context()
    if ctx.run_id:
        span.set_attribute("hegemony.run_id", ctx.run_id)
    if ctx.step_id:
        span.set_attribute("hegemony.step_id", ctx.step_id)
    if ctx.step_run_id:
        span.set_attribute("hegemony.step_run_id", ctx.step_run_id)
    if ctx.device_id:
        span.set_attribute("hegemony.device_id", ctx.device_id)
