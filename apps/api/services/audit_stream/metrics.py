# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""OpenTelemetry metrics of the audit stream.

The counters move as the dispatcher records outcomes. The gauges read a
snapshot the lease holder refreshes from the database at most every
:data:`STATUS_REFRESH_SECONDS`; an instance without the lease reports no sinks,
so each sink has one series however many API instances run. The snapshot
expires with the lease: an instance whose passes fail or hang stops claiming
the lease once it would have run out, and reports nothing after that.

Instruments (Prometheus names, as an OpenTelemetry collector's Prometheus
exporter writes them, in brackets):

- ``hegemony.audit_stream.lag`` (``hegemony_audit_stream_lag``): numbered
  entries an enabled sink has not received yet, per sink.
- ``hegemony.audit_stream.sinks`` (``hegemony_audit_stream_sinks``): sinks per
  state, ``healthy``, ``retrying``, ``failing`` or ``disabled``.
- ``hegemony.audit_stream.leader`` (``hegemony_audit_stream_leader``): 1 on
  the instance holding the lease.
- ``hegemony.audit_stream.delivered`` (``hegemony_audit_stream_delivered_total``):
  entries receivers confirmed, per sink.
- ``hegemony.audit_stream.failures`` (``hegemony_audit_stream_failures_total``):
  failed attempts, per sink, with ``failure.permanent``.
- ``hegemony.audit_stream.missed`` (``hegemony_audit_stream_missed_total``):
  entries retention deleted before a sink received them, per sink.

Every metric is a no-op unless ``OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`` is set
(:func:`packages.core.otel.setup_metrics`). Sink names are labels: an
administrator names sinks, never an organization, so they hold no tenant data.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

from packages.core.enums import AuditSinkStatus

#: Shortest time between two refreshes of the gauges' snapshot.
STATUS_REFRESH_SECONDS = 15.0
#: The ``sink.state`` of a sink that is turned off.
DISABLED = "disabled"
STATES: tuple[str, ...] = (*(status.value for status in AuditSinkStatus), DISABLED)


@dataclass(frozen=True, slots=True)
class SinkStatus:
    """What the gauges report for one sink."""

    name: str
    sink_type: str
    enabled: bool
    status: str
    lag: int

    @property
    def state(self) -> str:
        """``disabled`` for a sink that is off, else its delivery status."""
        return self.status if self.enabled else DISABLED


class _Snapshot:
    def __init__(self) -> None:
        self.leader = False
        self.sinks: tuple[SinkStatus, ...] = ()
        # time.monotonic() deadlines: the leader claim lasts until the lease
        # this instance last confirmed runs out, the sink figures until they
        # are too old to trust. A pass that fails or hangs stops renewing them.
        self.leader_until = 0.0
        self.sinks_until = 0.0

    def current(self) -> tuple[bool, tuple[SinkStatus, ...] | None]:
        """The leader claim, and the sinks while their figures are fresh (else None)."""
        now = time.monotonic()
        leader = self.leader and now < self.leader_until
        return leader, self.sinks if leader and now < self.sinks_until else None


_snapshot = _Snapshot()


def confirm_leader(valid_for: float) -> None:
    """Report this instance as lease holder for ``valid_for`` more seconds."""
    _snapshot.leader = True
    _snapshot.leader_until = time.monotonic() + valid_for


def publish(*, leader: bool, sinks: Sequence[SinkStatus] = (), valid_for: float = 0.0) -> None:
    """Replace what the gauges report: the lease holder's view, or nothing.

    With ``leader`` the sinks are reported for ``valid_for`` seconds, and only
    while the leader claim from :func:`confirm_leader` lasts.
    """
    if not leader:
        _snapshot.leader = False
        _snapshot.leader_until = 0.0
        _snapshot.sinks = ()
        _snapshot.sinks_until = 0.0
        return
    _snapshot.sinks = tuple(sinks)
    _snapshot.sinks_until = time.monotonic() + valid_for


def _labels(name: str, sink_type: str) -> dict[str, str]:
    return {"sink.name": name, "sink.type": sink_type}


def _observe_lag(_options: CallbackOptions) -> Iterable[Observation]:
    _leader, sinks = _snapshot.current()
    for sink in sinks or ():
        if sink.enabled:
            yield Observation(sink.lag, _labels(sink.name, sink.sink_type))


def _observe_sinks(_options: CallbackOptions) -> Iterable[Observation]:
    _leader, sinks = _snapshot.current()
    if sinks is None:
        # Not the lease holder, or figures too old: report no counts rather
        # than zeros that would read as "nothing failing".
        return
    counts = dict.fromkeys(STATES, 0)
    for sink in sinks:
        counts[sink.state] = counts.get(sink.state, 0) + 1
    for state, count in counts.items():
        yield Observation(count, {"sink.state": state})


def _observe_leader(_options: CallbackOptions) -> Iterable[Observation]:
    leader, _sinks = _snapshot.current()
    yield Observation(1 if leader else 0)


_meter = metrics.get_meter("hegemony.audit_stream")
_meter.create_observable_gauge(
    "hegemony.audit_stream.lag",
    callbacks=[_observe_lag],
    unit="{entry}",
    description="Numbered audit entries an enabled sink has not received yet",
)
_meter.create_observable_gauge(
    "hegemony.audit_stream.sinks",
    callbacks=[_observe_sinks],
    unit="{sink}",
    description="Audit sinks per state: healthy, retrying, failing or disabled",
)
_meter.create_observable_gauge(
    "hegemony.audit_stream.leader",
    callbacks=[_observe_leader],
    description="1 on the API instance that holds the audit stream lease",
)
_delivered = _meter.create_counter(
    "hegemony.audit_stream.delivered",
    unit="{entry}",
    description="Audit entries receivers confirmed",
)
_failures = _meter.create_counter(
    "hegemony.audit_stream.failures",
    unit="{failure}",
    description="Failed delivery attempts to audit sinks",
)
_missed = _meter.create_counter(
    "hegemony.audit_stream.missed",
    unit="{entry}",
    description="Audit entries retention deleted before a sink received them",
)


def record_delivered(name: str, sink_type: str, count: int) -> None:
    """Count entries a sink's receiver confirmed."""
    if count > 0:
        _delivered.add(count, _labels(name, sink_type))


def record_failure(name: str, sink_type: str, *, permanent: bool) -> None:
    """Count one failed attempt; ``permanent`` when it put the sink in ``failing``."""
    _failures.add(1, {**_labels(name, sink_type), "failure.permanent": permanent})


def record_missed(name: str, sink_type: str, count: int) -> None:
    """Count entries retention deleted before the sink received them."""
    if count > 0:
        _missed.add(count, _labels(name, sink_type))
