# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow execution activities for Temporal.

These activities are called by the FlowExecutionWorkflow to:
- Execute step handlers
- Persist step status
- Record events and artifacts
- Dispatch notifications
"""

import asyncio
import contextlib
import copy
import itertools
import json
import logging
import re
import socket
import time
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, TypeAlias, TypedDict, cast

if TYPE_CHECKING:  # imported lazily at runtime, like the rest of egress_enforcement
    from .egress_enforcement import StepEgress
    from .egress_evidence import EgressPolicyRecord
    from .step_run_context import StepRunBinding

import httpx
from temporalio import activity

from hegemony_step_sdk import InvalidConfigError
from packages.core import add_context_to_span, bind_log_context, get_settings, get_tracer
from packages.core.approval_providers import approval_options
from packages.core.enums import ArtifactKind, MonitorStatus, StepStatus

# Metrics imports
try:
    from opentelemetry import metrics

    _meter = metrics.get_meter(__name__)
    _http_request_duration = _meter.create_histogram(
        name="http.client.request.duration",
        description="HTTP client request duration in seconds",
        unit="s",
    )
    _http_request_count = _meter.create_counter(
        name="http.client.request.total",
        description="Total HTTP client requests",
    )
    _METRICS_ENABLED = True
except Exception:
    _METRICS_ENABLED = False

# All step handlers (including the monitor.* family) come from the installed
# hegemony-steps-* namespace wheels, loaded via the entry-point group on first
# registry access. MonitorManager itself stays host-side (monitor_handlers.py),
# reached lazily where cancellation/cleanup needs it.
from packages.core.retry_after import rate_limit_wait
from packages.core.step_handlers import registry as step_handler_registry
from packages.core.step_handlers.registry import (
    builds_images,
    handler_run_timeout_seconds,
    has_platform_api_access,
    is_container_backed_handler,
)

# Import shared API utilities
from .api_connectivity import get_tracker
from .api_utils import internal_auth
from .handler_registry import HandlerContext, resolve_target_devices_for_roles
from .secret_registry import install_log_redaction, install_resolver_observer
from .ssh_transport import connection_registry
from .step_handlers.services import WorkerHandlerServices

# Stateless services binding shared by all step executions.
_handler_services = WorkerHandlerServices()

# Every secret()/file() template resolution registers its value in the
# step-scoped secret registry, so the emit callback and artifact persistence
# above can redact used secrets from everything the step writes, and the
# worker's log masks them in every record a step's code or its libraries log.
install_resolver_observer()
install_log_redaction()

logger = logging.getLogger(__name__)
tracer = get_tracer(__name__)

JsonScalar: TypeAlias = str | int | float | bool | None
JsonValue: TypeAlias = JsonScalar | dict[str, "JsonValue"] | list["JsonValue"]
# Use Any for Temporal-serialized dicts: the recursive JsonValue type causes
# ForwardRef resolution failures in Temporal's value_to_type converter when
# config contains nested structures like list[dict] (e.g., inline files).
JsonDict: TypeAlias = dict[str, Any]

APPROVAL_NOTIFICATION_TITLE_PARAM = "notification_title_template"
APPROVAL_NOTIFICATION_BODY_PARAM = "notification_body_template"


def _reference_resolution_failure(exc: Exception) -> tuple[str, str]:
    """Return a safe user-facing `(summary, error)` for template resolution.

    We intentionally do NOT surface the raw exception string because it may
    contain secret refs, backend paths, or template source. The nested config
    path (e.g. `config.commands`) is safe and materially helps the user.
    """
    from jinja2 import TemplateSyntaxError, UndefinedError

    template_path = getattr(exc, "template_path", None)
    location = f" in {template_path}" if isinstance(template_path, str) else ""

    if isinstance(exc, TemplateSyntaxError):
        return (
            "Template syntax error",
            f"Template syntax error{location}. Check worker logs for details.",
        )

    if isinstance(exc, UndefinedError):
        return (
            "Template variable is undefined",
            f"Template variable is undefined{location}. Check worker logs for details.",
        )

    return (
        "Reference resolution failed",
        f"Template or secret reference resolution failed{location}. Check worker logs for details.",
    )


_RUN_FLOW_HANDLER = "flow.run"

# Container options that defeat network-level egress enforcement (a privileged
# or host-networked container can bypass or rewrite the sandbox firewall).
# Mirrors the API admission gate's _RUN_CONTAINER_HOST_ACCESS_FIELDS.
_CONTAINER_HOST_ACCESS_FIELDS = (
    "network_mode",
    "attach_docker_socket",
    "privileged",
    "pid_mode",
    "extra_mounts",
)


def _container_host_access_enabled(config: dict[str, Any]) -> list[str]:
    """Names of host-access options actually enabled in a container config."""
    enabled: list[str] = []
    for option in _CONTAINER_HOST_ACCESS_FIELDS:
        value = config.get(option)
        if option in ("attach_docker_socket", "privileged"):
            if value is True:
                enabled.append(option)
        elif option == "extra_mounts":
            if isinstance(value, list) and any(
                isinstance(item, str) and item.strip() for item in value
            ):
                enabled.append(option)
        elif isinstance(value, str) and value.strip():
            enabled.append(option)
    return enabled


def _step_may_use_managed_state(config: dict[str, Any]) -> bool:
    """Whether a platform-API handler's step may call the API for managed state.

    ``platform_api_access`` is declared per handler, but managed state is the
    only reason such a container calls the API, and a step picks it with its
    ``state`` option (``managed`` unless set). A step that keeps its state in
    its own backend, or none, gets no token, so its container gets no route
    to the API either. A step without the option keeps the route: ``tf.apply``
    takes the choice from its plan step's output, which only the handler
    reads, after the network is set up.

    This reads the ``tf.*`` handlers' ``state`` option for every handler that
    declares ``platform_api_access``. A future handler whose ``state`` means
    something else needs a per-handler SDK predicate instead (a follow-up).
    """
    state = config.get("state")
    return state is None or state == "" or state == "managed"


def _step_takes_source_links(config: dict[str, Any]) -> bool:
    """Whether the step takes a file-repository source by download link.

    Its container then fetches each file from the API itself (``/dl/``), with
    a link that opens that one file, so it needs a route to the API endpoint
    whatever the handler. Read from the same ``sources`` setting the API
    pinned the run's sources from.
    """
    sources = config.get("sources")
    if not isinstance(sources, list):
        return False
    return any(
        isinstance(entry, dict) and entry.get("kind") == "file" and entry.get("delivery") == "link"
        for entry in sources
    )


async def _prepare_container_egress(
    network_policy: JsonDict | None,
    config: dict[str, Any],
    emit: Callable[..., Awaitable[Any]] | None = None,
    step_identity: str = "",
    platform_api: bool = False,
) -> tuple["StepEgress", "EgressPolicyRecord | None", str | None]:
    """Resolve and enforce a container step's effective egress policy.

    Returns ``(step_egress, record, error)``: the network and hardware address
    the handler must launch with (an empty :class:`StepEgress` for none) and
    the policy it launches under as it was enforced, for the step's evidence;
    or a user-facing error when the policy cannot be guaranteed — the caller
    fails the step without launching anything (fail closed, see
    docs/architecture/container-sandbox.md#enforcement), and there is no record.
    That includes a policy that cannot even be *resolved*: an unrecognised mode
    is refused rather than resolved to something permissive, and a stored
    definition carrying one can never become valid, so it has to surface as a
    failed step rather than as an exception Temporal would retry.
    """
    from packages.core.egress import resolve_effective_egress

    from .egress_enforcement import EgressEnforcementError, StepEgress, prepare_step_egress
    from .egress_evidence import EgressPolicyRecord, declared_by

    platform_api_rule = ""
    try:
        effective = resolve_effective_egress(network_policy, config)
        if (platform_api and _step_may_use_managed_state(config)) or _step_takes_source_links(
            config
        ):
            # The step's container calls the platform API (managed state, or
            # download links for source files) with a token limited to that
            # step: let it reach the API endpoint.
            from packages.core.egress import with_platform_endpoint

            from .step_handlers.state_backend import sandbox_api_egress_rule

            rule = sandbox_api_egress_rule()
            widened = with_platform_endpoint(effective, rule)
            if widened != effective:
                effective, platform_api_rule = widened, rule
    except ValueError as exc:
        return StepEgress(), None, str(exc)
    sources = declared_by(network_policy, config)
    if effective.is_open:
        record = EgressPolicyRecord(effective, sources, "none")
        return StepEgress(), record, None
    # Host access is checked BEFORE the network_disabled shortcut: disabling
    # networking narrows what the container can *dial*, but says nothing about
    # a mounted daemon socket. A "network-disabled" container holding
    # /var/run/docker.sock (attach_docker_socket, or the same path via
    # extra_mounts) is root over the sandbox daemon and can start a sibling
    # container with any networking it likes — the policy would be enforced
    # on paper and bypassed in fact.
    host_access = _container_host_access_enabled(config)
    if host_access:
        return (
            StepEgress(),
            None,
            (
                "egress policy cannot be enforced for a container with host-access "
                f"options ({', '.join(sorted(host_access))}); make the egress policy open "
                "(the flow's, and the step's own if it sets one) or drop the host-access options"
            ),
        )
    if config.get("network_disabled") is True:
        # A container with no network at all is at least as narrow as any
        # policy — nothing to enforce.
        record = EgressPolicyRecord(
            effective, sources, "network_disabled", platform_api_rule=platform_api_rule
        )
        return StepEgress(), record, None
    try:
        step_egress = await prepare_step_egress(effective, emit, step_identity)
    except EgressEnforcementError as exc:
        return StepEgress(), None, str(exc)
    # Recorded from what enforcement returned: whether the container gets a
    # network, and the rules programmed for it.
    if step_egress.network == "none":
        record = EgressPolicyRecord(
            effective, sources, "no_network", platform_api_rule=platform_api_rule
        )
    else:
        record = EgressPolicyRecord(
            effective,
            sources,
            "sandbox_firewall",
            enforced_rules=step_egress.rules,
            platform_api_rule=platform_api_rule,
        )
    return step_egress, record, None


def _image_build_network(
    network_policy: JsonDict | None, config: dict[str, Any]
) -> tuple[str, "EgressPolicyRecord | None", str | None]:
    """The network an image build's RUN instructions get, or a user-facing error.

    A build launches no container of its own on a policy network: BuildKit
    runs its RUN instructions, and the egress chains cannot hold those to
    allow rules. So the build gets the sandbox's default network only when
    the step's effective policy is open (open mode, no deny rules), and no
    network at all otherwise, which is at least as narrow as any policy.
    Nothing is provisioned on the sandbox for it. An unresolvable policy is
    refused, as for every container step (fail closed).

    Returns ``(network, record, error)``, ``record`` being the policy for the
    step's evidence, as for :func:`_prepare_container_egress`.
    """
    from packages.core.egress import resolve_effective_egress

    from .egress_evidence import EgressPolicyRecord, declared_by
    from .step_handlers.docker_config import BUILD_NETWORK_DEFAULT, BUILD_NETWORK_NONE

    try:
        effective = resolve_effective_egress(network_policy, config)
    except ValueError as exc:
        return BUILD_NETWORK_NONE, None, str(exc)
    sources = declared_by(network_policy, config)
    if effective.is_open:
        return BUILD_NETWORK_DEFAULT, EgressPolicyRecord(effective, sources, "none"), None
    return BUILD_NETWORK_NONE, EgressPolicyRecord(effective, sources, "no_network"), None


async def _read_step_egress_baseline(step_egress: "StepEgress") -> list[tuple[int, str]] | None:
    """Counter snapshot taken before the step runs (best-effort, never raises).

    Only needed on the shared-chain path. Policy chains are only rebuilt when
    their rules change, so their counters are cumulative and shared by every
    step under that policy, and differencing this baseline against a post-step
    read is the closest that path gets to per-step numbers. A step holding its
    own address is counted by its own chain instead — flushed at install, so
    there is nothing to subtract and one fewer sandbox round-trip per step.
    A step whose chain the daemon rejected comes back with no address and the
    rejection in ``accounting_error`` (see ``prepare_step_egress``), so it
    takes this path like any other identity-less step.
    """
    if step_egress.network in ("", "none") or step_egress.mac:
        return None
    from .egress_enforcement import collect_egress_counters

    try:
        return await collect_egress_counters(step_egress.network)
    except Exception as exc:
        logger.warning(f"Egress counter baseline failed for {step_egress.network}: {exc}")
        return None


async def _emit_step_egress_report(
    step_egress: "StepEgress",
    emit,
    baseline: list[tuple[int, str]] | None = None,
    secret_values: "set[str] | None" = None,
) -> JsonDict | None:
    """Post-step egress observability (best-effort, never fails the step).

    Reads this step's packet counters off the sandbox daemon and surfaces them
    as a run event — so a connection the policy dropped shows up as "N
    packet(s) dropped" in the step's event stream instead of a silent timeout.
    "" (no policy network) and "none" (deny-all — no rules exist) have nothing
    to report.

    A step that holds its own MAC on the policy network is read from its own
    accounting chain, and the read retires that chain. Otherwise the numbers
    come from the chain the policy network shares: the ``baseline`` is
    subtracted so they at least cover the step's own window, and the report
    says plainly that concurrent steps are counted in them too. When that is
    because the daemon rejected the step's own chain at launch, the report
    also says so, and why (``StepEgress.accounting_error``) — never the
    "restarted since assertion?" reading that an empty per-step chain used
    to produce.

    Returns the structured attrs it emitted, or None when there was nothing to
    report. The caller persists them beyond the event stream — a run's events
    are for watching it happen, and this is also the record you go back to
    afterwards.
    """
    if step_egress.network in ("", "none"):
        return None
    from .egress_enforcement import (
        collect_container_egress_counters,
        collect_egress_counters,
        format_egress_report,
        subtract_egress_counters,
    )

    per_container = bool(step_egress.mac)
    try:
        counters = (
            await collect_container_egress_counters(step_egress.network, step_egress.mac)
            if per_container
            else subtract_egress_counters(
                baseline, await collect_egress_counters(step_egress.network)
            )
        )
    except Exception as exc:
        logger.warning(f"Egress counter collection failed for {step_egress.network}: {exc}")
        return None
    if counters is None:
        return None
    message, attrs = format_egress_report(
        step_egress.network,
        counters,
        per_container=per_container,
        accounting_error=step_egress.accounting_error,
    )
    if per_container:
        message, attrs = _with_denied_destinations(step_egress, message, attrs)
    # The emit callback redacts on its way out; this log line is the worker's
    # own file and must not be the one copy that leaks a secret-derived
    # destination.
    from .secret_registry import redact_text

    logger.info(redact_text(message, secret_values) if secret_values else message)
    with contextlib.suppress(Exception):
        await emit(message, None, attrs)
    return attrs


def _with_denied_destinations(
    step_egress: "StepEgress", message: str, attrs: JsonDict
) -> tuple[str, JsonDict]:
    """Fold the NFLOG stream's sampled denials into the step's report.

    Best-effort: no sidecar, no mounted stream, or no samples for this step
    all leave the counter-only report untouched. When samples exist they are
    labelled *sampled* in both prose and attrs — the NFLOG rule sits behind a
    rate limit, so these numbers legitimately disagree with the exact
    rule counters and must never be read as a recount of them.
    """
    from .egress_enforcement import nflog_prefix
    from .egress_nflog import format_denied_destinations, read_step_denied_destinations

    try:
        denied = read_step_denied_destinations(
            nflog_prefix(step_egress.network, step_egress.mac), step_egress.enforced_at
        )
    except Exception as exc:
        logger.warning(f"Egress NFLOG read failed for {step_egress.network}: {exc}")
        return message, attrs
    if denied is None:
        return message, attrs
    attrs = {**attrs, "egress_denied_destinations": denied, "egress_denied_log": "sampled"}
    if denied:
        message = (
            f"{message[:-1] if message.endswith('.') else message}; "
            f"denied destinations (sampled): {format_denied_destinations(denied)}."
        )
    return message, attrs


async def _emit_worker_egress_report(
    emit, secret_values: "set[str] | None" = None
) -> JsonDict | None:
    """Worker-side analog of :func:`_emit_step_egress_report` (best-effort).

    Surfaces the connections the flow policy's worker gate vetted during
    this step (device dials, probes, monitor targets — recorded by
    ``egress_gate``): refusals and passes both, so a refused dial is as
    visible as a container step's dropped packets and an allowed one as its
    accepted counters. No gate activity = no event.

    Returns the structured attrs it emitted, or None when the gate saw
    nothing.
    """
    from .egress_gate import (
        current_step_egress_allowed,
        current_step_egress_denials,
        format_worker_egress_report,
    )

    denials = current_step_egress_denials()
    allowed = current_step_egress_allowed()
    if not denials and not allowed:
        return None
    message, attrs = format_worker_egress_report(denials, allowed)
    # Same reason as the step report: a worker-dial denial names the
    # destination it refused, and destinations can come from resolved secrets.
    from .secret_registry import redact_text

    logger.info(redact_text(message, secret_values) if secret_values else message)
    with contextlib.suppress(Exception):
        await emit(message, None, attrs)
    return attrs


#: How long a step may spend saying which hosts it refused. The events are
#: sent after the handler, inside the activity's 30 s margin over the step's
#: timeout, and each POST may wait for the HTTP client's own 10 s.
_HOST_KEY_REFUSALS_TIMEOUT_SECONDS = 10.0


async def _emit_host_key_refusals(step_run: "StepRunBinding", emit) -> None:
    """Say on the run which hosts the step refused for their SSH host key (best-effort).

    One event per refused host, with the message its connections failed with.
    A handler may report a refused connection only as a failed device, so
    without these the reason could be found only in the step's artifacts.
    One event too per exempt host whose changed key the step accepted, so the
    change is never silent. Redacted by ``emit`` like every
    progress event: a host can come from a resolved secret. A slow API drops
    the events not sent in time rather than time out a step that has finished.
    """
    from .host_key_trust import step_events

    events = step_events(step_run)
    sent = 0

    async def _send_all() -> None:
        nonlocal sent
        for message, attrs in events:
            with contextlib.suppress(Exception):
                await emit(message, None, attrs)
            sent += 1

    try:
        await asyncio.wait_for(_send_all(), timeout=_HOST_KEY_REFUSALS_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning(
            "Saying which hosts step %s refused for their SSH host key took over %s s; "
            "%d of %d event(s) not sent",
            step_run.step_id,
            _HOST_KEY_REFUSALS_TIMEOUT_SECONDS,
            len(events) - sent,
            len(events),
        )


def _with_egress_metrics(
    metrics: JsonDict | None, step_attrs: JsonDict | None, worker_attrs: JsonDict | None
) -> JsonDict:
    """The handler's metrics plus a small ``egress`` summary.

    Deliberately totals only. ``StepOutput.metrics`` is passed verbatim as the
    attrs of the "Step completed" event *and* stored in ``StepRun.result_json``,
    so anything put here is written twice per step; the per-rule detail lives
    in the report event and its artifact, which are written once each.

    ``dropped``/``refused`` being non-zero is the signal worth having on the
    step itself — it is what makes "this step was throttled by its egress
    policy" answerable across a run without opening any of them.
    """
    summary: JsonDict = {}
    if step_attrs:
        summary["scope"] = step_attrs["egress_scope"]
        summary["dropped"] = step_attrs["egress_packets_dropped"]
        summary["accepted"] = step_attrs["egress_packets_accepted"]
    if worker_attrs:
        summary["refused"] = worker_attrs["egress_connections_refused"]
        summary["allowed"] = worker_attrs.get("egress_connections_allowed", 0)
    if not summary:
        return dict(metrics or {})
    # Copied rather than mutated: the handler's own dict is its to own, and a
    # handler that kept a reference would otherwise see this appear in it.
    return {**(metrics or {}), "egress": summary}


async def _save_egress_artifacts(
    step_input: "StepInput",
    step_attrs: JsonDict | None,
    worker_attrs: JsonDict | None,
    secret_values: "set[str] | None" = None,
) -> None:
    """Persist the full egress accounting as run artifacts (best-effort).

    The same data the report event carries, kept somewhere an investigation
    can find it: run events are a stream you watch, and the question "what did
    this step's policy actually do" is usually asked long after. Failing here
    must never cost the step, which has already finished either way.

    Redacted on the same terms as evidence. A worker-side refusal names the
    destination it refused, and a destination can come from a resolved secret
    — the report event is already redacted on its way out
    (``emit_progress_callback``), and an artifact of the same data must not be
    the one copy that is not.
    """
    from .secret_registry import redact_json

    for attrs, name in ((step_attrs, "egress-report"), (worker_attrs, "egress-report-worker")):
        if not attrs:
            continue
        with contextlib.suppress(Exception):
            await _save_artifact(
                run_id=step_input.run_id,
                step_run_id=step_input.step_run_id,
                step_id=step_input.step_id,
                phase=step_input.tags.get("phase"),
                artifact={
                    "kind": ArtifactKind.EGRESS_REPORT.value,
                    "name": name,
                    "content_json": redact_json(attrs, secret_values) if secret_values else attrs,
                },
            )


async def _save_egress_policy_artifact(
    step_input: "StepInput",
    record: "EgressPolicyRecord | None",
    secret_values: "set[str] | None" = None,
) -> None:
    """Persist the egress policy the step ran under, best-effort.

    One ``egress-policy`` artifact per step whose flow or own settings declare
    a policy, built from what the dispatch enforced; none otherwise. Redacted
    like the egress reports: a rule's address can come from a resolved secret.
    Failing here never costs the step.
    """
    from .egress_evidence import ARTIFACT_NAME
    from .secret_registry import redact_json

    content = record.artifact() if record is not None else None
    if content is None:
        return
    with contextlib.suppress(Exception):
        await _save_artifact(
            run_id=step_input.run_id,
            step_run_id=step_input.step_run_id,
            step_id=step_input.step_id,
            phase=step_input.tags.get("phase"),
            artifact={
                "kind": ArtifactKind.EGRESS_REPORT.value,
                "name": ARTIFACT_NAME,
                "content_json": redact_json(content, secret_values) if secret_values else content,
            },
        )


#: How long a cancelled step waits to save its egress policy and SSH algorithm records.
_CANCELLED_EVIDENCE_TIMEOUT_SECONDS = 5.0


async def _save_ssh_algorithms_artifact(
    step_input: "StepInput", secret_values: "set[str] | None" = None
) -> None:
    """Persist what the step's SSH hops agreed on, best-effort.

    One ``transport_meta`` artifact per step that opened an SSH connection
    through a transport that reports it; none otherwise. Redacted like the
    egress artifacts: a device's address can come from a resolved secret.
    Failing here never costs the step.
    """
    from .secret_registry import redact_json
    from .ssh_algorithms import ARTIFACT_NAME, current_step_ssh_artifact

    content = current_step_ssh_artifact()
    if content is None:
        return
    with contextlib.suppress(Exception):
        await _save_artifact(
            run_id=step_input.run_id,
            step_run_id=step_input.step_run_id,
            step_id=step_input.step_id,
            phase=step_input.tags.get("phase"),
            artifact={
                "kind": ArtifactKind.TRANSPORT_META.value,
                "name": ARTIFACT_NAME,
                "content_json": redact_json(content, secret_values) if secret_values else content,
            },
        )


_RUN_FLOW_PROTECTED_REF_RE = re.compile(r"\b(secret|env|file)\s*\(")


def _run_flow_protected_ref_paths(obj: Any, *, path: str) -> list[str]:
    """Find protected helpers in nested-flow fields before generic resolution."""
    paths: list[str] = []
    if isinstance(obj, str):
        if _RUN_FLOW_PROTECTED_REF_RE.search(obj):
            paths.append(path)
    elif isinstance(obj, dict):
        for key, value in obj.items():
            paths.extend(_run_flow_protected_ref_paths(value, path=f"{path}.{key}"))
    elif isinstance(obj, list):
        for idx, value in enumerate(obj):
            paths.extend(_run_flow_protected_ref_paths(value, path=f"{path}[{idx}]"))
    return paths


#: How many of a step's config problems one warning names; the rest are counted.
_CONFIG_PROBLEMS_SHOWN = 10


def _config_strings(value: Any) -> set[str]:
    """Every string value in a step's config, at any depth (keys are not values)."""
    if isinstance(value, str):
        return {value}
    if isinstance(value, dict):
        return set().union(*(_config_strings(item) for item in value.values()))
    if isinstance(value, list | tuple):
        return set().union(*(_config_strings(item) for item in value))
    return set()


def _short_timeout_note(step_input: "StepInput", config: Mapping[str, Any]) -> str | None:
    """Say when the rendered time limit of a step outlasts the step's timeout.

    The engine sets a step's timeout before its templates render, from the
    handler's own time limit when it can read it. One set by a template it
    cannot read only renders here, and when it is longer than the timeout the
    step is stopped first, before the handler can report.
    """
    info = step_handler_registry.get_handler_type(step_input.handler)
    needed = handler_run_timeout_seconds(step_input.handler, config)
    if info is None or needed is None or needed <= step_input.timeout_seconds:
        return None
    return (
        f"'{info.run_timeout_field}' renders to {needed - info.run_timeout_margin_seconds} s, "
        f"but the step's timeout is {step_input.timeout_seconds} s, so the step is stopped "
        f"first; set the step's timeout override to at least {needed} s"
    )


def _rendered_config_problems(
    handler: Any, config: dict[str, Any], secrets: Collection[str], handler_id: str
) -> list[str]:
    """What the handler's own checks say about a step's rendered config.

    ``validate_config`` is the handler's config model plus any semantic check
    it adds; its messages read ``field: message``. A message may quote the
    value it rejects, and a rendered value may be a secret, so every string
    in the config (from the redaction floor up) and every secret the step
    resolved is replaced before a message leaves here, as is and in the
    escaped forms repr() and JSON give it. A check that raises reports
    nothing: it is logged, and the step runs as it would without it.
    """
    from .secret_registry import REDACT_MIN_CHARS, quoted_forms, redact_text

    check = getattr(handler, "validate_config", None)
    if not callable(check):
        return []
    # Taken before the handler's code runs, which gets a deep copy: a check
    # that rewrites a nested value must neither change what the step runs nor
    # take the value as rendered out of what is hidden.
    hidden: set[str] = set()
    for value in {*_config_strings(config), *secrets}:
        if len(value) >= REDACT_MIN_CHARS:
            hidden.update(quoted_forms(value))
    try:
        problems = [str(problem) for problem in check(copy.deepcopy(config))]
    except Exception as exc:
        # The type only: the exception's text could quote a rendered value.
        logger.warning(
            "validate_config raised for step handler %s: %s", handler_id, type(exc).__name__
        )
        return []
    return [redact_text(problem, hidden) for problem in problems]


class NotificationDestinationInfoPayload(TypedDict):
    """Serialized notification destination payload from API responses."""

    id: str
    name: str
    type: str
    config_json: JsonDict


# Get API base URL from settings
settings = get_settings()
API_BASE_URL = settings.api_base_url


def _resolve_worker_id() -> str:
    """Resolve this worker's stable identity (configured id or OS hostname)."""
    return settings.worker_id.strip() or socket.gethostname()


async def _stamp_step_worker_id(step_run_id: str) -> None:
    """Best-effort: record which worker is executing this step run.

    Runs inside the execute_step activity, so it reflects the worker that
    actually picked up the activity. Never fails the step.
    """
    endpoint = f"/internal/step-runs/{step_run_id}"
    client = _get_http_client()
    start_time = time.monotonic()
    try:
        response = await client.patch(endpoint, json={"worker_id": _resolve_worker_id()})
        _record_http_metrics(
            endpoint,
            "PATCH",
            response.status_code,
            time.monotonic() - start_time,
            response.status_code == 200,
        )
    except Exception as e:
        _record_http_metrics(endpoint, "PATCH", None, time.monotonic() - start_time, False)
        logger.warning(f"Failed to stamp worker_id: {type(e).__name__}: {e!r}")


# ============================================================
# Shared HTTP Client with Connection Pooling
# ============================================================

# Configure connection limits for better performance under parallel execution
_http_limits = httpx.Limits(max_keepalive_connections=20, max_connections=50)

# Shared HTTP client - created lazily to avoid issues at import time
_shared_client: httpx.AsyncClient | None = None


def _get_http_client() -> httpx.AsyncClient:
    """Get or create the shared HTTP client with connection pooling."""
    global _shared_client
    if _shared_client is None or _shared_client.is_closed:
        _shared_client = httpx.AsyncClient(
            base_url=API_BASE_URL,
            timeout=10,  # Default timeout; individual requests can override
            limits=_http_limits,
            auth=internal_auth(),
        )
    return _shared_client


async def _close_http_client() -> None:
    """Close the shared HTTP client. Called during worker shutdown."""
    global _shared_client
    if _shared_client is not None and not _shared_client.is_closed:
        await _shared_client.aclose()
        _shared_client = None


# Pattern to match UUIDs, hex strings (8+ chars), and numeric IDs in URL paths
_ID_PATTERN = re.compile(
    r"/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{8,}|\d+)(?=/|$)",
    re.IGNORECASE,
)


def _normalize_route(endpoint: str) -> str:
    """Normalize endpoint path to low-cardinality route template.

    Replaces dynamic path segments (UUIDs, hex IDs, numeric IDs) with placeholders
    to prevent high-cardinality metrics.

    Examples:
        /internal/runs/abc123/events -> /internal/runs/{id}/events
        /api/devices/550e8400-e29b-41d4-a716-446655440000 -> /api/devices/{id}
    """
    return _ID_PATTERN.sub(r"/{id}", endpoint)


def _record_http_metrics(
    endpoint: str,
    method: str,
    status_code: int | None,
    duration_seconds: float,
    success: bool,
) -> None:
    """Record HTTP request metrics to OpenTelemetry."""
    # Update API connectivity tracker on every call. Connectivity is purely a
    # transport-reachability signal: any response with status_code < 500 means
    # the API is reachable (4xx validation/conflict responses don't mean the
    # worker lost the API). Only request errors (status_code is None) and 5xx
    # responses count as connectivity failures. The caller's `success` flag is
    # intentionally ignored here because it conflates HTTP-semantic success
    # with transport reachability.
    if status_code is not None and status_code < 500:
        get_tracker().mark_success()
    else:
        get_tracker().mark_failure()
    if not _METRICS_ENABLED:
        return
    # Normalize endpoint to low-cardinality route template
    route: str = _normalize_route(endpoint)
    attributes: dict[str, str] = {
        "http.method": method,
        "http.route": route,
        "http.status_code": str(status_code) if status_code else "error",
        "outcome": "success" if success else "failure",
    }
    _http_request_duration.record(duration_seconds, attributes)
    _http_request_count.add(1, attributes)


@dataclass
class StepInput:
    """Input for step execution."""

    run_id: str
    flow_id: str
    step_run_id: str
    step_id: str
    name: str
    handler: str
    config: JsonDict
    params: JsonDict
    timeout_seconds: int
    # Target devices grouped by role: role_name -> list of device dicts
    target_devices_by_role: dict[str, list[JsonDict]]
    # The step's free-form key=value tags, readable as {{ tags.<key> }}. The
    # conventional "phase"/"kind" keys live here too; nothing enforces them.
    tags: JsonDict = field(default_factory=dict)
    # Target roles this step should run against
    target_roles: list[str] | None = None
    # Full target selectors (includes IP targets)
    target_selectors: list[JsonDict] | None = None
    # Direct IP targets resolved by API ip selectors for this step.
    step_target_ips: list[str] | None = None
    # Flow/run names for templating in handlers
    flow_name: str = ""
    run_name: str = ""
    # The flow's version, for run notifications a handler formats (None in
    # histories started before the API sent it)
    flow_version: int | None = None
    # Organization the run belongs to; scopes template resolution (per-org
    # variables, org-confined secret paths). Empty only for steps replayed
    # from pre-tenancy workflow histories (default-org runs).
    org_id: str = ""
    org_slug: str = ""
    # Designated shared org at run creation (empty = none): its
    # orgs/<slug>/ secret namespace is additionally readable.
    shared_org_slug: str = ""
    # Resolved flow inputs (params + defaults from flow definition)
    resolved_inputs: JsonDict | None = None
    # Inputs a webhook or a parent flow sent: data, never rendered as templates
    literal_input_keys: list[str] = field(default_factory=list)
    # File attachment selection (null = all, [] = none, entries = selective)
    mounted_files: list[str] | None = None
    # Device-transport override for this step's connections (None = each
    # device's access_config.ssh.transport, then the platform default)
    transport: str | None = None
    # Run-scoped variables for {{ run.vars.NAME }} (workflow-authoritative copy)
    run_vars: JsonDict | None = None
    # Active loop frames for {{ loop.* }} / {{ loops.* }}: [{loop_id, index, item}]
    loop_frames: list[JsonDict] | None = None

    # Whether this step runs against the run's shared workspace (mounted at
    # /shared inside container steps). Set when the step resolves to a pinned
    # shared/explicit worker.
    shared_workspace: bool = False

    # Flow-level network policy (definition_json["network_policy"]) for
    # container.run steps; intersected with the step's egress params and
    # enforced on the sandbox daemon before the container launches.
    network_policy: JsonDict | None = None

    def __post_init__(self) -> None:
        if self.target_roles is None:
            self.target_roles = []
        if self.target_selectors is None:
            self.target_selectors = []
        if self.step_target_ips is None:
            self.step_target_ips = []


@dataclass
class StepOutput:
    """Output from step execution."""

    success: bool
    summary: str
    error: str | None
    metrics: JsonDict
    evidence_count: int
    output: JsonDict = field(default_factory=dict)


async def _fetch_step_outputs(run_id: str) -> dict[str, Any]:
    """Fetch completed step outputs from API for step chaining.

    Best-effort: returns empty dict on any error so the step can
    still execute (templates using ``steps.*`` will get Jinja
    StrictUndefined errors only if they actually reference missing keys).
    """
    outputs = await _try_fetch_step_outputs(run_id)
    return {} if outputs is None else outputs


async def _try_fetch_step_outputs(run_id: str) -> dict[str, Any] | None:
    """:func:`_fetch_step_outputs`, but ``None`` when the fetch failed."""
    client = _get_http_client()
    endpoint = f"/internal/runs/{run_id}/step-outputs"
    start_time = time.monotonic()
    try:
        response = await client.get(endpoint, timeout=5)
        duration = time.monotonic() - start_time
        _record_http_metrics(endpoint, "GET", response.status_code, duration, response.is_success)
        if response.is_success:
            data = response.json()
            return data.get("step_outputs", {})
        logger.warning(
            "Failed to fetch step outputs (run_id=%s, status=%s)",
            run_id,
            response.status_code,
        )
    except Exception as exc:
        duration = time.monotonic() - start_time
        _record_http_metrics(endpoint, "GET", None, duration, False)
        logger.warning(
            "Failed to fetch step outputs (run_id=%s, error=%s)",
            run_id,
            type(exc).__name__,
        )
    return None


async def _build_expression_env(
    *,
    run_id: str,
    resolved_inputs: JsonDict | None,
    run_vars: JsonDict | None,
    loop_frames: list[JsonDict] | None,
    flow_name: str,
    run_name: str,
    targets: JsonDict | None = None,
    org_id: str = "",
    org_slug: str = "",
    context_failures: list[str] | None = None,
) -> Any:
    """Build a sandboxed Jinja env for evaluating control-flow expressions.

    Exposes the same context steps use (``steps``, ``inputs``, ``vars``,
    ``run.vars``, ``loop``/``loops``, ``targets``, run metadata) but
    deliberately WITHOUT the ``secret()``/``env()``/``file()`` helpers —
    routing and variable decisions must never touch secret material.

    The step outputs and org variables are fetched best-effort and are empty
    when a fetch fails. A caller that must tell that apart passes
    ``context_failures``, which receives the name of each part that could
    not be loaded ("step outputs", "variables").
    """
    from jinja2 import StrictUndefined

    from packages.core.templates import (
        AttrNamespace,
        build_loops_namespace,
        build_run_namespace,
        resolve_variables,
    )
    from packages.core.templates.filters import CUSTOM_FILTERS
    from packages.core.templates.sandbox import BoundedSandboxedEnvironment

    from .template_resolver import _get_org_variables, _try_get_org_variables

    # Org-scope {{ vars.* }} exactly like step template resolution: confine to
    # the run's org; only pre-tenancy histories (no org context at all) fall
    # back to the API's default org.
    vars_org_id = org_id or None
    allow_default_fallback = not org_id and not org_slug
    if context_failures is None:
        step_outputs = await _fetch_step_outputs(run_id)
        variables = await _get_org_variables(
            vars_org_id, allow_default_fallback=allow_default_fallback
        )
    else:
        fetched_outputs = await _try_fetch_step_outputs(run_id)
        if fetched_outputs is None:
            context_failures.append("step outputs")
        step_outputs = fetched_outputs or {}
        fetched_variables = await _try_get_org_variables(
            vars_org_id, allow_default_fallback=allow_default_fallback
        )
        if fetched_variables is None:
            context_failures.append("variables")
        variables = fetched_variables or {}
    # Flatten pure vars->vars reference chains (A = "{{ vars.B }}") so
    # control-flow conditions see the same values step templates do. This
    # resolution is regex-only and touches no secrets. Mixed-content values
    # ("https://{{ vars.HOST }}/x") stay UNRENDERED here by design: rendering
    # them requires the full template env, whose secret()/env()/file() helpers
    # must never be reachable from routing decisions.
    variables = resolve_variables(variables)

    globals_dict: JsonDict = {
        "steps": step_outputs,
        "inputs": resolved_inputs or {},
        "vars": variables,
        "run": build_run_namespace(run_vars),
        # Bound devices by target role: {{ targets.<role> }} — AttrNamespace so
        # a role named after a dict method still resolves to the device list.
        "targets": AttrNamespace(targets or {}),
        "run_id": run_id,
        "flow_name": flow_name,
        "run_name": run_name,
    }
    loop_ns, loops_ns = build_loops_namespace(loop_frames)
    if loop_ns is not None:
        globals_dict["loop"] = loop_ns
    if loops_ns is not None:
        globals_dict["loops"] = loops_ns

    env = BoundedSandboxedEnvironment(undefined=StrictUndefined, autoescape=False)
    env.filters.update(CUSTOM_FILTERS)
    env.globals.update(globals_dict)
    return env


@dataclass
class BranchInput:
    """Input for branch node condition evaluation."""

    run_id: str
    step_run_id: str
    node_id: str
    branch_mode: str  # "rules" | "value"
    cases: list[JsonDict]  # ordered: [{id, label, when?, equals?}]
    value_expr: str | None = None
    resolved_inputs: JsonDict | None = None
    flow_name: str = ""
    run_name: str = ""
    run_vars: JsonDict | None = None
    loop_frames: list[JsonDict] | None = None
    # Run-level bound devices by target role: {{ targets.<role> }}
    targets: JsonDict | None = None
    # Org the run belongs to; scopes {{ vars.* }} resolution. Empty only for
    # pre-tenancy histories.
    org_id: str = ""
    org_slug: str = ""


@dataclass
class BranchOutput:
    """Result of branch evaluation — outcome plus per-case evidence."""

    outcome: str  # "case:<id>" | "else" | "error"
    chosen_case_id: str | None
    chosen_case_label: str | None
    evaluated: JsonDict  # case_id -> evaluated value (short-circuit: absent after winner)
    error: str | None
    summary: str


_BRANCH_EVIDENCE_MAX_CHARS = 500


def _branch_evidence_value(value: Any) -> Any:
    """Make an evaluated condition value JSON-safe and bounded for result_json.

    DISPLAY ONLY: oversized values come back as truncated strings, so this
    must never feed values that are stored and re-used as data (run vars,
    loop collect) — those go through :func:`_stored_value`, which preserves
    the type and errors on oversize instead of mutating.
    """
    try:
        encoded = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        value = str(value)
        encoded = None
    if isinstance(value, str):
        if len(value) > _BRANCH_EVIDENCE_MAX_CHARS:
            return value[:_BRANCH_EVIDENCE_MAX_CHARS] + "…"
        return value
    # Bound non-string values by their ENCODED size too: a huge collected
    # list or dict would otherwise bloat StepRun result_json unchecked.
    if encoded is not None and len(encoded) > _BRANCH_EVIDENCE_MAX_CHARS:
        return encoded[:_BRANCH_EVIDENCE_MAX_CHARS] + "…"
    return value


_BRANCH_SUMMARY_DETAIL_MAX_CHARS = 200


def _branch_match_detail(value: Any) -> str:
    """Say in the summary what the winning condition returned, when it says more than "yes".

    A condition that returns a bare ``True`` adds nothing. One that returns
    something else truthy (a list of failing devices, a message, a count) is
    shown, so the run's summary names what matched, e.g. which targets are
    short on space. ``value`` is the bounded evidence value, already JSON-safe.
    """
    if value is True or value is None:
        return ""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if len(text) > _BRANCH_SUMMARY_DETAIL_MAX_CHARS:
        text = text[:_BRANCH_SUMMARY_DETAIL_MAX_CHARS] + "…"
    return f": {text}"


# Per-value cap for run vars / loop collect. Well under the API's 64 KB
# whole-snapshot bound (_MAX_RUN_VARS_BYTES) so a single value cannot sink
# the persist call, yet far above the display-evidence cap.
_STORED_VALUE_MAX_CHARS = 48_000


def _stored_value(value: Any) -> tuple[Any, str | None]:
    """JSON-safe a value for STORAGE without changing its type.

    Returns ``(value, None)``, or ``(None, error)`` when the encoded size
    exceeds the cap — storage must never silently truncate (a truncated list
    is no longer a list, and truncated JSON is not JSON).
    """
    try:
        encoded = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        value = str(value)
        encoded = json.dumps(value, ensure_ascii=False)
    if len(encoded) > _STORED_VALUE_MAX_CHARS:
        return None, (
            f"value is {len(encoded)} chars JSON-encoded, exceeding the "
            f"{_STORED_VALUE_MAX_CHARS}-char storage cap"
        )
    return value, None


@activity.defn
async def evaluate_branch(branch_input: BranchInput) -> BranchOutput:
    """Evaluate a branch node's conditions and pick the outgoing outcome.

    Conditions are bare Jinja expressions (no ``{{ }}``) evaluated in a
    sandboxed environment with the same context steps use for templating
    (``steps``, ``inputs``, ``vars``, run metadata) — but WITHOUT the
    ``secret()``/``env()``/``file()`` helpers: routing decisions must never
    touch secret material.

    Never raises for expression problems — returns outcome="error" so the
    engine can route an error edge (or fail the run when unwired).
    """
    from .flow_graph_runtime import OUTCOME_BRANCH_ERROR, OUTCOME_ELSE, case_outcome

    env = await _build_expression_env(
        run_id=branch_input.run_id,
        resolved_inputs=branch_input.resolved_inputs,
        run_vars=branch_input.run_vars,
        loop_frames=branch_input.loop_frames,
        flow_name=branch_input.flow_name,
        run_name=branch_input.run_name,
        targets=branch_input.targets,
        org_id=branch_input.org_id,
        org_slug=branch_input.org_slug,
    )

    evaluated: JsonDict = {}
    chosen: JsonDict | None = None
    error: str | None = None

    try:
        if branch_input.branch_mode == "value":
            value = env.compile_expression(branch_input.value_expr or "", undefined_to_none=False)()
            evaluated["__value__"] = _branch_evidence_value(value)
            for case in branch_input.cases:
                equals = case.get("equals")
                if value == equals or str(value) == equals:
                    chosen = case
                    break
        else:
            for case in branch_input.cases:
                result = env.compile_expression(
                    str(case.get("when") or ""), undefined_to_none=False
                )()
                evaluated[str(case.get("id"))] = _branch_evidence_value(result)
                if result:
                    chosen = case
                    break
    except Exception as exc:
        # Expression strings cannot reference secrets (no secret()/env()/file()
        # helpers registered), so the exception text is safe to surface.
        error = f"{type(exc).__name__}: {exc}"

    if error is not None:
        return BranchOutput(
            outcome=OUTCOME_BRANCH_ERROR,
            chosen_case_id=None,
            chosen_case_label=None,
            evaluated=evaluated,
            error=error,
            summary=f"Branch evaluation failed: {error}",
        )

    if chosen is not None:
        case_id = str(chosen.get("id"))
        case_label = str(chosen.get("label") or case_id)
        summary = f"Case '{case_label}' matched"
        if branch_input.branch_mode != "value":
            summary += _branch_match_detail(evaluated.get(case_id))
        return BranchOutput(
            outcome=case_outcome(case_id),
            chosen_case_id=case_id,
            chosen_case_label=case_label,
            evaluated=evaluated,
            error=None,
            summary=summary,
        )

    return BranchOutput(
        outcome=OUTCOME_ELSE,
        chosen_case_id=None,
        chosen_case_label=None,
        evaluated=evaluated,
        error=None,
        summary="No case matched — taking else",
    )


@dataclass
class LoopEvalInput:
    """Input for evaluating a loop's condition / items / collect expression."""

    run_id: str
    kind: str  # "condition" | "items" | "collect"
    expression: str
    resolved_inputs: JsonDict | None = None
    run_vars: JsonDict | None = None
    loop_frames: list[JsonDict] | None = None
    flow_name: str = ""
    run_name: str = ""
    # Run-level bound devices by target role: {{ targets.<role> }}
    targets: JsonDict | None = None
    # Org the run belongs to; scopes {{ vars.* }} resolution. Empty only for
    # pre-tenancy histories.
    org_id: str = ""
    org_slug: str = ""


@dataclass
class LoopEvalOutput:
    """Result of a loop expression evaluation."""

    ok: bool
    # For condition: truthy bool. For items: a JSON list. For collect: any value.
    value: Any
    error: str | None = None


_LOOP_MAX_ITEMS = 10000


def _raise_if_undefined(value: Any) -> Any:
    """Force a StrictUndefined result to surface inside the caller's guard.

    ``compile_expression`` returns an Undefined INSTANCE without raising —
    only using it raises. Left alone it escapes the expression guard and
    detonates later (``list()``, JSON serialization), killing the activity
    with a raw failure instead of a clean expression error.
    """
    from jinja2 import Undefined

    if isinstance(value, Undefined):
        bool(value)  # any use of StrictUndefined raises with the missing name
    return value


@activity.defn
async def evaluate_loop(loop_input: LoopEvalInput) -> LoopEvalOutput:
    """Evaluate a single loop expression (condition, items, or collect).

    Bare Jinja, sandboxed, no secret helpers. Never raises — reports ok=False
    with an error message so the workflow can decide how to route.
    """
    env = await _build_expression_env(
        run_id=loop_input.run_id,
        resolved_inputs=loop_input.resolved_inputs,
        run_vars=loop_input.run_vars,
        loop_frames=loop_input.loop_frames,
        flow_name=loop_input.flow_name,
        run_name=loop_input.run_name,
        targets=loop_input.targets,
        org_id=loop_input.org_id,
        org_slug=loop_input.org_slug,
    )
    try:
        value = _raise_if_undefined(
            env.compile_expression(loop_input.expression, undefined_to_none=False)()
        )
    except Exception as exc:
        return LoopEvalOutput(ok=False, value=None, error=f"{type(exc).__name__}: {exc}")

    if loop_input.kind == "condition":
        return LoopEvalOutput(ok=True, value=bool(value))

    if loop_input.kind == "items":
        # A scalar string is iterable char-by-char — an easy authoring mistake
        # (e.g. `... | join(',')`) that must fail loudly, not loop 11 times.
        if isinstance(value, str | bytes):
            return LoopEvalOutput(
                ok=False,
                value=None,
                error="for_each items expression produced a string, not a list of items",
            )
        try:
            iterator = iter(value)
        except TypeError:
            return LoopEvalOutput(
                ok=False,
                value=None,
                error=f"for_each items expression did not produce an iterable (got {type(value).__name__})",
            )
        try:
            # One past the cap is enough to report an over-long result, and
            # stops a generator from being consumed without end. A lazy filter
            # (map, select, ...) evaluates while it is read here, so its errors
            # are reported like those of the expression itself.
            items = list(itertools.islice(iterator, _LOOP_MAX_ITEMS + 1))
        except Exception as exc:
            return LoopEvalOutput(ok=False, value=None, error=f"{type(exc).__name__}: {exc}")
        if len(items) > _LOOP_MAX_ITEMS:
            return LoopEvalOutput(
                ok=False,
                value=None,
                error=f"for_each produced more than {_LOOP_MAX_ITEMS} items, exceeding the cap",
            )
        return LoopEvalOutput(ok=True, value=items)

    # collect: return the JSON-safe value with its type intact (collected
    # results are data, not display evidence — truncation would corrupt them).
    stored, size_error = _stored_value(value)
    if size_error is not None:
        return LoopEvalOutput(ok=False, value=None, error=f"collect expression: {size_error}")
    return LoopEvalOutput(ok=True, value=stored)


@dataclass
class SetVarsInput:
    """Input for evaluating a set_vars node's ordered assignments."""

    run_id: str
    step_run_id: str
    node_id: str
    assignments: list[JsonDict]  # ordered [{name, expr}]
    current_run_vars: JsonDict
    resolved_inputs: JsonDict | None = None
    loop_frames: list[JsonDict] | None = None
    flow_name: str = ""
    run_name: str = ""
    # Run-level bound devices by target role: {{ targets.<role> }}
    targets: JsonDict | None = None
    # Org the run belongs to; scopes {{ vars.* }} resolution. Empty only for
    # pre-tenancy histories.
    org_id: str = ""
    org_slug: str = ""


@dataclass
class SetVarsOutput:
    """Result of a set_vars evaluation: the full new run_vars plus evidence."""

    ok: bool
    run_vars: JsonDict  # full updated run variable map
    changed: JsonDict  # only the names this node set, name -> new value
    error: str | None = None


@activity.defn
async def evaluate_set_vars(set_vars_input: SetVarsInput) -> SetVarsOutput:
    """Evaluate ordered run-variable assignments.

    Assignments are applied in order; a later expression sees the values set by
    earlier ones (and the pre-existing run vars). Bare Jinja, sandboxed, no
    secret helpers. Never raises — reports ok=False with an error.
    """
    new_vars: JsonDict = dict(set_vars_input.current_run_vars or {})
    changed: JsonDict = {}

    # Build the env once (fetches step outputs + global vars once); refresh only
    # the `run.vars` global between assignments so later exprs see earlier ones.
    env = await _build_expression_env(
        run_id=set_vars_input.run_id,
        resolved_inputs=set_vars_input.resolved_inputs,
        run_vars=new_vars,
        loop_frames=set_vars_input.loop_frames,
        flow_name=set_vars_input.flow_name,
        run_name=set_vars_input.run_name,
        targets=set_vars_input.targets,
        org_id=set_vars_input.org_id,
        org_slug=set_vars_input.org_slug,
    )

    from packages.core.templates import build_run_namespace

    for assignment in set_vars_input.assignments:
        name = str(assignment.get("name") or "")
        expr = str(assignment.get("expr") or "")
        if not name:
            continue
        env.globals["run"] = build_run_namespace(new_vars)
        try:
            value = _raise_if_undefined(env.compile_expression(expr, undefined_to_none=False)())
        except Exception as exc:
            return SetVarsOutput(
                ok=False,
                run_vars=set_vars_input.current_run_vars or {},
                changed={},
                error=f"Assignment '{name}': {type(exc).__name__}: {exc}",
            )
        # Stored with type intact: run vars are data (downstream `| length`,
        # indexing, for_each). Oversize is an error, never a silent truncation.
        safe, size_error = _stored_value(value)
        if size_error is not None:
            return SetVarsOutput(
                ok=False,
                run_vars=set_vars_input.current_run_vars or {},
                changed={},
                error=f"Assignment '{name}': {size_error}",
            )
        new_vars[name] = safe
        changed[name] = safe

    return SetVarsOutput(ok=True, run_vars=new_vars, changed=changed)


def _refused_templates(handler: Any, step_input: StepInput) -> StepOutput | None:
    """The failed result of a step whose handler refuses its templates, or None.

    A handler may refuse templates that would be unsafe once rendered
    (shell.execute: a value spliced unquoted into a command line). Asked on
    every run, not only when the flow is validated, so a definition that
    reached the database any other way (an older version, a git pull) is held
    to the same rule. Handlers built against an SDK without the hook have no
    such check.
    """
    template_check = getattr(handler, "template_errors", None)
    if not callable(template_check):
        return None
    try:
        template_problems = list(template_check(dict(step_input.config)))
    except Exception:
        logger.exception(
            "template_errors raised for step (run_id=%s, step_id=%s, handler=%s)",
            step_input.run_id,
            step_input.step_id,
            step_input.handler,
        )
        template_problems = ["the handler could not check the step's templates"]
    if not template_problems:
        return None
    return StepOutput(
        success=False,
        summary="Step template refused",
        error="; ".join(str(problem) for problem in template_problems),
        metrics={},
        evidence_count=0,
    )


async def _render_step_templates(
    step_input: StepInput,
    handler: Any,
    *,
    target_devices: list[JsonDict],
    native_config_keys: set[str] | None = None,
    secret_scope: Any = None,
) -> tuple[JsonDict, JsonDict, dict[str, Any]] | StepOutput:
    """Render a step's config and params just in time, on the worker.

    Returns ``(config, params, step_outputs)``: the rendered settings and the
    completed steps' outputs they could read (fetched only when the settings
    refer to ``steps.``). Rendering here, never in the workflow, keeps
    resolved secrets out of Temporal history. A step whose templates do not
    render gets its failed result instead, which names where (never the raw
    exception, which may quote secret refs or backend paths).
    """
    from .template_resolver import resolve_step_templates

    # Fetch completed step outputs for chaining only when needed (best-effort)
    step_outputs: dict[str, Any] = {}
    combined = json.dumps(step_input.config) + json.dumps(step_input.params)
    if "steps." in combined or "steps[" in combined:
        step_outputs = await _fetch_step_outputs(step_input.run_id)

    # Some handlers render certain config keys themselves (with their own
    # context, e.g. the notification single-JIT renderer). Keep those raw so
    # the strict step engine does not try (and fail) to resolve template vars
    # it does not know about.
    raw_config_keys = getattr(handler, "raw_config_keys", None) or frozenset()
    config_for_resolution = {k: v for k, v in step_input.config.items() if k not in raw_config_keys}
    # Keys whose whole-expression templates render to the value itself rather
    # than its text: "{{ inputs.firmware }}" reaches a download step's ``file``
    # setting as the file reference (a dict), not as a repr of one.
    handler_native_keys = getattr(handler, "native_config_keys", None) or frozenset()
    if handler_native_keys:
        native_config_keys = {
            *(native_config_keys or set()),
            *(key for key in handler_native_keys if isinstance(key, str)),
        } - set(raw_config_keys)
    try:
        resolved_config, resolved_params = await resolve_step_templates(
            config_for_resolution,
            step_input.params,
            run_id=step_input.run_id,
            step_id=step_input.step_id,
            tags=step_input.tags,
            flow_name=step_input.flow_name,
            run_name=step_input.run_name,
            org_id=step_input.org_id,
            org_slug=step_input.org_slug,
            step_outputs=step_outputs,
            resolved_inputs=step_input.resolved_inputs,
            literal_input_keys=frozenset(step_input.literal_input_keys),
            target_devices=target_devices or None,
            target_devices_by_role=step_input.target_devices_by_role or None,
            native_config_keys=native_config_keys,
            run_vars=step_input.run_vars,
            loop_frames=step_input.loop_frames,
            secret_scope=secret_scope,
        )
    except Exception as exc:
        # Do not return raw exception strings: these may include secret refs,
        # backend paths, or other sensitive internals that would be persisted
        # into Temporal workflow history via StepOutput.
        extra: dict[str, Any] = {}
        template_path = getattr(exc, "template_path", None)
        if isinstance(template_path, str):
            extra["template_path"] = template_path
        logger.exception(
            "Reference resolution failed for step (run_id=%s, step_id=%s)",
            step_input.run_id,
            step_input.step_id,
            extra=extra or None,
        )
        summary, error = _reference_resolution_failure(exc)
        return StepOutput(
            success=False,
            summary=summary,
            error=error,
            metrics={},
            evidence_count=0,
        )
    # Restore raw (unresolved) values for handler-rendered config keys.
    for key in raw_config_keys:
        if key in step_input.config:
            resolved_config[key] = step_input.config[key]
    logger.debug(
        "Resolved references for step %s (config keys: %s)",
        step_input.step_id,
        list(resolved_config.keys()),
    )
    return resolved_config, resolved_params, step_outputs


def _config_source(handler: Any, config: JsonDict) -> dict[str, Any]:
    """The settings ``handler`` lists in ``config_source_keys``, as the author wrote them.

    The handler gets them as ``ctx.config_source`` beside the rendered
    ``ctx.config``, to see which values came from a ``{{ }}`` template (a
    shell step refuses a cmd.exe line that had one). Copies, so a handler
    cannot reach back into the step's input.
    """
    keys = getattr(handler, "config_source_keys", None) or frozenset()
    return {
        key: copy.deepcopy(config[key]) for key in keys if isinstance(key, str) and key in config
    }


#: Context parts the expression env can fail to load, by the global a
#: template names them with.
_CONTEXT_GLOBALS = {"step outputs": "steps", "variables": "vars"}


class StepContextUnavailableError(RuntimeError):
    """A step's target device values need run data the API could not serve; retry."""


def _activity_attempts_remain() -> bool:
    """Whether Temporal will run this activity again if this attempt raises."""
    try:
        info = activity.info()
    except RuntimeError:  # not in an activity: nothing will retry
        return False
    maximum = getattr(info.retry_policy, "maximum_attempts", None)
    if not isinstance(maximum, int) or isinstance(maximum, bool):
        return False
    return maximum == 0 or info.attempt < maximum


@dataclass
class _StepTargets:
    """The devices one run of a step targets, after ``role_member`` narrowing."""

    by_role: dict[str, list[JsonDict]]
    roles: list[str]
    #: ``(role, device names)`` for each role a ``role_member`` selector narrowed.
    narrowed: list[tuple[str, list[str]]]


def _narrowed_targets_message(role: str, names: list[str]) -> str:
    """The event line naming the devices a ``role_member`` selector chose."""
    return f"Targets of role '{role}' for this run: {', '.join(names)}"


def _single_device_id(devices: list[JsonDict]) -> str | None:
    """The id of the one device in ``devices``; ``None`` for none or several."""
    if len(devices) != 1:
        return None
    device_id = devices[0].get("id")
    return device_id if isinstance(device_id, str) else None


async def _narrow_role_member_targets(step_input: StepInput) -> _StepTargets | StepOutput:
    """Narrow the step's ``role_member`` roles to the devices their values name.

    Each ``role_member`` selector's ``device`` renders here in the sandboxed
    environment branch and loop expressions use (:func:`_build_expression_env`):
    ``loop``/``loops``, ``run.vars``, ``steps``, ``inputs``, ``vars`` and
    ``targets``, and no ``secret()``/``env()``/``file()``, so choosing devices
    never touches secret material. A value that is one whole ``{{ ... }}``
    expression keeps its type (a list, a device record); any other template
    renders to text. The value picks devices out of the role's bound devices
    only (:func:`packages.core.targeting.match_role_members`). A value that
    names a device outside the role, none at all or too many, or that is
    undefined, fails the step before the handler runs: nothing is sent to a
    device the run form did not allow. Other roles pass through unchanged.
    ``{{ targets.<role> }}`` in the step's settings still lists the whole role.
    """
    import jinja2

    from packages.core.targeting import (
        MAX_ROLE_MEMBER_REFERENCES,
        match_role_members,
        role_member_selectors,
    )
    from packages.core.templates import jinja_expression_source

    from .secret_registry import current_step_secrets, redact_text

    def failed(summary: str, error: str) -> StepOutput:
        # Defence in depth: the result reaches Temporal history and the step
        # record, so mask any secret the step registered.
        secrets = current_step_secrets() or set()
        return StepOutput(
            success=False,
            summary=redact_text(summary, secrets),
            error=redact_text(error, secrets),
            metrics={},
            evidence_count=0,
        )

    full = step_input.target_devices_by_role or {}
    roles = list(step_input.target_roles or [])
    members = role_member_selectors(list(step_input.target_selectors or []))
    if not members:
        return _StepTargets(by_role=full, roles=roles, narrowed=[])

    context_failures: list[str] = []
    env = await _build_expression_env(
        run_id=step_input.run_id,
        resolved_inputs=step_input.resolved_inputs,
        run_vars=step_input.run_vars,
        loop_frames=step_input.loop_frames,
        flow_name=step_input.flow_name,
        run_name=step_input.run_name,
        # A copy: the sandbox lets a template mutate a list
        # (targets.switches.append(...)), and matching below must see the
        # run form's bindings as they were, not as a template left them.
        targets=cast(JsonDict, copy.deepcopy(full)),
        org_id=step_input.org_id,
        org_slug=step_input.org_slug,
        context_failures=context_failures,
    )
    # A device value that reads step outputs or variables the API could not
    # serve must not be matched against an empty stand-in: it could fail the
    # step for good, or pick other devices through a default. Retry while
    # the activity has attempts left; on the last one, fail the step.
    read = _template_globals([str(selector.get("device", "")) for selector in members])
    missing = " and ".join(p for p in context_failures if _CONTEXT_GLOBALS[p] in read)
    if missing:
        if _activity_attempts_remain():
            raise StepContextUnavailableError(
                f"The run's {missing} could not be loaded to choose the target devices "
                f"(run_id={step_input.run_id}, step_id={step_input.step_id}); retrying"
            )
        return failed(
            f"Target devices: the run's {missing} could not be loaded",
            f"The target device values read the run's {missing}, which the API "
            "could not serve. The step was not run on any device.",
        )

    def render(device: str) -> Any:
        whole = jinja_expression_source(device.strip())
        if whole is not None:
            return env.compile_expression(whole, undefined_to_none=False)()
        if "{{" in device or "{%" in device:
            return env.from_string(device).render()
        return device.strip()

    by_role = dict(full)
    picked: dict[str, list[JsonDict]] = {}
    for selector in members:
        role = str(selector.get("role", "")).strip()
        try:
            value = render(str(selector.get("device", "")))
        except jinja2.UndefinedError:
            value = jinja2.Undefined()
        except Exception as exc:
            logger.warning(
                "Target device value failed to render (run_id=%s, step_id=%s, role=%s): %s",
                step_input.run_id,
                step_input.step_id,
                role,
                type(exc).__name__,
            )
            return failed(
                f"Target role '{role}': the device value could not be rendered",
                f"The device value of target role '{role}' failed to render "
                f"({type(exc).__name__}).",
            )
        if isinstance(value, jinja2.Undefined):
            return failed(
                f"Target role '{role}': the device value is undefined",
                f"The device value of target role '{role}' reads a name that is not "
                "defined when this step runs (for example loop.item outside a loop).",
            )
        match = match_role_members(full.get(role, []), value)
        if match["too_many"]:
            return failed(
                f"Target role '{role}': the device value names too many devices",
                f"The device value of target role '{role}' names more than "
                f"{MAX_ROLE_MEMBER_REFERENCES} devices; target the whole role instead.",
            )
        if match["ambiguous"]:
            names = ", ".join(match["ambiguous"][:5])
            return failed(
                f"Target role '{role}': device name {names} is not unique",
                f"Several devices of target role '{role}' are named {names}. Pick "
                "them by id (for example from targets.<role>) instead of by name.",
            )
        if match["unknown"]:
            names = ", ".join(match["unknown"][:5])
            return failed(
                f"Target role '{role}' has no device {names}",
                f"The device value of target role '{role}' names {names}, which the "
                "run form did not bind to that role. Only the role's own devices "
                "can be targeted.",
            )
        if not match["devices"]:
            return failed(
                f"Target role '{role}': the device value names no device",
                f"The device value of target role '{role}' rendered to no device.",
            )
        seen = {str(device.get("id")) for device in picked.get(role, [])}
        picked.setdefault(role, []).extend(
            device for device in match["devices"] if str(device.get("id")) not in seen
        )
        if role not in roles:
            roles.append(role)
    narrowed: list[tuple[str, list[str]]] = []
    for role, devices in picked.items():
        by_role[role] = devices
        narrowed.append((role, [str(device.get("name") or device.get("id")) for device in devices]))
    return _StepTargets(by_role=by_role, roles=roles, narrowed=narrowed)


@activity.defn
async def execute_step(step_input: StepInput) -> StepOutput:
    """Execute a single step using its handler.

    This activity:
    1. Looks up the handler in the registry
    2. Builds the execution context
    3. Calls the handler
    4. Returns the result (evidence is saved via API callback)
    """
    from .secret_registry import bind_step_secrets, reset_step_secrets
    from .template_resolver import reset_run_org_context, set_run_org_context

    # Bind the run's org for every template resolution this activity performs
    # (step templates, device credentials, handler helpers): per-org variables
    # and org-confined secret paths. Must wrap the whole execution. The secret
    # registry is bound just as wide so config-resolution secrets register too.
    org_token = set_run_org_context(
        step_input.org_id, step_input.org_slug, step_input.shared_org_slug
    )
    secrets_token = bind_step_secrets()
    try:
        return await _execute_step_scoped(step_input)
    finally:
        reset_step_secrets(secrets_token)
        reset_run_org_context(org_token)


async def _execute_step_scoped(step_input: StepInput) -> StepOutput:
    """Body of ``execute_step``, running under the run's org context."""
    step_targets = await _narrow_role_member_targets(step_input)
    if isinstance(step_targets, StepOutput):
        return step_targets
    scoped_target_devices = resolve_target_devices_for_roles(
        step_targets.by_role,
        step_targets.roles,
    )

    # Get first device ID from role targets for logging context.
    device_id: str | None = None
    for device in scoped_target_devices:
        maybe_device_id = device.get("id")
        if isinstance(maybe_device_id, str):
            device_id = maybe_device_id
            break

    # Bind log context for correlation
    with (
        bind_log_context(
            run_id=step_input.run_id,
            step_id=step_input.step_id,
            step_run_id=step_input.step_run_id,
            device_id=device_id,
        ),
        tracer.start_as_current_span("step.execute") as span,
    ):
        add_context_to_span(span)
        span.set_attribute("hegemony.handler", step_input.handler)
        span.set_attribute("hegemony.step_name", step_input.name)

        logger.info(f"Executing step: handler={step_input.handler}")

        # Record the worker that actually picked up this step (surfaces placement in UI)
        await _stamp_step_worker_id(step_input.step_run_id)

        # Look up handler
        handler = step_handler_registry.build_handler(step_input.handler)
        if not handler:
            return StepOutput(
                success=False,
                summary=f"Unknown handler: {step_input.handler}",
                error=f"Handler '{step_input.handler}' not found in registry",
                metrics={},
                evidence_count=0,
            )

        # Build progress emitter callback for real-time UI updates
        # Also sends a heartbeat to Temporal to prevent activity timeout
        from .secret_registry import current_step_secrets, redact_json, redact_text

        # The live (mutable) set — secrets registered later in the step are
        # visible through it. Captured as a closure so redaction works even
        # when the sink emits from contexts that never saw the contextvar
        # (netmiko marshals pushes from bare executor threads). The bound set
        # is empty at this point — never replace it just because it's falsy,
        # or every later registration would land in a set nobody reads.
        step_secret_values = current_step_secrets()
        if step_secret_values is None:
            step_secret_values = set()

        async def emit_progress_callback(
            message: str,
            device_id: str | None = None,
            attrs: JsonDict | None = None,
        ) -> bool:
            """Emit progress event via API and heartbeat to Temporal."""
            # Redact resolved secrets BEFORE anything leaves the worker —
            # the heartbeat lands in Temporal history, the POST in run_events.
            message = redact_text(message, step_secret_values)
            if attrs and step_secret_values:
                attrs = redact_json(attrs, step_secret_values)
            # Heartbeat to Temporal to indicate we're still alive
            # This is critical for long-running upgrade activities
            activity.heartbeat(message)

            endpoint = f"/internal/runs/{step_input.run_id}/events"
            client = _get_http_client()
            start_time = time.monotonic()

            try:
                response = await client.post(
                    endpoint,
                    json={
                        "step_run_id": step_input.step_run_id,
                        "step_id": step_input.step_id,
                        "phase": step_input.tags.get("phase"),
                        "kind": "progress",
                        "message": message,
                        "attrs": attrs or {},
                        "device_id": device_id,
                    },
                )
                success = response.status_code == 201
                _record_http_metrics(
                    endpoint, "POST", response.status_code, time.monotonic() - start_time, success
                )
                return success
            except Exception as e:
                _record_http_metrics(endpoint, "POST", None, time.monotonic() - start_time, False)
                logger.warning(f"Failed to emit progress event: {type(e).__name__}: {e!r}")
                return False

        # Say which devices this run of the step works on when a role_member
        # selector chose them (one line per role, on the step's event log).
        for role, names in step_targets.narrowed:
            await emit_progress_callback(
                _narrowed_targets_message(role, names),
                device_id=_single_device_id(step_targets.by_role.get(role, [])),
                attrs={"target_role": role, "target_devices": names},
            )

        # Collect all target devices for {{ device.* }} / {{ devices }} injection
        all_target_devices = scoped_target_devices

        native_config_keys: set[str] | None = None
        if step_input.handler == _RUN_FLOW_HANDLER:
            protected_paths: list[str] = []
            if "run_name" in step_input.config:
                protected_paths.extend(
                    _run_flow_protected_ref_paths(
                        step_input.config.get("run_name"),
                        path="config.run_name",
                    )
                )
            if "field_mappings" in step_input.config:
                protected_paths.extend(
                    _run_flow_protected_ref_paths(
                        step_input.config.get("field_mappings"),
                        path="config.field_mappings",
                    )
                )
            if protected_paths:
                return StepOutput(
                    success=False,
                    summary="Nested flow configuration error",
                    error=(
                        "Nested flow field mappings and run_name may not use "
                        "secret(), env(), or file(): " + ", ".join(protected_paths)
                    ),
                    metrics={},
                    evidence_count=0,
                )
            native_config_keys = {"field_mappings", "target_mappings"}

        refused = _refused_templates(handler, step_input)
        if refused is not None:
            return refused

        # The names those settings render with, kept for the secret fields the
        # handler resolves itself (services.resolve_secret_ref): one rendering
        # context for the whole step.
        from .step_secret_refs import StepSecretScope

        secret_scope = StepSecretScope()
        rendered = await _render_step_templates(
            step_input,
            handler,
            target_devices=all_target_devices,
            native_config_keys=native_config_keys,
            secret_scope=secret_scope,
        )
        if isinstance(rendered, StepOutput):
            return rendered
        resolved_config, resolved_params, step_outputs = rendered

        # The handler's own checks on the settings it is about to receive.
        # Saving a flow does not run them, and flow validation sees the
        # settings before they render, so a missing or mistyped value would
        # otherwise show up only as whatever the handler makes of it. A
        # warning, not a refusal: some handlers' defaults do not match their
        # config models yet, and refusing here would fail steps that run today.
        config_problems = _rendered_config_problems(
            handler, resolved_config, step_secret_values, step_input.handler
        )
        if config_problems:
            shown = "; ".join(config_problems[:_CONFIG_PROBLEMS_SHOWN])
            if len(config_problems) > _CONFIG_PROBLEMS_SHOWN:
                shown += f"; and {len(config_problems) - _CONFIG_PROBLEMS_SHOWN} more"
            logger.warning(
                "Step settings fail the handler's checks (run_id=%s, step_id=%s, handler=%s): %s",
                step_input.run_id,
                step_input.step_id,
                step_input.handler,
                shown,
            )
            await emit_progress_callback(
                f"{step_input.handler} does not accept these settings (the step runs anyway): "
                f"{shown}"
            )

        # The engine raised the step's timeout to the handler's own time limit
        # when it could read that limit; a template it could not (anything
        # but one run input) is known only now.
        timeout_note = _short_timeout_note(step_input, resolved_config)
        if timeout_note:
            logger.warning(
                "%s (run_id=%s, step_id=%s)", timeout_note, step_input.run_id, step_input.step_id
            )
            await emit_progress_callback(timeout_note)

        # Egress enforcement for container steps (container-sandbox.md#enforcement):
        # resolve flow ∩ step, program the sandbox daemon, and hand the policy
        # network to the handler through the runtime. Fails closed — a policied
        # step never launches unenforced.
        from .egress_enforcement import StepEgress
        from .egress_evidence import EgressPolicyRecord, declared_by

        step_egress = StepEgress()
        worker_egress_policy = None
        # The policy the step runs under as enforced, for its evidence.
        egress_record: EgressPolicyRecord | None = None
        egress_error: str | None = None
        step_builds_images = builds_images(step_input.handler)
        build_network: str | None = None
        # resolve_effective_egress refuses an unrecognised mode (it fails
        # closed rather than resolving to something permissive). The container
        # branch turns that into an error string itself; this try is the
        # backstop for the worker branch and for any future raise on either —
        # uncaught, it escapes the activity as a raw exception and Temporal
        # retries a stored definition that can never become valid, where every
        # other enforcement failure here reports as a failed step.
        try:
            if step_builds_images:
                # An image build: its RUN instructions get no network unless the
                # policy is open, and no policy network is provisioned for it.
                build_network, egress_record, egress_error = _image_build_network(
                    step_input.network_policy, resolved_config
                )
            elif is_container_backed_handler(step_input.handler):
                step_egress, egress_record, egress_error = await _prepare_container_egress(
                    step_input.network_policy,
                    resolved_config,
                    emit_progress_callback,
                    # Attempt-scoped: a retry must key a fresh chain, so a
                    # zombie prior attempt can only ever read and retire its
                    # own (see container_mac).
                    f"{step_input.step_run_id}#{activity.info().attempt}",
                    platform_api=has_platform_api_access(step_input.handler),
                )
            else:
                # Worker-side steps (container-sandbox.md#worker-step-policy-gate): the flow policy governs the
                # step's own dials — device connections, probes, monitor targets
                # — via the services-layer gate. Bound below for the handler's
                # execution; worker steps have no step-level egress params.
                from packages.core.egress import resolve_effective_egress

                worker_egress_policy = resolve_effective_egress(step_input.network_policy, {})
                egress_record = EgressPolicyRecord(
                    worker_egress_policy,
                    declared_by(step_input.network_policy, {}),
                    "worker_gate",
                )
        except ValueError as exc:
            egress_error = str(exc)
        if egress_error:
            return StepOutput(
                success=False,
                summary="Egress policy enforcement failed",
                error=egress_error,
                metrics={},
                evidence_count=0,
            )

        # IP targets reach a handler only as ctx.step_target_ips, which a
        # handler that declares it takes none is not built to read. Saving
        # refuses them, but a flow version stored before that still runs, so
        # say the addresses go unused rather than drop them silently.
        targeting = getattr(handler, "targeting", None)
        if step_input.step_target_ips and not getattr(targeting, "ips", True):
            logger.warning(
                "Step has IP targets its handler does not use (run_id=%s, step_id=%s, "
                "handler=%s, count=%d)",
                step_input.run_id,
                step_input.step_id,
                step_input.handler,
                len(step_input.step_target_ips),
            )
            await emit_progress_callback(
                f"{step_input.handler} takes no IP targets; this step's "
                f"{len(step_input.step_target_ips)} IP target(s) are not used"
            )

        # Build context with resolved secrets
        ctx_kwargs: dict[str, Any] = {
            "run_id": step_input.run_id,
            "flow_id": step_input.flow_id,
            "step_run_id": step_input.step_run_id,
            "step_id": step_input.step_id,
            "flow_name": step_input.flow_name,
            "run_name": step_input.run_name,
            "target_devices_by_role": step_targets.by_role,
            "target_roles": step_targets.roles,
            "target_selectors": step_input.target_selectors or [],
            "step_target_ips": list(step_input.step_target_ips or []),
            "config": resolved_config,  # Use resolved config
            "params": resolved_params,  # Use resolved params
            "step_outputs": step_outputs,
            "timeout_seconds": step_input.timeout_seconds,
            "attempt": activity.info().attempt,
            "mounted_files": step_input.mounted_files,
            "shared_workspace": step_input.shared_workspace,
            "services": _handler_services,
            "_emit_progress": emit_progress_callback,
        }
        # A copy: the SDK documents ctx.tags as read-only by convention, but a
        # handler that mutates it anyway must not reach StepInput.
        ctx_kwargs["tags"] = dict(step_input.tags)
        ctx_kwargs["config_source"] = _config_source(handler, step_input.config)
        ctx = HandlerContext(**ctx_kwargs)

        # Log target devices for debugging
        target_devices = ctx.get_target_devices()
        logger.info(f"Step targets {len(target_devices)} device(s) via roles {step_targets.roles}")

        # Execute handler
        async def _heartbeat_loop():
            """Background heartbeat every 10s to prevent Temporal timeout."""
            while True:
                await asyncio.sleep(10)
                with contextlib.suppress(Exception):
                    activity.heartbeat("alive")

        from .egress_enforcement import (
            reset_step_docker_network,
            set_step_docker_network,
        )
        from .egress_gate import (
            begin_step_allowed_recording,
            begin_step_denial_recording,
            reset_step_allowed_recording,
            reset_step_denial_recording,
            reset_step_egress_policy,
            set_step_egress_policy,
        )

        # Counter baseline for the post-step report: policy chains accumulate
        # across steps, so the delta is what belongs to this step.
        egress_baseline = await _read_step_egress_baseline(step_egress)

        from .host_key_trust import begin_step_refusal_recording, end_step_refusal_recording
        from .output_sink import reset_step_emit_progress, set_step_emit_progress
        from .ssh_algorithms import begin_step_ssh_recording, reset_step_ssh_recording
        from .step_handlers.trusted_cas import begin_step_trusted_cas, end_step_trusted_cas
        from .step_run_context import StepRunBinding, bind_step_run, reset_step_run
        from .step_secret_refs import bind_step_secret_scope, reset_step_secret_scope

        step_run = StepRunBinding(
            run_id=step_input.run_id,
            step_run_id=step_input.step_run_id,
            attempt=ctx.attempt,
            step_id=step_input.step_id,
            handler=step_input.handler,
            flow_version=step_input.flow_version,
            transport=step_input.transport,
        )

        heartbeat_task = asyncio.create_task(_heartbeat_loop())
        # Bind the prepared policy network for container_runtime() to read, the
        # flow policy for the worker-side connection gate, a recorder so the
        # gate's refusals surface in the post-step egress report, and the
        # step's progress emitter so connect()/open_shell() can build live
        # output sinks for transports that stream (Phase B), and the step run
        # so connect() registers device connections for cancellation and
        # start_monitor()/stop_monitor() key and scope monitors by it.
        # The organization's registry logins, for a container step whose image
        # needs one: a private DOCKER_CONFIG directory the runner points docker
        # at (both pull paths read it), removed when the step ends. Resolved
        # values join the step's redaction registry, which is already bound.
        from .step_handlers.docker_config import (
            BUILD_NETWORK_NONE,
            end_step_docker_config,
            prepare_step_docker_config,
            reset_step_access,
            reset_step_build_network,
            reset_step_builds_images,
            reset_step_docker_config_dir,
            set_step_access,
            set_step_build_network,
            set_step_builds_images,
            set_step_docker_config_dir,
        )
        from .step_handlers.state_backend import (
            bind_state_backend_step,
            reset_state_backend_step,
        )

        docker_config = None
        if is_container_backed_handler(step_input.handler):
            docker_config = await prepare_step_docker_config(
                step_input.run_id,
                step_id=step_input.step_id,
                # The step's access outlives its own timeout by a margin, so a
                # pull that ends right at the deadline is still authorized.
                ttl_seconds=max(60, int(step_input.timeout_seconds or 0) + 300),
                emit=emit_progress_callback,
                # A step that builds an image asks for a build target as well.
                build=step_builds_images,
            )
        docker_config_token = set_step_docker_config_dir(
            docker_config.path if docker_config is not None and docker_config.path else ""
        )
        step_access_token = set_step_access(docker_config)
        build_network_token = set_step_build_network(build_network or BUILD_NETWORK_NONE)
        builds_images_token = set_step_builds_images(step_builds_images)
        network_token = set_step_docker_network(step_egress.network, step_egress.mac)
        policy_token = set_step_egress_policy(worker_egress_policy)
        state_step_token = bind_state_backend_step(step_input.run_id, step_input.step_id)
        denials_token = begin_step_denial_recording()
        allowed_token = begin_step_allowed_recording()
        ssh_token = begin_step_ssh_recording()
        begin_step_refusal_recording(step_run)
        emit_token = set_step_emit_progress(emit_progress_callback)
        step_run_token = bind_step_run(step_run)
        begin_step_trusted_cas(step_run)
        secret_scope_token = bind_step_secret_scope(secret_scope)
        try:
            result = await handler.execute(ctx)

            egress_attrs = await _emit_step_egress_report(
                step_egress, emit_progress_callback, egress_baseline, step_secret_values
            )
            worker_egress_attrs = await _emit_worker_egress_report(
                emit_progress_callback, step_secret_values
            )
            await _emit_host_key_refusals(step_run, emit_progress_callback)
            await _save_egress_artifacts(
                step_input, egress_attrs, worker_egress_attrs, step_secret_values
            )
            await _save_egress_policy_artifact(step_input, egress_record, step_secret_values)
            await _save_ssh_algorithms_artifact(step_input, step_secret_values)

            # Save evidence artifacts via API. Artifacts carry raw session
            # transcripts — redact the step's resolved secrets so credentials
            # a device echoed never persist in clear.
            from .secret_registry import redact_artifact

            evidence_count = 0
            if result.evidence:
                for evidence in result.evidence:
                    await _save_artifact(
                        run_id=step_input.run_id,
                        step_run_id=step_input.step_run_id,
                        step_id=step_input.step_id,
                        phase=step_input.tags.get("phase"),
                        artifact=redact_artifact(evidence, step_secret_values),
                    )
                    evidence_count += 1

            span.set_attribute("hegemony.success", result.success)
            span.set_attribute("hegemony.evidence_count", evidence_count)

            # The step result is persisted too (Temporal history, the step
            # run row, the completion event, later steps' templates), so a
            # secret a tool echoed into its summary, error, metrics, or
            # structured output is redacted here exactly as in evidence.
            from .secret_registry import REDACTED, redact_json, redact_text, secret_paths

            # Redaction changes what later steps read from steps.<id>.output,
            # so say where it happened (paths only, never the values).
            redacted_paths = [
                *secret_paths(result.summary, step_secret_values, "summary"),
                *secret_paths(result.error, step_secret_values, "error"),
                *secret_paths(result.metrics, step_secret_values, "metrics"),
                *secret_paths(result.output, step_secret_values, "output"),
            ]
            if redacted_paths:
                shown = ", ".join(redacted_paths[:10])
                if len(redacted_paths) > 10:
                    shown += f" and {len(redacted_paths) - 10} more"
                # Semgrep FP: logs the redaction marker and field paths, never secret values.
                logger.info(  # nosemgrep: python-logger-credential-disclosure
                    "Step result had secret values replaced by %s (run_id=%s, step_id=%s, "
                    "fields=%s)",
                    REDACTED,
                    step_input.run_id,
                    step_input.step_id,
                    shown,
                )
                await emit_progress_callback(
                    f"Secret values this step used were replaced by {REDACTED} "
                    f"in its result: {shown}"
                )

            return StepOutput(
                success=result.success,
                summary=redact_text(result.summary, step_secret_values),
                error=redact_text(result.error, step_secret_values)
                if result.error
                else result.error,
                metrics=_with_egress_metrics(
                    redact_json(result.metrics, step_secret_values)
                    if step_secret_values and result.metrics
                    else result.metrics,
                    egress_attrs,
                    worker_egress_attrs,
                ),
                evidence_count=evidence_count,
                output=redact_json(result.output, step_secret_values)
                if step_secret_values
                else result.output,
            )

        except asyncio.CancelledError:
            # Activity was cancelled (e.g., workflow cancelled, heartbeat timeout)
            # Cancel all SSH connections for this attempt to clean up blocking
            # threads; a retry registers under its own key and is unaffected.
            logger.warning(
                f"Activity cancelled for step {step_input.step_id}, cleaning up connections"
            )
            cancelled_count = connection_registry.cancel_all(step_run.cancellation_key)
            logger.info(f"Cancelled {cancelled_count} SSH connection(s)")
            # The policy the step ran under, what its SSH hops agreed on and
            # the hosts it refused for their key are evidence for a cancelled
            # step too; bounded, so a slow API cannot hold the cancellation up.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    asyncio.gather(
                        _save_egress_policy_artifact(step_input, egress_record, step_secret_values),
                        _save_ssh_algorithms_artifact(step_input, step_secret_values),
                        _emit_host_key_refusals(step_run, emit_progress_callback),
                    ),
                    timeout=_CANCELLED_EVIDENCE_TIMEOUT_SECONDS,
                )
            raise  # Re-raise to let Temporal handle cancellation

        except Exception as e:
            from .secret_registry import redact_text

            # An exception message can echo a resolved secret (a validation
            # error quoting its input, a client error quoting a URL), and the
            # error is persisted like any step result: redact it the same way.
            error_text = redact_text(str(e), step_secret_values)
            logger.error(f"Handler execution failed: {error_text}")
            # Not record_exception: it stores str(e) and the traceback, unredacted.
            span.add_event(
                "exception",
                {"exception.type": type(e).__qualname__, "exception.message": error_text},
            )
            # A handler that failed because the policy dropped its traffic is
            # exactly when the counters matter — report here too.
            egress_attrs = await _emit_step_egress_report(
                step_egress, emit_progress_callback, egress_baseline, step_secret_values
            )
            worker_egress_attrs = await _emit_worker_egress_report(
                emit_progress_callback, step_secret_values
            )
            await _emit_host_key_refusals(step_run, emit_progress_callback)
            await _save_egress_artifacts(
                step_input, egress_attrs, worker_egress_attrs, step_secret_values
            )
            await _save_egress_policy_artifact(step_input, egress_record, step_secret_values)
            await _save_ssh_algorithms_artifact(step_input, step_secret_values)
            return StepOutput(
                success=False,
                summary=f"Handler exception: {type(e).__name__}",
                error=error_text,
                metrics=_with_egress_metrics({}, egress_attrs, worker_egress_attrs),
                evidence_count=0,
            )
        finally:
            reset_step_secret_scope(secret_scope_token)
            end_step_trusted_cas(step_run)
            reset_step_run(step_run_token)
            reset_state_backend_step(state_step_token)
            reset_step_emit_progress(emit_token)
            end_step_refusal_recording(step_run)
            reset_step_ssh_recording(ssh_token)
            reset_step_allowed_recording(allowed_token)
            reset_step_denial_recording(denials_token)
            reset_step_egress_policy(policy_token)
            reset_step_docker_network(network_token)
            reset_step_build_network(build_network_token)
            reset_step_builds_images(builds_images_token)
            reset_step_access(step_access_token)
            reset_step_docker_config_dir(docker_config_token)
            await end_step_docker_config(docker_config, run_id=step_input.run_id)
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task


