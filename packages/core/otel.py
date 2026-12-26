# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# packages/core/otel.py
"""OpenTelemetry tracing and metrics setup.

Provides "just enough" tracing for API + worker with automatic
correlation of run/step/device IDs as span attributes, and an optional
metrics export for the instruments the processes create.
"""

from __future__ import annotations

import os
import socket

from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

from .logging_ctx import current_log_context
from .settings import get_settings
from .version import HEGEMONY_VERSION


def _resource(service_name: str) -> Resource:
    # One instance id per process, so two replicas of a service report
    # separate series rather than overwriting each other's.
    return Resource.create(
        {
            "service.name": service_name,
            "service.instance.id": f"{socket.gethostname()}-{os.getpid()}",
            "service.version": HEGEMONY_VERSION,
            "deployment.environment": get_settings().environment,
        }
    )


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
    provider = TracerProvider(resource=_resource(service_name))
    trace.set_tracer_provider(provider)

    endpoint = settings.otel_exporter_otlp_endpoint
    if endpoint:
        # Only import OTLP exporter if we're using it
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    elif settings.otel_traces_exporter.strip().lower() == "console":
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))


def setup_metrics(service_name: str) -> bool:
    """Export metrics over OTLP/HTTP when ``OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`` is set.

    Without it no meter provider is installed, so every instrument a process
    creates stays a no-op and costs nothing. The export interval follows
    ``OTEL_METRIC_EXPORT_INTERVAL`` (milliseconds, 60000 by default), as the
    OpenTelemetry SDK reads it. Returns whether metrics are exported.
    """
    endpoint = get_settings().otel_exporter_otlp_metrics_endpoint
    if not endpoint:
        return False
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

    reader = PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=endpoint))
    metrics.set_meter_provider(
        MeterProvider(resource=_resource(service_name), metric_readers=[reader])
    )
    return True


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