# ============================================================
# general.sleep: a workflow timer between two short activities
# ============================================================

#: The step handler whose wait the engine runs as a durable workflow timer.
#: Its settings are rendered and checked by :func:`prepare_sleep_step` and
#: its result recorded by :func:`finish_sleep_step`; the wait itself is a
#: Temporal timer, so it survives a worker restart instead of starting over.
SLEEP_HANDLER_ID = "general.sleep"


@dataclass
class SleepPlan:
    """What a ``general.sleep`` step waits for (from :func:`prepare_sleep_step`).

    ``failure`` is set instead when the step cannot run (an unknown handler,
    a refused or unrendered template, an invalid setting, a flow egress
    policy that does not resolve): the engine records it as the step's
    result without waiting.
    """

    seconds: int = 0
    message: str = ""
    failure: StepOutput | None = None


def _worker_egress_record(step_input: StepInput) -> "EgressPolicyRecord":
    """The flow egress policy a worker-side step runs under, for its evidence.

    Raises ``ValueError`` for a policy that does not resolve, as
    ``execute_step`` does for any worker-side step.
    """
    from packages.core.egress import resolve_effective_egress

    from .egress_evidence import EgressPolicyRecord, declared_by

    return EgressPolicyRecord(
        resolve_effective_egress(step_input.network_policy, {}),
        declared_by(step_input.network_policy, {}),
        "worker_gate",
    )


def _sleep_failure(summary: str, error: str) -> SleepPlan:
    return SleepPlan(
        failure=StepOutput(
            success=False, summary=summary, error=error, metrics={}, evidence_count=0
        )
    )


async def _announce_sleep(step_input: StepInput, seconds: int, message: str) -> None:
    """Stamp when a sleep step's timer fires, for the run view's live countdown.

    The step run keeps the deadline (``output.waiting_until``) and the length
    (``output.sleep_seconds``) while it runs; the run event makes the run view
    refresh at once instead of on its next poll. The deadline is taken here,
    just before the engine starts the timer, so it is at most the length of
    one activity completion early. Best effort: display data only, and the
    step's final result replaces it.
    """
    wake_at = datetime.now(UTC) + timedelta(seconds=seconds)
    waiting_until = wake_at.isoformat()
    with contextlib.suppress(Exception):
        await update_step_status(
            step_input.step_run_id,
            StepStatus.RUNNING.value,
            None,
            {
                "summary": message,
                "output": {"waiting_until": waiting_until, "sleep_seconds": seconds},
            },
        )
    with contextlib.suppress(Exception):
        await emit_run_event(
            step_input.run_id,
            step_input.step_run_id,
            step_input.step_id,
            step_input.tags.get("phase"),
            "log",
            f"Sleeping {seconds}s, until {wake_at:%H:%M:%S} UTC",
            {"waiting_until": waiting_until, "sleep_seconds": seconds},
        )


@activity.defn
async def prepare_sleep_step(step_input: StepInput) -> SleepPlan:
    """Render and check a ``general.sleep`` step's settings before its timer starts.

    The same checks ``execute_step`` makes before it calls a handler (the
    handler is registered, its templates are allowed and render, the flow's
    egress policy resolves), then the handler's own config model: the
    duration (also under its earlier key ``seconds``) and the optional
    message. The message is redacted like any step result, because it is
    stored in the workflow history and becomes the step's summary.
    """
    from .secret_registry import (
        bind_step_secrets,
        current_step_secrets,
        redact_text,
        reset_step_secrets,
    )
    from .step_secret_refs import StepSecretScope
    from .template_resolver import reset_run_org_context, set_run_org_context

    org_token = set_run_org_context(
        step_input.org_id, step_input.org_slug, step_input.shared_org_slug
    )
    secrets_token = bind_step_secrets()
    try:
        with bind_log_context(
            run_id=step_input.run_id,
            step_id=step_input.step_id,
            step_run_id=step_input.step_run_id,
        ):
            await _stamp_step_worker_id(step_input.step_run_id)
            handler = step_handler_registry.build_handler(step_input.handler)
            if handler is None:
                return _sleep_failure(
                    f"Unknown handler: {step_input.handler}",
                    f"Handler '{step_input.handler}' not found in registry",
                )
            refused = _refused_templates(handler, step_input)
            if refused is not None:
                return SleepPlan(failure=refused)
            step_targets = await _narrow_role_member_targets(step_input)
            if isinstance(step_targets, StepOutput):
                return SleepPlan(failure=step_targets)
            for role, names in step_targets.narrowed:
                with contextlib.suppress(Exception):
                    await emit_run_event(
                        step_input.run_id,
                        step_input.step_run_id,
                        step_input.step_id,
                        step_input.tags.get("phase"),
                        "progress",
                        _narrowed_targets_message(role, names),
                        {"target_role": role, "target_devices": names},
                        device_id=_single_device_id(step_targets.by_role.get(role, [])),
                    )
            rendered = await _render_step_templates(
                step_input,
                handler,
                target_devices=resolve_target_devices_for_roles(
                    step_targets.by_role, step_targets.roles
                ),
                secret_scope=StepSecretScope(),
            )
            if isinstance(rendered, StepOutput):
                return SleepPlan(failure=rendered)
            config = rendered[0]
            try:
                _worker_egress_record(step_input)
            except ValueError as exc:
                return _sleep_failure("Egress policy enforcement failed", str(exc))

            secrets = current_step_secrets() or set()
            try:
                parsed = handler.parse_config(config, handler.config_model)
            except ValueError as exc:
                # The SDK's InvalidConfigError, whose message names each
                # setting it refuses; any other ValueError reads the same.
                summary = "Config validation failed"
                if isinstance(exc, InvalidConfigError):
                    summary = exc.result().summary or summary
                return _sleep_failure(redact_text(summary, secrets), redact_text(str(exc), secrets))
            seconds = getattr(parsed, "duration_seconds", None)
            if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds < 1:
                return _sleep_failure(
                    "Config validation failed",
                    f"Invalid {step_input.handler} config: duration_seconds must be "
                    "a whole number of seconds, at least 1",
                )
            message = getattr(parsed, "message", None) or f"Sleeping for {seconds} seconds"
            message = redact_text(str(message), secrets)
            logger.info(f"Sleep starting: {seconds}s - {message}")
            await _announce_sleep(step_input, seconds, message)
            return SleepPlan(seconds=seconds, message=message)
    finally:
        reset_step_secrets(secrets_token)
        reset_run_org_context(org_token)


@activity.defn
async def finish_sleep_step(step_input: StepInput, plan: SleepPlan) -> StepOutput:
    """Record a ``general.sleep`` step whose timer has fired.

    The result and evidence the handler itself returns: the message as the
    summary, ``sleep_seconds`` in the metrics, a ``sleep_completed`` artifact,
    and the flow's egress policy artifact when the flow declares one.
    """
    with bind_log_context(
        run_id=step_input.run_id,
        step_id=step_input.step_id,
        step_run_id=step_input.step_run_id,
    ):
        logger.info(f"Sleep completed: {plan.seconds}s")
        await _save_artifact(
            run_id=step_input.run_id,
            step_run_id=step_input.step_run_id,
            step_id=step_input.step_id,
            phase=step_input.tags.get("phase"),
            artifact={
                "kind": "step_result",
                "name": "sleep_completed",
                "content_json": {"seconds": plan.seconds, "message": plan.message},
            },
        )
        # Checked when the step started, so this resolves.
        with contextlib.suppress(ValueError):
            await _save_egress_policy_artifact(step_input, _worker_egress_record(step_input))
        return StepOutput(
            success=True,
            summary=plan.message,
            error=None,
            metrics={"sleep_seconds": plan.seconds},
            evidence_count=1,
        )


def _records_monitor_start(result_json: JsonDict | None) -> bool:
    """Whether a step result is a background monitor's start, not its end."""
    metrics = (result_json or {}).get("metrics")
    return isinstance(metrics, dict) and bool(metrics.get("background_monitor"))


@activity.defn
async def update_step_status(
    step_run_id: str,
    status: str,
    error: str | None = None,
    result_json: JsonDict | None = None,
) -> bool:
    """Update step run status via internal API HTTP call.

    A step that started a background monitor is recorded as a success once
    the monitor runs, and the monitor records its own end on the step later.
    That success is written only while the step is still running: a monitor
    that ended before it lands (its loop failed, its worker shut down, a
    short count finished) keeps the end it recorded.
    """
    activity.logger.info(f"Updating step status: step_run_id={step_run_id}, status={status}")

    endpoint = f"/internal/step-runs/{step_run_id}"
    client = _get_http_client()
    start_time = time.monotonic()
    status_code: int | None = None
    payload: JsonDict = {
        "status": status,
        "error": error,
        "result_json": result_json,
        "finished_at": (
            datetime.now(UTC).isoformat() if status in ("SUCCESS", "FAILED", "SKIPPED") else None
        ),
    }
    if status == StepStatus.SUCCESS.value and _records_monitor_start(result_json):
        payload["if_status_in"] = [StepStatus.PENDING.value, StepStatus.RUNNING.value]

    try:
        response = await client.patch(endpoint, json=payload)
        status_code = response.status_code
        success = response.status_code == 200
        _record_http_metrics(endpoint, "PATCH", status_code, time.monotonic() - start_time, success)
        return success
    except Exception as e:
        _record_http_metrics(endpoint, "PATCH", None, time.monotonic() - start_time, False)
        activity.logger.error(f"Failed to update step status: {type(e).__name__}: {e!r}")
        return False


@dataclass
class UpdateRunStatusOutput:
    """Output from updating run status."""

    success: bool
    notification: JsonDict | None = None


@activity.defn
async def update_run_status(
    run_id: str,
    status: str,
    error_message: str | None = None,
    failed_at_step_id: str | None = None,
    is_initial_start: bool = False,
    terminal_node_id: str | None = None,
    terminal_node_name: str | None = None,
) -> UpdateRunStatusOutput:
    """Update run status via internal API HTTP call.

    Args:
        run_id: The run ID.
        status: New status value.
        error_message: Optional error message for failed runs.
        failed_at_step_id: Optional step ID where failure occurred.
        is_initial_start: If True, set started_at timestamp. Should only be True
            for the first transition to RUNNING, not for resume after pause.
        terminal_node_id: The terminal node the run ended at, if it reached one.
        terminal_node_name: That terminal node's name, for the run's finished event.

    Returns:
        UpdateRunStatusOutput with success flag and optional notification info
        for the workflow to dispatch via the dispatch_notification activity.
    """
    activity.logger.info(f"Updating run status: run_id={run_id}, status={status}")

    endpoint = f"/internal/runs/{run_id}"
    client = _get_http_client()
    start_time = time.monotonic()
    status_code: int | None = None

    try:
        response = await client.patch(
            endpoint,
            json={
                "status": status,
                "error_message": error_message,
                "failed_at_step_id": failed_at_step_id,
                # Only set started_at on initial start, not resume
                "started_at": (
                    datetime.now(UTC).isoformat()
                    if status == "RUNNING" and is_initial_start
                    else None
                ),
                "finished_at": (
                    datetime.now(UTC).isoformat() if status in ("SUCCESS", "FAILED") else None
                ),
                "terminal_node_id": terminal_node_id,
                "terminal_node_name": terminal_node_name,
            },
        )
        status_code = response.status_code
        success = response.status_code == 200
        _record_http_metrics(endpoint, "PATCH", status_code, time.monotonic() - start_time, success)

        notification = None
        if success:
            try:
                data = response.json()
                notification = data.get("notification")
            except (ValueError, Exception):
                # Non-JSON response is OK, just leave notification as None
                pass

        return UpdateRunStatusOutput(success=success, notification=notification)
    except Exception as e:
        _record_http_metrics(endpoint, "PATCH", None, time.monotonic() - start_time, False)
        activity.logger.error(f"Failed to update run status: {type(e).__name__}: {e!r}")
        return UpdateRunStatusOutput(success=False)


@activity.defn
async def emit_run_event(
    run_id: str,
    step_run_id: str | None,
    step_id: str | None,
    phase: str | None,
    kind: str,
    message: str,
    attrs: JsonDict | None = None,
    target_role: str | None = None,
    device_id: str | None = None,
) -> bool:
    """Emit an event for a run."""
    activity.logger.info(f"Emitting event: run_id={run_id}, kind={kind}, message={message}")

    endpoint = f"/internal/runs/{run_id}/events"
    client = _get_http_client()
    start_time = time.monotonic()
    status_code: int | None = None

    try:
        response = await client.post(
            endpoint,
            json={
                "step_run_id": step_run_id,
                "step_id": step_id,
                "phase": phase,
                "kind": kind,
                "message": message,
                "attrs": attrs or {},
                "target_role": target_role,
                "device_id": device_id,
            },
        )
        status_code = response.status_code
        success = response.status_code == 201
        _record_http_metrics(endpoint, "POST", status_code, time.monotonic() - start_time, success)
        return success
    except Exception as e:
        _record_http_metrics(endpoint, "POST", None, time.monotonic() - start_time, False)
        activity.logger.error(f"Failed to emit event: {type(e).__name__}: {e!r}")
        return False


@activity.defn
async def persist_run_vars(run_id: str, run_vars: JsonDict) -> bool:
    """Persist the run's run-scoped variables snapshot (best-effort).

    The workflow's in-memory copy is authoritative; this only powers the UI.
    """
    endpoint = f"/internal/runs/{run_id}/run-vars"
    client = _get_http_client()
    start_time = time.monotonic()
    try:
        response = await client.put(endpoint, json={"run_vars": run_vars})
        success = response.is_success
        _record_http_metrics(
            endpoint, "PUT", response.status_code, time.monotonic() - start_time, success
        )
        return success
    except Exception as e:
        _record_http_metrics(endpoint, "PUT", None, time.monotonic() - start_time, False)
        activity.logger.warning(
            f"Failed to persist run vars for run {run_id}: {type(e).__name__}: {e!r}"
        )
        return False


async def _save_artifact(
    run_id: str,
    step_run_id: str,
    step_id: str,
    phase: str | None,
    artifact: JsonDict,
    max_retries: int = 3,
) -> bool:
    """Save an artifact via API with retry logic.

    Args:
        run_id: The workflow run ID.
        step_run_id: The step run ID.
        step_id: The step/node ID.
        phase: The execution phase.
        artifact: The artifact data to save.
        max_retries: Maximum number of retry attempts (default: 3).

    Returns:
        True if artifact was saved successfully.
    """
    endpoint = f"/internal/runs/{run_id}/artifacts"
    client = _get_http_client()
    payload = {
        "step_run_id": step_run_id,
        "step_id": step_id,
        "phase": phase,
        "kind": artifact.get("kind", "cli_output"),
        "name": artifact.get("name", "unknown"),
        "content_text": artifact.get("content_text"),
        "content_json": artifact.get("content_json"),
        "target_role": artifact.get("target_role"),
        "device_id": artifact.get("device_id"),
    }

    # Exponential backoff: 1s, 2s, 4s (safe indexing for any max_retries)
    backoff_delays = [1.0, 2.0, 4.0]

    for attempt in range(max_retries):
        start_time = time.monotonic()
        status_code: int | None = None
        # Safe backoff delay indexing
        delay = backoff_delays[min(attempt, len(backoff_delays) - 1)]

        try:
            response = await client.post(endpoint, json=payload)
            status_code = response.status_code
            duration = time.monotonic() - start_time
            success = response.status_code == 201
            _record_http_metrics(endpoint, "POST", status_code, duration, success)

            if success:
                return True

            # Non-201 response - log and potentially retry on 5xx
            if 500 <= response.status_code < 600 and attempt < max_retries - 1:
                logger.warning(
                    f"Artifact save returned {status_code}, retrying "
                    f"(attempt {attempt + 1}/{max_retries})"
                )
                await asyncio.sleep(delay)
                continue

            logger.error(
                f"Failed to save artifact: HTTP {status_code} "
                f"(step_run_id={step_run_id}, attempt {attempt + 1}/{max_retries})"
            )
            return False

        except Exception as e:
            duration = time.monotonic() - start_time
            _record_http_metrics(endpoint, "POST", None, duration, False)

            if attempt < max_retries - 1:
                logger.warning(
                    f"Failed to save artifact: {type(e).__name__}: {e!r}, "
                    f"retrying (attempt {attempt + 1}/{max_retries})"
                )
                await asyncio.sleep(delay)
                continue

            logger.error(
                f"Failed to save artifact after {max_retries} attempts: "
                f"{type(e).__name__}: {e!r} (step_run_id={step_run_id})"
            )
            return False

    return False


@activity.defn
async def stop_run_monitors(run_id: str) -> int:
    """Stop all monitors for a run when it completes.

    This is called at the end of a workflow run (success or failure)
    to stop any background monitors that are still running.

    The activity guarantees that when it returns, no monitor for ``run_id``
    is left in a non-terminal DB status. It does so in two steps:

    1. Stop monitors that are running in *this* worker's in-memory manager
       (handles the common single-worker case synchronously).
    2. Call the API to force-finalize any remaining monitors (handles the
       multi-worker case where the monitor loop is on a different worker;
       that loop exits once it next reads its row, within
       ``RECORD_CHECK_INTERVAL_SECONDS``).

    Args:
        run_id: The workflow run ID.

    Returns:
        Number of monitors stopped (local stops only; the API finalize sweep
        is best-effort and logged separately).
    """
    from .monitor_handlers import get_monitor_manager

    with bind_log_context(run_id=run_id):
        logger.info(f"Stopping all monitors for run: {run_id}")
        manager = get_monitor_manager()
        count = await manager.stop_all_for_run(run_id)
        logger.info(f"Stopped {count} local monitor(s) for run: {run_id}")

        # Force-finalize any remaining non-terminal monitors in the DB so the
        # run never transitions to a terminal status while monitors still look
        # "running" to the UI.
        try:
            client = _get_http_client()
            resp = await client.post(f"/api/v1/monitors/finalize-for-run/{run_id}")
            resp.raise_for_status()
            stopped = resp.json().get("stopped", 0)
            if stopped:
                logger.info(f"Force-finalized {stopped} additional monitor(s) for run {run_id}")
        except Exception as e:
            logger.warning(f"Failed to finalize monitors for run {run_id} via API: {e}")

        return count


@activity.defn
async def stop_monitor_by_id(
    run_id: str,
    monitor_id: str,
    reason: str = "join_fired",
    step_run_id: str | None = None,
) -> bool:
    """Stop a specific monitor, whichever worker runs it.

    Called when a join node fires to stop monitors connected via termination
    edges. Any worker can take this activity: a monitor running elsewhere is
    stopped through its row, which that worker's loop follows.

    Args:
        run_id: The workflow run ID.
        monitor_id: The monitor/step node ID to stop.
        reason: Reason for stopping (e.g., "join_fired").
        step_run_id: The step run that started the monitor. When given, only
            that execution's monitor stops (a node in a loop starts one per
            pass); histories scheduled before it existed stop by node ID. A
            monitor a worker from before step runs were recorded started has
            no step run on its row, and is then reached by node ID among the
            rows without one.

    Returns:
        True if monitor was stopped, False if not found.
    """
    from .monitor_handlers import get_monitor_manager

    with bind_log_context(run_id=run_id, step_run_id=step_run_id):
        logger.info(f"Stopping monitor {monitor_id} for run {run_id}: {reason}")
        manager = get_monitor_manager()
        if step_run_id:
            stopped = await manager.stop_everywhere(run_id, reason=reason, step_run_id=step_run_id)
            if not stopped:
                stopped = await manager.stop_everywhere(
                    run_id, reason=reason, monitor_id=monitor_id, without_step_run=True
                )
        else:
            stopped = await manager.stop_everywhere(run_id, reason=reason, monitor_id=monitor_id)
        if stopped:
            logger.info(f"Monitor {monitor_id} stopped successfully")
        else:
            logger.warning(f"Monitor {monitor_id} not found or already stopped")
        return stopped


#: ``RetryPolicy.maximum_attempts`` of ``pause_run_monitors`` and
#: ``resume_run_monitors``. Until the last attempt, a run's monitor rows that
#: could not be written fail the attempt so the next one writes them again.
MONITOR_PAUSE_MAX_ATTEMPTS = 2


def _is_last_monitor_pause_attempt() -> bool:
    try:
        return activity.info().attempt >= MONITOR_PAUSE_MAX_ATTEMPTS
    except RuntimeError:  # not in an activity: nothing will retry
        return True


def _monitor_pause_requested_at() -> datetime:
    """When the workflow asked for this pause or resume.

    The time Temporal scheduled the activity: one server clock orders every
    pause and resume of the run, and it stays the same across retries.
    """
    try:
        return activity.info().scheduled_time
    except RuntimeError:  # not in an activity
        return datetime.now(UTC)


async def _set_run_monitor_rows(
    run_id: str, status: MonitorStatus, requested_at: datetime
) -> int | None:
    """Move every row of the run's monitors to ``status``; None when the API failed.

    The rows are how monitors on other workers learn of a pause or resume.
    Until the last attempt a failed write raises, so Temporal retries the
    activity. The last attempt gives up instead — a short API outage must not
    fail the run — and returns None: this worker's monitors then write their
    own rows once the API answers, while other workers' monitors keep what
    their rows say.
    """
    from .monitor_handlers import get_monitor_manager

    try:
        return await get_monitor_manager().set_run_records_status(
            run_id, status, requested_at=requested_at
        )
    except httpx.HTTPError as exc:
        if not _is_last_monitor_pause_attempt():
            raise
        logger.warning(
            f"Failed to mark monitors of run {run_id} {status.value} via API on the last "
            f"attempt; only monitors on this worker follow: {exc}"
        )
        return None


@activity.defn
async def pause_run_monitors(run_id: str) -> int:
    """Pause all monitors for a run, whichever worker runs them.

    Called when a workflow enters a wait state (approval step, sleep step with
    pause_monitors=True, or manual pause signal). The run's rows are marked
    paused first, so monitors on other workers pause when they next read them;
    monitors on this worker pause at once. See :func:`_set_run_monitor_rows`
    for a failed write.

    Args:
        run_id: The workflow run ID.

    Returns:
        Number of monitors paused.
    """
    from .monitor_handlers import get_monitor_manager

    with bind_log_context(run_id=run_id):
        logger.info(f"Pausing all monitors for run: {run_id}")
        requested_at = _monitor_pause_requested_at()
        marked = await _set_run_monitor_rows(run_id, MonitorStatus.PAUSED, requested_at)
        manager = get_monitor_manager()
        count = await manager.pause_all_for_run(
            run_id, record_written=marked is not None, requested_at=requested_at
        )
        logger.info(f"Paused {count} local monitor(s) and {marked or 0} row(s) for run: {run_id}")
        return max(count, marked or 0)


@activity.defn
async def resume_run_monitors(run_id: str) -> int:
    """Resume all paused monitors for a run, whichever worker runs them.

    Called when a workflow exits a wait state (approval approved, sleep completed,
    or resume signal). Mirrors :func:`pause_run_monitors`.

    Args:
        run_id: The workflow run ID.

    Returns:
        Number of monitors resumed.
    """
    from .monitor_handlers import get_monitor_manager

    with bind_log_context(run_id=run_id):
        logger.info(f"Resuming all monitors for run: {run_id}")
        requested_at = _monitor_pause_requested_at()
        marked = await _set_run_monitor_rows(run_id, MonitorStatus.RUNNING, requested_at)
        manager = get_monitor_manager()
        count = await manager.resume_all_for_run(
            run_id, record_written=marked is not None, requested_at=requested_at
        )
        logger.info(f"Resumed {count} local monitor(s) and {marked or 0} row(s) for run: {run_id}")
        return max(count, marked or 0)


# ============================================================
# Approval Activities
# ============================================================


@dataclass
class ApprovalInput:
    """Input for creating an approval request.

    ``title`` and ``message`` may be templates (``Plan: {{ steps.plan.output.summary }}``),
    rendered by :func:`create_approval_request` with the same sandboxed context
    control-flow expressions use. The context fields default to empty so
    histories recorded before they existed still deserialize.
    """

    run_id: str
    step_run_id: str
    step_id: str
    title: str
    message: str | None
    timeout_seconds: int | None
    meta_json: JsonDict
    resolved_inputs: JsonDict | None = None
    run_vars: JsonDict | None = None
    loop_frames: list[JsonDict] | None = None
    targets: JsonDict | None = None
    flow_name: str = ""
    run_name: str = ""
    org_id: str = ""
    org_slug: str = ""
    # "approval" (approve/reject) or "decision" (pick one of meta_json["options"])
    kind: str = "approval"
    # The approval provider deciding it (node ``params.external.provider``), or
    # None for a person in Hegemony.
    external_provider: str | None = None


APPROVAL_HANDLER = "control.approval"
"""Handler of an approval node: approve or reject."""

DECISION_HANDLER = "control.decision"
"""Handler of a decision node: pick one of the node's options."""

APPROVAL_WATCH_HANDLER = "flow.approval_watch"
"""Hidden step that checks an external approval provider (``hegemony-steps-flow``)."""

#: How long an approval waits when its node sets no timeout (the workflow's default).
DEFAULT_APPROVAL_WAIT_SECONDS = 7 * 24 * 3600


def external_approval_setting(step: dict[str, Any]) -> dict[str, Any] | None:
    """The node's ``params.external`` when an approval provider decides it, else None.

    ``{"provider": id, "config": {...}, "poll_interval_seconds": n}``. The API
    checked it when the flow was saved; a node without a provider id is an
    ordinary approval.
    """
    params = {**(step.get("config") or {}), **(step.get("params") or {})}
    external = params.get("external")
    if isinstance(external, dict) and isinstance(external.get("provider"), str):
        return external if external["provider"] else None
    return None


def approval_watch_params(
    external: dict[str, Any], approval_id: str, kind: str, options: list[Any] | None
) -> JsonDict:
    """Settings of the ``flow.approval_watch`` step for one external approval.

    The provider's settings stay as the node wrote them: the step renders
    them on the worker like any step's, so templates and secret references
    never resolve in the workflow.
    """
    return {
        "approval_id": approval_id,
        "provider": external["provider"],
        "poll_interval_seconds": external.get("poll_interval_seconds"),
        "provider_config": dict(external.get("config") or {}),
        "approval": {
            "kind": kind,
            "options": approval_options(options),
        },
    }


def approval_prompt_defaults(step: dict[str, Any]) -> tuple[str, str]:
    """The title and message a human gate shows when its params set none."""
    name = step.get("name") or step.get("step_id") or ""
    if step.get("options"):
        return f"Decision required: {name}", "Please choose an option to continue."
    return f"Approval required: {name}", "Please approve or reject this step to continue."


def build_approval_meta_json(
    step_name: str,
    phase: Any,
    step_params: dict[str, Any],
    options: list[Any] | None = None,
) -> JsonDict:
    """Build approval request metadata from step params.

    ``options`` are a decision node's options; they are kept as ``{id, label}``
    pairs so the request shows what was offered even if the flow changes later.
    """
    meta_json: JsonDict = {"step_name": step_name, "phase": phase}
    if options:
        meta_json["options"] = [
            {"id": str(o["id"]), "label": str(o.get("label") or o["id"])}
            for o in options
            if isinstance(o, dict) and o.get("id")
        ]
    notification_templates: dict[str, str] = {}

    title_template = step_params.get(APPROVAL_NOTIFICATION_TITLE_PARAM)
    if isinstance(title_template, str) and title_template.strip():
        notification_templates["title"] = title_template

    body_template = step_params.get(APPROVAL_NOTIFICATION_BODY_PARAM)
    if isinstance(body_template, str) and body_template.strip():
        notification_templates["body"] = body_template

    if notification_templates:
        meta_json["notification_templates"] = notification_templates

    return meta_json


@dataclass
class ApprovalOutput:
    """Output from creating an approval request.

    ``title``/``message`` carry the rendered text the request was created with
    (None in histories recorded before rendering existed: use the input's).
    """

    approval_id: str
    status: str
    title: str | None = None
    message: str | None = None


#: ``CreateApprovalPayload.title`` column bound.
_APPROVAL_TITLE_MAX = 255

#: Bound on a rendered approval message, cut with an ellipsis. The column is
#: unbounded, but the text is stored, echoed into run events and sent to
#: every notification channel, and a template that dumps ``targets`` or a
#: step output can grow without limit; this matches the schema's usual
#: long-text bound. Text written without templates is left as written.
_APPROVAL_MESSAGE_MAX = 4096


def _bound_text(text: str, limit: int) -> str:
    """Cut ``text`` to ``limit`` characters, marking the cut with an ellipsis."""
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


#: ``RetryPolicy.maximum_attempts`` of ``create_approval_request``. Until the
#: last attempt, a template that needs step outputs or variables the API
#: could not serve fails the attempt so the next one renders it again.
APPROVAL_CREATE_MAX_ATTEMPTS = 3


class ApprovalContextUnavailableError(RuntimeError):
    """An approval template needs run data the API could not serve; retry."""


@dataclass(frozen=True)
class RenderedApproval:
    """An approval's text as it is created, and why a template kept its raw text."""

    title: str
    message: str | None
    render_error: str | None = None


def _is_last_approval_attempt() -> bool:
    try:
        return activity.info().attempt >= APPROVAL_CREATE_MAX_ATTEMPTS
    except RuntimeError:  # not in an activity: nothing will retry
        return True


def _template_globals(texts: list[str]) -> set[str]:
    """Names the templates read from the context (a syntax error reads none)."""
    from jinja2 import TemplateSyntaxError, meta

    from packages.core.templates.filters import CUSTOM_FILTERS
    from packages.core.templates.sandbox import BoundedSandboxedEnvironment

    # A bare env: one whose globals hold the context reports none of them.
    # Only parsed, never rendered; sandboxed like every other env here. It
    # knows the project's filters, since an unknown filter fails to compile
    # and would read as a template that reads nothing.
    env = BoundedSandboxedEnvironment()
    env.filters.update(CUSTOM_FILTERS)
    names: set[str] = set()
    for text in texts:
        try:
            names |= meta.find_undeclared_variables(env.parse(text))
        except TemplateSyntaxError:
            continue
    return names


async def _render_approval_text(approval_input: ApprovalInput) -> RenderedApproval:
    """Render template syntax in an approval's title and message.

    Uses the sandboxed control-flow context (``steps``, ``inputs``, ``vars``,
    ``run.vars``, ``targets``, run metadata) and deliberately no
    ``secret()``/``env()``/``file()``: the text is stored and shown to
    approvers. Text without template syntax is returned untouched.

    When a template reads step outputs or variables that the API could not
    serve, the attempt fails (:class:`ApprovalContextUnavailableError`) so
    the activity's retry renders it again; on the last attempt the approval
    is created anyway, with a note in the message. A template that fails to
    render keeps its raw text and its error is returned as ``render_error``,
    and a title that renders blank keeps its raw text, so an approval is
    never lost to a typo. A rendered message is bounded by
    ``_APPROVAL_MESSAGE_MAX``.
    """
    from packages.core.templates import contains_jinja

    title, message = approval_input.title, approval_input.message
    templates = [text for text in (title, message) if text and contains_jinja(text)]
    if not templates:
        return RenderedApproval(_nonblank_approval_title(title, approval_input), message)

    context_failures: list[str] = []
    env = await _build_expression_env(
        run_id=approval_input.run_id,
        resolved_inputs=approval_input.resolved_inputs,
        run_vars=approval_input.run_vars,
        loop_frames=approval_input.loop_frames,
        flow_name=approval_input.flow_name,
        run_name=approval_input.run_name,
        targets=approval_input.targets,
        org_id=approval_input.org_id,
        org_slug=approval_input.org_slug,
        context_failures=context_failures,
    )
    read = _template_globals(templates)
    missing = " and ".join(p for p in context_failures if _CONTEXT_GLOBALS[p] in read)
    if missing and not _is_last_approval_attempt():
        raise ApprovalContextUnavailableError(
            f"The run's {missing} could not be loaded to render the approval text "
            f"(run_id={approval_input.run_id}, step_id={approval_input.step_id}); retrying"
        )

    render_errors: list[str] = []

    def _render(text: str, field: str) -> str:
        if not contains_jinja(text):
            return text
        try:
            return str(env.from_string(text).render())
        except Exception as exc:
            # The env has no secret helpers, so the error text (a missing
            # name, a syntax error) is safe to log and store.
            error = f"{type(exc).__name__}: {str(exc)[:200]}"
            render_errors.append(f"{field}: {error}")
            logger.warning(
                "Approval %s template did not render; keeping its text "
                "(run_id=%s, step_id=%s, error=%s)",
                field,
                approval_input.run_id,
                approval_input.step_id,
                error,
            )
            return text

    rendered_title = _render(title, "title")
    if not rendered_title.strip():
        logger.warning(
            "Approval title template rendered blank; keeping its text (run_id=%s, step_id=%s)",
            approval_input.run_id,
            approval_input.step_id,
        )
        rendered_title = title
    rendered_message = _render(message, "message") if message else message
    if rendered_message and message and contains_jinja(message):
        rendered_message = _bound_text(rendered_message, _APPROVAL_MESSAGE_MAX)
    if missing:
        logger.warning(
            "Approval text rendered without the run's %s, which could not be loaded "
            "(run_id=%s, step_id=%s)",
            missing,
            approval_input.run_id,
            approval_input.step_id,
        )
        note = (
            f"Note: the run's {missing} could not be loaded when this approval was "
            "created, so template values in this text may be missing or shown as written."
        )
        rendered_message = f"{rendered_message}\n\n{note}" if rendered_message else note
    return RenderedApproval(
        _nonblank_approval_title(rendered_title, approval_input),
        rendered_message,
        "; ".join(render_errors) or None,
    )


def _nonblank_approval_title(title: str, approval_input: ApprovalInput) -> str:
    """Bound the title, replacing a blank one (the API refuses it) with the default."""
    if not title.strip():
        step_name = approval_input.meta_json.get("step_name") or approval_input.step_id
        logger.warning(
            "Approval title is blank; using the default (run_id=%s, step_id=%s)",
            approval_input.run_id,
            approval_input.step_id,
        )
        title = f"Approval required: {step_name}"
    return title[:_APPROVAL_TITLE_MAX]


# ============================================================
# Wait-for-window Activities
# ============================================================

#: Bound on a rendered wait-for-window message, cut with an ellipsis. It is
#: stored on run events and shown on the run page and in the Runs list.
WAIT_WINDOW_MESSAGE_MAX = 1024


@dataclass
class WaitWindowMessageInput:
    """A ``wait_window`` node's message, and the run context it renders in."""

    run_id: str
    step_id: str
    message: str
    resolved_inputs: JsonDict | None = None
    run_vars: JsonDict | None = None
    targets: JsonDict | None = None
    flow_name: str = ""
    run_name: str = ""
    org_id: str = ""
    org_slug: str = ""


class WindowWaitApiError(RuntimeError):
    """The API did not take a maintenance-window call; the activity retries."""


async def _window_wait_call(
    method: str, endpoint: str, payload: JsonDict, *, ok_status: int = 200
) -> JsonDict:
    """Call the API for a maintenance-window wait, raising when it did not work.

    The other status activities return ``False`` on a failure and the run
    carries on. A window wait cannot: the run's status decides whether it
    holds a concurrency slot and whether its window can still be moved, and
    the step run's record is what the API moves. So these calls raise, and
    Temporal retries them until the API answers. A 4xx other than 408/429 is
    final (the step run or the run is gone): retrying would never help.
    """
    from temporalio.exceptions import ApplicationError

    client = _get_http_client()
    start_time = time.monotonic()
    try:
        response = await client.request(method, endpoint, json=payload)
    except Exception as exc:
        _record_http_metrics(endpoint, method, None, time.monotonic() - start_time, False)
        raise WindowWaitApiError(f"{method} {endpoint} failed: {type(exc).__name__}") from exc
    status_code = response.status_code
    success = status_code == ok_status
    _record_http_metrics(endpoint, method, status_code, time.monotonic() - start_time, success)
    if success:
        try:
            data = response.json()
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}
    message = f"{method} {endpoint} returned HTTP {status_code}"
    if 400 <= status_code < 500 and status_code not in (408, 429):
        raise ApplicationError(message, type="WindowWaitRefused", non_retryable=True)
    asked = rate_limit_wait(response)
    if asked is not None:
        # Temporal holds the wait, so no cap is needed: no worker sits it out.
        raise ApplicationError(
            message, type="WindowWaitApiError", next_retry_delay=timedelta(seconds=max(asked, 1.0))
        )
    raise WindowWaitApiError(message)


@activity.defn
async def set_run_status_strict(run_id: str, status: str) -> UpdateRunStatusOutput:
    """Set the run's status, or raise so the activity is retried.

    Used for the transitions into and out of ``WAITING_WINDOW`` (see
    :func:`_window_wait_call`); other transitions use ``update_run_status``.
    """
    activity.logger.info(f"Setting run status: run_id={run_id}, status={status}")
    data = await _window_wait_call("PATCH", f"/internal/runs/{run_id}", {"status": status})
    notification = data.get("notification")
    return UpdateRunStatusOutput(
        success=True, notification=notification if isinstance(notification, dict) else None
    )


@activity.defn
async def emit_run_event_strict(
    run_id: str, step_id: str | None, phase: str | None, message: str, attrs: JsonDict
) -> bool:
    """Record a run log event, or raise so the activity is retried.

    For an event the API decides on, not only shows: a step-mode pause's
    event tells the resume endpoint that step mode made the pause.
    ``emit_run_event`` returns ``False`` on a failure, which no retry policy
    sees.
    """
    activity.logger.info(f"Emitting event (strict): run_id={run_id}, message={message}")
    await _window_wait_call(
        "POST",
        f"/internal/runs/{run_id}/events",
        {"step_id": step_id, "phase": phase, "kind": "log", "message": message, "attrs": attrs},
        ok_status=201,
    )
    return True


@dataclass
class RecordWindowWaitInput:
    """A wait a ``wait_window`` node starts: what the API records on its step run."""

    step_run_id: str
    input_name: str
    window: JsonDict
    message: str = ""


@activity.defn
async def record_window_wait(wait_input: RecordWindowWaitInput) -> bool:
    """Record a pending maintenance-window wait on its step run, or raise.

    The record is what "move window" and "start now" act on, and what the run
    list and the run page show (``apps/api/services/run_windows.py``).
    """
    await _window_wait_call(
        "PATCH",
        f"/internal/step-runs/{wait_input.step_run_id}",
        {
            "status": StepStatus.RUNNING.value,
            "result_json": {
                "window_wait": {
                    "input": wait_input.input_name,
                    "window": wait_input.window,
                    "message": wait_input.message or None,
                }
            },
        },
    )
    return True


@dataclass
class SettleWindowWaitInput:
    """The wait to settle and the window the workflow waited for."""

    step_run_id: str
    window: JsonDict


@dataclass
class SettleWindowWaitOutput:
    """How the API settled a wait (see ``settle_window_wait`` in the API).

    ``settled`` False means the window was moved: ``window`` is the one to
    wait for now. Otherwise ``outcome`` is ``open``, ``early`` (started before
    the window by an operator), ``missed`` or ``cancelled``.
    """

    settled: bool
    outcome: str = ""
    window: JsonDict | None = None


@activity.defn
async def settle_window_wait(settle_input: SettleWindowWaitInput) -> SettleWindowWaitOutput:
    """End a maintenance-window wait through the API, or raise.

    The API decides, under the run's row lock and at its own clock: a wait
    whose window was moved is not settled, "start now" wins, and a window
    that is over is missed however long this call was retried.
    """
    data = await _window_wait_call(
        "POST",
        f"/internal/step-runs/{settle_input.step_run_id}/window-wait/settle",
        {"window": settle_input.window},
    )
    window = data.get("window")
    return SettleWindowWaitOutput(
        settled=data.get("settled") is True,
        outcome=str(data.get("outcome") or ""),
        window=window if isinstance(window, dict) else None,
    )


@activity.defn
async def render_wait_window_message(message_input: WaitWindowMessageInput) -> str:
    """Render template syntax in a ``wait_window`` node's message.

    Each run can then say what it is for, from its own inputs:
    ``Change {{ inputs.change_ticket }}``. The context is the sandboxed one an
    approval's text renders in (``inputs``, ``steps``, ``vars``, ``run.vars``,
    ``targets``, run metadata), deliberately without ``secret()``, ``env()``
    or ``file()``: the text is stored and shown to everyone who can read the
    run. A template that fails to render keeps its raw text, so the wait never
    fails over its message. The result is bounded by
    :data:`WAIT_WINDOW_MESSAGE_MAX`.
    """
    from packages.core.templates import contains_jinja

    message = message_input.message
    if not contains_jinja(message):
        return message
    env = await _build_expression_env(
        run_id=message_input.run_id,
        resolved_inputs=message_input.resolved_inputs,
        run_vars=message_input.run_vars,
        loop_frames=None,
        flow_name=message_input.flow_name,
        run_name=message_input.run_name,
        targets=message_input.targets,
        org_id=message_input.org_id,
        org_slug=message_input.org_slug,
        # Best-effort, like the approval text: a part that cannot be loaded
        # is empty, and a template that needs it keeps its raw text.
        context_failures=[],
    )
    try:
        rendered = str(env.from_string(message).render())
    except Exception as exc:
        # The env has no secret helpers, so the error text is safe to log.
        logger.warning(
            "Wait-for-window message template did not render; keeping its text "
            "(run_id=%s, step_id=%s, error=%s: %s)",
            message_input.run_id,
            message_input.step_id,
            type(exc).__name__,
            str(exc)[:200],
        )
        return message
    return _bound_text(rendered.strip() or message, WAIT_WINDOW_MESSAGE_MAX)


@activity.defn
async def create_approval_request(approval_input: ApprovalInput) -> ApprovalOutput:
    """Create an approval request in the API.

    This activity is idempotent - if an approval already exists for
    (run_id, step_run_id), it returns the existing one.

    Args:
        approval_input: Approval request details.

    Returns:
        ApprovalOutput with approval_id and status.
    """
    activity.logger.info(
        f"Creating approval request: run_id={approval_input.run_id}, "
        f"step_id={approval_input.step_id}"
    )

    rendered = await _render_approval_text(approval_input)
    title, message = rendered.title, rendered.message
    meta_json = approval_input.meta_json
    if rendered.render_error:
        # Kept on the request so the author can tell a typo from the text.
        meta_json = {**meta_json, "render_error": rendered.render_error}
    endpoint = f"/internal/runs/{approval_input.run_id}/approvals"
    client = _get_http_client()
    start_time = time.monotonic()

    try:
        response = await client.post(
            endpoint,
            json={
                "step_run_id": approval_input.step_run_id,
                "step_id": approval_input.step_id,
                "title": title,
                "message": message,
                "timeout_seconds": approval_input.timeout_seconds,
                "meta_json": meta_json,
                "kind": approval_input.kind,
                "source": "external" if approval_input.external_provider else "internal",
                "external_provider": approval_input.external_provider,
            },
            timeout=30,  # Longer timeout for approval creation
        )
        duration = time.monotonic() - start_time
        if response.status_code in (200, 201):
            _record_http_metrics(endpoint, "POST", response.status_code, duration, True)
            data = response.json()
            return ApprovalOutput(
                approval_id=data["id"],
                status=data["status"],
                title=data.get("title") or title,
                message=data.get("message") if "message" in data else message,
            )
        else:
            _record_http_metrics(endpoint, "POST", response.status_code, duration, False)
            raise RuntimeError(f"Failed to create approval: {response.status_code} {response.text}")
    except Exception as e:
        if not isinstance(e, RuntimeError):
            _record_http_metrics(endpoint, "POST", None, time.monotonic() - start_time, False)
        activity.logger.error(f"Failed to create approval request: {type(e).__name__}: {e!r}")
        raise


def _kept_decision(response: Any, approval_id: str) -> dict[str, Any] | None:
    """The saved decision a 409 from the approval update carries, if it is one for ``approval_id``."""
    try:
        body = response.json()
    except ValueError:
        return None
    decision = body.get("decision") if isinstance(body, dict) else None
    if not isinstance(decision, dict) or decision.get("approval_id") != approval_id:
        return None
    return decision


@activity.defn
async def update_approval_status(
    approval_id: str,
    status: str,
    decided_by: str | None = None,
    comment: str | None = None,
) -> bool | dict[str, Any]:
    """Update an approval request status.

    Used primarily for timeout/expiry or cancellation.

    Args:
        approval_id: The approval request ID.
        status: New status (EXPIRED, CANCELLED, etc.).
        decided_by: Who made the decision (optional).
        comment: Decision comment (optional).

    Returns:
        True if successful. For an approval already decided (the API kept the
        decision, 409), the ``approval_decision`` signal of that decision, so a
        workflow that timed out without hearing it acts on it; False otherwise.
    """
    activity.logger.info(f"Updating approval status: approval_id={approval_id}, status={status}")

    endpoint = f"/internal/approvals/{approval_id}"
    client = _get_http_client()
    start_time = time.monotonic()

    try:
        response = await client.patch(
            endpoint,
            json={
                "status": status,
                "decided_at": datetime.now(UTC).isoformat(),
                "decided_by": decided_by,
                "decision_comment": comment,
            },
        )
        success = response.status_code == 200
        _record_http_metrics(
            endpoint, "PATCH", response.status_code, time.monotonic() - start_time, success
        )
        if response.status_code == 409:
            # The approval was decided, but the workflow never received the
            # decision. The API keeps the decision rather than overwrite it, and
            # sends it back for the workflow to act on.
            activity.logger.warning(
                f"Approval {approval_id} was already decided; kept its decision instead of "
                f"setting {status}"
            )
            decision = _kept_decision(response, approval_id)
            if decision is not None:
                return decision
        return success
    except Exception as e:
        _record_http_metrics(endpoint, "PATCH", None, time.monotonic() - start_time, False)
        activity.logger.error(f"Failed to update approval status: {type(e).__name__}: {e!r}")
        return False


# ============================================================
# Dynamic StepRun Creation
# ============================================================


@dataclass
class CreateStepRunInput:
    """Input for creating a StepRun dynamically."""

    run_id: str
    step_id: str  # Node ID in graph
    name: str
    handler: str
    # The node's free-form key=value tags, snapshotted onto the step run.
    tags: JsonDict = field(default_factory=dict)
    max_attempts: int = 1


@dataclass
class CreateStepRunOutput:
    """Output from creating a StepRun."""

    step_run_id: str
    sequence: int


@activity.defn
async def create_step_run(input: CreateStepRunInput) -> CreateStepRunOutput:
    """Create a StepRun row dynamically via the internal API.

    This activity creates StepRuns when nodes are scheduled,
    not pre-created at run start.

    Args:
        input: StepRun creation parameters

    Returns:
        CreateStepRunOutput with the new step_run_id and sequence
    """
    activity.logger.info(f"Creating StepRun: run_id={input.run_id}, step_id={input.step_id}")

    endpoint = f"/internal/runs/{input.run_id}/step-runs"
    client = _get_http_client()
    start_time = time.monotonic()

    try:
        response = await client.post(
            endpoint,
            json={
                "step_id": input.step_id,
                "name": input.name,
                "tags": input.tags,
                "handler": input.handler,
                "max_attempts": input.max_attempts,
            },
        )
        response.raise_for_status()
        _record_http_metrics(
            endpoint, "POST", response.status_code, time.monotonic() - start_time, True
        )
        data = response.json()
        return CreateStepRunOutput(
            step_run_id=data["id"],
            sequence=data["sequence"],
        )
    except Exception as e:
        _record_http_metrics(endpoint, "POST", None, time.monotonic() - start_time, False)
        activity.logger.error(f"Failed to create StepRun: {type(e).__name__}: {e!r}")
        raise


# ============================================================
# Shared-worker assignment
# ============================================================


@dataclass
class AssignSharedWorkerInput:
    """Input for pinning a run to a shared worker."""

    run_id: str
    requested_worker: str | None = None
    required_capability: str | None = None


@dataclass
class AssignSharedWorkerOutput:
    """Output from a shared-worker assignment."""

    shared_worker_id: str
    shared_task_queue: str


@activity.defn
async def assign_run_shared_worker(input: AssignSharedWorkerInput) -> AssignSharedWorkerOutput:
    """Idempotently pin a run to a single shared worker via the internal API.

    The API returns the existing assignment when the run is already pinned, so
    this activity is safe to retry.
    """
    activity.logger.info(
        f"Assigning shared worker: run_id={input.run_id}, "
        f"requested_worker={input.requested_worker!r}"
    )

    endpoint = f"/internal/runs/{input.run_id}/assign-shared-worker"
    client = _get_http_client()
    start_time = time.monotonic()

    try:
        response = await client.post(
            endpoint,
            json={
                "requested_worker": input.requested_worker,
                "required_capability": input.required_capability,
            },
        )
        response.raise_for_status()
        _record_http_metrics(
            endpoint, "POST", response.status_code, time.monotonic() - start_time, True
        )
        data = response.json()
        return AssignSharedWorkerOutput(
            shared_worker_id=data["shared_worker_id"],
            shared_task_queue=data["shared_task_queue"],
        )
    except Exception as e:
        _record_http_metrics(endpoint, "POST", None, time.monotonic() - start_time, False)
        activity.logger.error(f"Failed to assign shared worker: {type(e).__name__}: {e!r}")
        raise


@activity.defn
async def cleanup_shared_workspace(run_id: str) -> None:
    """Remove a run's shared workspace directory on this (pinned) worker.

    Best-effort: a failure here is logged but never fails the run, since a
    startup janitor reclaims orphaned directories.
    """
    import os
    import shutil

    settings = get_settings()
    if not settings.shared_workspaces_enabled:
        return
    if not run_id or not run_id.strip():
        return

    path = os.path.join(settings.shared_workspace_root, run_id)
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
            activity.logger.info(f"Removed shared workspace for run {run_id}")
    except OSError as e:
        activity.logger.warning(f"Failed to remove shared workspace {path}: {e!r}")


# ============================================================
# Notification Dispatch Activities
# ============================================================


@dataclass
class NotificationDestinationInfo:
    """Information about a notification destination."""

    id: str
    name: str
    type: str
    config_json: JsonDict


@dataclass
class DispatchNotificationInput:
    """Input for dispatching a notification."""

    run_id: str
    event: str
    destinations: list[NotificationDestinationInfo | NotificationDestinationInfoPayload]
    run_context: JsonDict | None = None
    approval_context: JsonDict | None = None
    extra: JsonDict | None = None
    custom_title: str | None = None
    custom_message: str | None = None
    notification_templates: dict[str, str] | None = None
    default_notification_templates: dict[str, str] | None = None
    # Organization the run belongs to; scopes template resolution during
    # message formatting. Empty only for pre-tenancy histories.
    org_id: str = ""
    org_slug: str = ""
    # Designated shared org at run creation (empty = none).
    shared_org_slug: str = ""


@dataclass
class DispatchNotificationOutput:
    """Output from dispatching notifications."""

    sent: int
    failed: int
    failures: list[dict[str, str]]


@activity.defn
async def dispatch_notification(input: DispatchNotificationInput) -> DispatchNotificationOutput:
    """Dispatch notifications to configured destinations.

    This activity is called by the workflow to send notifications for
    flow-level events (run started, completed, failed, etc.).

    Args:
        input: Notification dispatch parameters

    Returns:
        DispatchNotificationOutput with sent/failed counts and failure details
    """
    from .notifications import format_and_send
    from .template_resolver import reset_run_org_context, set_run_org_context

    # Notification templates resolve secrets/vars: bind the run's org so
    # resolution is confined to it, and reset it in the finally so the value
    # cannot bleed into a later task that reuses this context.
    org_token = set_run_org_context(input.org_id, input.org_slug, input.shared_org_slug)
    try:
        activity.logger.info(
            f"Dispatching notification: run_id={input.run_id}, event={input.event}, "
            f"destinations={len(input.destinations)}"
        )

        total_sent = 0
        total_failed = 0
        all_failures: list[dict[str, str]] = []

        for dest in input.destinations:
            if isinstance(dest, NotificationDestinationInfo):
                destination = dest
            else:
                payload = dest
                destination = NotificationDestinationInfo(
                    id=payload["id"],
                    name=payload["name"],
                    type=payload["type"],
                    config_json=payload["config_json"],
                )
            result = await format_and_send(
                destination_id=destination.id,
                destination_name=destination.name,
                destination_type=destination.type,
                destination_config=destination.config_json,
                event=input.event,
                run_context=input.run_context,
                approval_context=input.approval_context,
                extra=input.extra,
                custom_title=input.custom_title,
                custom_message=input.custom_message,
                notification_templates=input.notification_templates,
                default_notification_templates=input.default_notification_templates,
            )

            total_sent += result.sent
            total_failed += result.failed
            all_failures.extend(
                {"destination": f.destination_name, "error": f.error} for f in result.failures
            )

        activity.logger.info(
            f"Notification dispatch complete: run_id={input.run_id}, event={input.event}, "
            f"sent={total_sent}, failed={total_failed}"
        )

        return DispatchNotificationOutput(
            sent=total_sent,
            failed=total_failed,
            failures=all_failures,
        )
    finally:
        reset_run_org_context(org_token)


@activity.defn
async def record_notification_event(
    run_id: str,
    event: str,
    destination_names: list[str],
    sent: int,
    failed: int,
    failures: list[dict[str, str]] | None = None,
) -> bool:
    """Record a notification event in the run timeline.

    This activity records a RunEvent for the notification dispatch,
    allowing it to appear in the run's event timeline.

    Args:
        run_id: The run ID
        event: The notification event type
        destination_names: Names of destinations notified
        sent: Number of notifications sent successfully
        failed: Number of notifications that failed
        failures: List of failure details (optional)

    Returns:
        True if event was recorded successfully
    """
    activity.logger.info(
        f"Recording notification event: run_id={run_id}, event={event}, "
        f"sent={sent}, failed={failed}"
    )

    if failed > 0:
        if sent == 0:
            message = f"Notification failed for {event} to {', '.join(destination_names)}"
            status = "failed"
        else:
            message = f"Notification for {event}: {sent} sent, {failed} failed"
            status = "completed_with_failures"
    else:
        message = f"Notification sent for {event} to {', '.join(destination_names)}"
        status = "sent"

    attrs = {
        "event": event,
        "destinations": destination_names,
        "sent": sent,
        "failed": failed,
        "status": status,
    }
    if failures:
        attrs["failures"] = failures

    # Use the existing emit_run_event to record the notification event
    return await emit_run_event(
        run_id=run_id,
        step_run_id=None,
        step_id=None,
        phase=None,
        kind="notification",
        message=message,
        attrs=attrs,
    )
