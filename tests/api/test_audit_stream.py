# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The audit stream: sink registry, event formats, config checks and the dispatcher."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from hegemony_audit_sink_sdk import (
    AuditEventBatch,
    AuditSinkContext,
    BatchAck,
    EventFormat,
    PermanentDeliveryError,
    RetryableDeliveryError,
    Severity,
)
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.api.models import AuditLog, AuditSink, AuditStreamLease
from apps.api.services.audit_sequence import sequence_audit_entries
from apps.api.services.audit_stream import (
    dispatcher as dispatcher_module,
    metrics as metrics_module,
    registry,
)
from apps.api.services.audit_stream.config import sink_config_errors
from apps.api.services.audit_stream.dispatcher import (
    AuditStreamDispatcher,
    _SinkSnapshot,
    acquire_lease,
    backoff_seconds,
    release_lease,
)
from apps.api.services.audit_stream.events import build_event
from apps.api.services.audit_stream.services import (
    PlatformSinkServices,
    is_local_address,
    is_sink_secret_ref,
)
from packages.core.enums import AuditSinkStatus
from packages.core.settings import get_settings

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class _FakeServices:
    async def resolve_secret_ref(self, ref, *, source):
        return ref

    def validate_secret_ref(self, ref, *, field_name, required=False):
        return ref

    async def ssl_context(self, *, client_cert_ref=None, client_key_ref=None):
        raise NotImplementedError

    def check_destination(self, host, port):
        return None

    async def resolve_destination(self, host, port):
        return [host]


class FakeSink:
    """A transport that records what it was sent and answers as told."""

    def __init__(self) -> None:
        self.batches: list[AuditEventBatch] = []
        self.answer: Callable[[AuditEventBatch], Any] = lambda batch: BatchAck(len(batch.events))

    async def send_batch(self, context: AuditSinkContext, batch: AuditEventBatch) -> BatchAck:
        self.batches.append(batch)
        result = self.answer(batch)
        if isinstance(result, BaseException):
            raise result
        return result

    async def check(self, context: AuditSinkContext) -> None:
        return None


def _info(fake: FakeSink, **overrides: Any) -> registry.SinkTypeInfo:
    values: dict[str, Any] = {
        "sink_type": "fake",
        "display_name": "Fake",
        "description": "Records batches",
        "config_schema": {
            "type": "object",
            "properties": {"url": {"type": "string"}, "token": {"x_secret_ref": True}},
            "required": ["url"],
        },
        "formats": (EventFormat.HEGEMONY_JSON, EventFormat.CEF, EventFormat.OCSF_JSON),
        "send_batch": fake.send_batch,
        "check": fake.check,
    }
    values.update(overrides)
    return registry.SinkTypeInfo(**values)


@pytest.fixture
def fake() -> Any:
    sink = FakeSink()
    registry.reset_for_tests({"fake": _info(sink)})
    yield sink
    registry.reset_for_tests(None)


@pytest_asyncio.fixture
async def factory(db_engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(db_engine, expire_on_commit=False, class_=AsyncSession)


def _entry(minute: int, *, outcome: str = "success", name: str | None = "edge-1") -> AuditLog:
    return AuditLog(
        id=uuid4(),
        org_id=None,
        ts=T0 + timedelta(minutes=minute),
        event_type="entity.created",
        actor_sub="sub-alice",
        actor_username="alice",
        actor_auth_method="jwt",
        resource_type="device",
        resource_id=str(uuid4()),
        resource_name=name,
        action="create",
        outcome=outcome,
        details_json={"after": {"name": name}},
        client_ip="192.0.2.7",
    )


async def _add_sink(db: AsyncSession, **values: Any) -> AuditSink:
    sink = AuditSink(
        name=values.pop("name", "siem"),
        sink_type=values.pop("sink_type", "fake"),
        event_format=values.pop("event_format", EventFormat.HEGEMONY_JSON),
        config=values.pop("config", {"url": "https://siem.example"}),
        enabled=values.pop("enabled", True),
        delivered_seq=values.pop("delivered_seq", 0),
        status=values.pop("status", AuditSinkStatus.HEALTHY.value),
        consecutive_failures=values.pop("consecutive_failures", 0),
        created_at=T0,
        **values,
    )
    db.add(sink)
    await db.commit()
    return sink


async def _sink(db: AsyncSession, sink_id) -> AuditSink:
    db.expire_all()
    return (await db.execute(select(AuditSink).where(AuditSink.id == sink_id))).scalar_one()


async def _entries(db: AsyncSession, event_type: str) -> list[AuditLog]:
    rows = await db.execute(select(AuditLog).where(AuditLog.event_type == event_type))
    return list(rows.scalars().all())


def _dispatcher(factory, holder: str = "me") -> AuditStreamDispatcher:
    return AuditStreamDispatcher(factory, holder=holder, services=_FakeServices())


async def _pass(dispatcher: AuditStreamDispatcher) -> bool:
    """One pass with its sends finished; ``True`` when work is left over."""
    more = await dispatcher.run_once()
    results = await dispatcher.wait_idle()
    return more or any(result.more for result in results)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_the_registry_refuses_bad_names_formats_and_limits(fake: FakeSink) -> None:
    def register(sink_type: str, formats: list[str], max_batch_events: int = 500) -> None:
        registry.AuditSinkRegistry().register_sink_type(
            sink_type=sink_type,
            display_name="X",
            description="x",
            formats=formats,
            send_batch=fake.send_batch,
            max_batch_events=max_batch_events,
        )

    with pytest.raises(ValueError, match="lower-case"):
        register("Bad Name", ["hegemony.v1"])
    with pytest.raises(ValueError, match="already registered"):
        register("fake", ["hegemony.v1"])
    with pytest.raises(ValueError, match="known event formats"):
        register("other", ["xml"])
    with pytest.raises(ValueError, match="at least one event"):
        register("other", ["hegemony.v1"], max_batch_events=0)


def test_a_preset_sends_through_its_base_type_with_the_config_it_builds(fake: FakeSink) -> None:
    registry.AuditSinkRegistry().register_preset(
        sink_type="vendor",
        display_name="Vendor",
        description="Vendor preset",
        base_sink_type="fake",
        build_config=lambda config: {"url": f"https://{config['host']}/ingest"},
    )

    resolved = registry.resolve("vendor", {"host": "logs.example"})

    assert resolved.transport.sink_type == "fake"
    assert resolved.config == {"url": "https://logs.example/ingest"}
    vendor = registry.get_sink_type("vendor")
    assert vendor is not None
    assert registry.formats_of(vendor) == _info(fake).formats
    assert [info.sink_type for info in registry.list_sink_types()] == ["fake", "vendor"]


def test_a_preset_whose_base_is_missing_is_hidden_and_does_not_resolve(fake: FakeSink) -> None:
    registry.AuditSinkRegistry().register_preset(
        sink_type="orphan",
        display_name="Orphan",
        description="No base",
        base_sink_type="missing",
        build_config=dict,
    )

    assert [info.sink_type for info in registry.list_sink_types()] == ["fake"]
    with pytest.raises(LookupError, match="missing"):
        registry.resolve("orphan", {})
    with pytest.raises(LookupError, match="not installed"):
        registry.resolve("nope", {})


# ---------------------------------------------------------------------------
# Config checks and services
# ---------------------------------------------------------------------------


def test_the_save_check_names_every_problem(fake: FakeSink) -> None:
    assert sink_config_errors("fake", "hegemony.v1", {"url": "https://x"}) == []
    assert sink_config_errors("nope", "hegemony.v1", {})[0].startswith("Unknown audit sink type")

    errors = sink_config_errors("fake", "ocsf", {"token": "hunter2"})

    assert any("Format 'ocsf' is not available" in error for error in errors)
    assert any("Missing required config fields: url" in error for error in errors)
    assert any("'token'" in error and "secret references" in error for error in errors)


def test_the_save_check_runs_a_presets_build_config(fake: FakeSink) -> None:
    def build(config: dict[str, Any]) -> dict[str, Any]:
        raise ValueError("index names cannot contain spaces")

    registry.AuditSinkRegistry().register_preset(
        sink_type="vendor",
        display_name="Vendor",
        description="Vendor preset",
        base_sink_type="fake",
        build_config=build,
    )

    assert sink_config_errors("vendor", "hegemony.v1", {}) == [
        "The 'vendor' preset refused the config: index names cannot contain spaces"
    ]


def test_the_save_check_applies_the_transports_secret_rule_to_what_a_preset_builds(
    fake: FakeSink,
) -> None:
    """A preset that forgets to mark its credential field cannot pass a value through."""

    def build(config: dict[str, Any]) -> dict[str, Any]:
        return {"url": "https://vendor.example", "token": config.get("api_key")}

    registry.AuditSinkRegistry().register_preset(
        sink_type="vendor",
        display_name="Vendor",
        description="Vendor preset",
        base_sink_type="fake",
        config_schema={"type": "object", "properties": {"api_key": {"type": "string"}}},
        build_config=build,
    )

    [error] = sink_config_errors("vendor", "hegemony.v1", {"api_key": "hunter2"})
    assert "puts a value into 'token'" in error
    assert "hunter2" not in error
    assert sink_config_errors("vendor", "hegemony.v1", {"api_key": "{{ env('KEY') }}"}) == []


def test_an_unexpected_preset_failure_is_reported_by_type_only(fake: FakeSink) -> None:
    def build(config: dict[str, Any]) -> dict[str, Any]:
        raise KeyError(f"no field for {config['api_key']}")

    registry.AuditSinkRegistry().register_preset(
        sink_type="vendor",
        display_name="Vendor",
        description="Vendor preset",
        base_sink_type="fake",
        build_config=build,
    )

    assert sink_config_errors("vendor", "hegemony.v1", {"api_key": "hunter2"}) == [
        "The 'vendor' preset failed: KeyError"
    ]


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("{{ secret('openbao://siem/token') }}", True),
        ('{{env("SIEM_TOKEN")}}', True),
        ("{{ file('siem-token') }}", True),
        ("hunter2", False),
        ("Bearer {{ env('SIEM_TOKEN') }}", False),
        ("{{ secret('a') }}{{ secret('b') }}", False),
        (42, False),
    ],
)
def test_a_credential_field_holds_exactly_one_reference(value: object, ok: bool) -> None:
    assert is_sink_secret_ref(value) is ok


@pytest.mark.parametrize(
    ("address", "local"),
    [
        ("127.0.0.1", True),
        ("169.254.169.254", True),
        ("::1", True),
        ("0.0.0.0", True),
        ("224.0.0.1", True),
        ("fd00:ec2::254", True),
        ("::ffff:127.0.0.1", True),
        ("10.0.0.5", False),
        ("192.0.2.10", False),
        ("2001:db8::1", False),
    ],
)
def test_local_and_metadata_addresses_are_refused_private_ones_are_not(
    address: str, local: bool
) -> None:
    assert is_local_address(ipaddress.ip_address(address)) is local


def test_the_destination_check_refuses_loopback_unless_allowed(
    factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    services = PlatformSinkServices(factory)
    with pytest.raises(PermissionError, match="local or metadata"):
        services.check_destination("127.0.0.1", 514)
    with pytest.raises(PermissionError, match="valid destination port"):
        services.check_destination("192.0.2.10", 0)
    services.check_destination("192.0.2.10", 6514)

    monkeypatch.setattr(get_settings(), "audit_stream_allow_local_destinations", True)
    services.check_destination("127.0.0.1", 514)


def _answers(*addresses: str):
    """A stand-in for ``loop.getaddrinfo`` that answers ``addresses``."""

    async def getaddrinfo(host, port, *, type=0, **_):
        return [
            (socket.AF_INET6 if ":" in a else socket.AF_INET, type, 6, "", (a, port))
            for a in addresses
        ]

    return getaddrinfo


def _no_blocking_lookup(*_args, **_kwargs):
    raise AssertionError("resolve_destination must not call the blocking socket.getaddrinfo")


@pytest.mark.asyncio
async def test_resolve_destination_returns_the_vetted_addresses_without_blocking(
    factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    services = PlatformSinkServices(factory)
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(socket, "getaddrinfo", _no_blocking_lookup)
    monkeypatch.setattr(loop, "getaddrinfo", _answers("192.0.2.10", "2001:db8::1", "192.0.2.10"))

    assert await services.resolve_destination("siem.example", 6514) == [
        "192.0.2.10",
        "2001:db8::1",
    ]
    assert await services.resolve_destination("[2001:db8::7]", 443) == ["2001:db8::7"]


@pytest.mark.asyncio
async def test_resolve_destination_refuses_a_name_with_any_local_address(
    factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    services = PlatformSinkServices(factory)
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", _answers("192.0.2.10", "169.254.169.254"))
    with pytest.raises(PermissionError, match="169.254.169.254"):
        await services.resolve_destination("rebind.example", 443)
    with pytest.raises(PermissionError, match="valid destination port"):
        await services.resolve_destination("192.0.2.10", 70000)

    monkeypatch.setattr(get_settings(), "audit_stream_allow_local_destinations", True)
    assert await services.resolve_destination("rebind.example", 443) == [
        "192.0.2.10",
        "169.254.169.254",
    ]


@pytest.mark.asyncio
async def test_resolve_destination_reports_a_name_that_does_not_resolve(
    factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(*_args, **_kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fails)
    with pytest.raises(OSError, match="Cannot resolve nowhere.example") as caught:
        await PlatformSinkServices(factory).resolve_destination("nowhere.example", 443)
    assert not isinstance(caught.value, PermissionError)  # retried, not a refusal


@pytest.mark.asyncio
async def test_a_reference_resolves_from_the_environment(
    factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIEM_TOKEN", "s3cret")
    services = PlatformSinkServices(factory)

    assert await services.resolve_secret_ref("{{ env('SIEM_TOKEN') }}", source="t") == "s3cret"
    assert await services.resolve_secret_ref(None, source="t") is None
    with pytest.raises(ValueError, match="must be a reference"):
        await services.resolve_secret_ref("s3cret", source="t")


# ---------------------------------------------------------------------------
# Event formats
# ---------------------------------------------------------------------------


def _numbered(minute: int = 0, **kwargs: Any) -> AuditLog:
    entry = _entry(minute, **kwargs)
    entry.seq = 7
    entry.details_json = {}
    return entry


def test_hegemony_v1_is_the_exports_object() -> None:
    event = build_event(_numbered(), EventFormat.HEGEMONY_JSON, instance_id="prod")
    body = json.loads(event.body)

    assert body["schema"] == "hegemony.v1"
    assert body["seq"] == 7
    assert event.seq == 7
    assert event.severity == Severity.INFORMATIONAL


def test_cloudevents_wraps_hegemony_v1_in_a_structured_envelope() -> None:
    entry = _numbered(outcome="denied")
    body = json.loads(build_event(entry, EventFormat.CLOUDEVENTS_JSON, instance_id="prod").body)

    assert body["specversion"] == "1.0"
    assert body["source"] == "urn:hegemony:prod"
    assert body["type"] == "sh.hegemony.audit.entity.created"
    assert body["id"] == str(entry.id)
    assert body["hegemonyseq"] == 7
    assert body["data"]["schema"] == "hegemony.v1"


def test_cef_escapes_header_and_extension_values() -> None:
    entry = _numbered(outcome="failure", name="core=1|edge\nrouter")
    line = build_event(entry, EventFormat.CEF, instance_id="prod").body.decode()

    assert line.startswith("CEF:0|Hegemony|Hegemony|")
    assert "|entity.created|create device|8|" in line
    assert "msg=core\\=1|edge\\nrouter" in line
    assert "\n" not in line
    assert "cn1=7" in line
    # org_id is empty on this entry, so neither the value nor its label is written.
    assert "cs1Label" not in line
    assert "cs2Label=resource_type cs2=device" in line


def test_an_unnumbered_entry_or_unsupported_format_is_refused() -> None:
    with pytest.raises(ValueError, match="numbered"):
        build_event(_entry(0), EventFormat.HEGEMONY_JSON, instance_id="prod")
    with pytest.raises(ValueError, match="not supported"):
        build_event(_numbered(), EventFormat.OCSF_JSON, instance_id="prod")


# ---------------------------------------------------------------------------
# Lease and backoff
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_instance_holds_the_lease_until_it_expires_or_is_released(
    db_session: AsyncSession,
) -> None:
    assert await acquire_lease(db_session, "a", now=T0)
    await db_session.commit()
    assert not await acquire_lease(db_session, "b", now=T0 + timedelta(seconds=5))
    assert await acquire_lease(db_session, "a", now=T0 + timedelta(seconds=5))
    await db_session.commit()

    later = T0 + timedelta(seconds=get_settings().audit_stream_lease_seconds + 10)
    assert await acquire_lease(db_session, "b", now=later)
    await db_session.commit()

    await release_lease(db_session, "b")
    await db_session.commit()
    row = (await db_session.execute(select(AuditStreamLease))).scalar_one()
    await db_session.refresh(row)
    assert row.holder is None
    assert await acquire_lease(db_session, "c", now=later)


def test_backoff_doubles_up_to_the_cap_and_honours_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "audit_stream_max_backoff_seconds", 60)
    monkeypatch.setattr("random.uniform", lambda a, b: 0.0)

    assert backoff_seconds(1) == 2.0
    # Days of failures: the exponent is clamped, so the cap applies, not OverflowError.
    assert 48.0 <= backoff_seconds(5000) <= 72.0
    assert backoff_seconds(3) == 8.0
    assert backoff_seconds(20) == 60.0
    assert backoff_seconds(1, retry_after=30) == 30.0


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pass_sends_numbered_entries_in_order_and_moves_the_checkpoint(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    db_session.add_all([_entry(2), _entry(0), _entry(1)])
    await db_session.commit()
    sink = await _add_sink(db_session)

    await _pass(_dispatcher(factory))

    assert [event.seq for event in fake.batches[0].events] == [1, 2, 3]
    assert fake.batches[0].content_type == "application/json"
    saved = await _sink(db_session, sink.id)
    assert saved.delivered_seq == 3
    assert saved.status == AuditSinkStatus.HEALTHY.value
    assert saved.last_delivered_at is not None


@pytest.mark.asyncio
async def test_a_disabled_failing_or_waiting_sink_gets_nothing(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    db_session.add(_entry(0))
    await db_session.commit()
    await _add_sink(db_session, name="off", enabled=False)
    await _add_sink(db_session, name="broken", status=AuditSinkStatus.FAILING.value)
    await _add_sink(
        db_session,
        name="later",
        status=AuditSinkStatus.RETRYING.value,
        next_attempt_at=datetime.now(UTC) + timedelta(hours=1),
    )

    await _pass(_dispatcher(factory))

    assert fake.batches == []


@pytest.mark.asyncio
async def test_only_the_lease_holder_sends(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    db_session.add(_entry(0))
    await db_session.commit()
    await _add_sink(db_session)
    assert await acquire_lease(db_session, "other")
    await db_session.commit()

    assert await _dispatcher(factory, holder="me").run_once() is False
    assert fake.batches == []


class _BlockedSink(FakeSink):
    """A transport that holds every batch until released."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def send_batch(self, context: AuditSinkContext, batch: AuditEventBatch) -> BatchAck:
        self.started.set()
        await self.release.wait()
        return await super().send_batch(context, batch)


@pytest.mark.asyncio
async def test_a_slow_sink_does_not_hold_up_the_others(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    db_session.add_all([_entry(minute) for minute in range(3)])
    await db_session.commit()
    blocked = _BlockedSink()
    registry.reset_for_tests(
        {
            "fake": _info(fake, max_batch_events=1),
            "slow": _info(blocked, sink_type="slow"),
        }
    )
    await _add_sink(db_session, name="fast")
    slow = await _add_sink(db_session, name="slow", sink_type="slow")
    dispatcher = _dispatcher(factory)

    await dispatcher.run_once()
    await blocked.started.wait()
    for _ in range(20):  # the loop's passes, without its waits
        if len(fake.batches) == 3:
            break
        await dispatcher.run_once()
        await asyncio.sleep(0.01)

    # The fast sink got all three single-entry batches while the slow one hung.
    assert [batch.events[0].seq for batch in fake.batches] == [1, 2, 3]
    assert blocked.batches == []
    blocked.release.set()
    await dispatcher.wait_idle()
    assert len(blocked.batches) == 1  # one send per sink at a time, never two
    assert (await _sink(db_session, slow.id)).delivered_seq == 3


@pytest.mark.asyncio
async def test_the_loop_renews_the_lease_while_a_send_is_in_flight(
    factory, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_session.add(_entry(0))
    await db_session.commit()
    blocked = _BlockedSink()
    registry.reset_for_tests({"fake": _info(blocked)})
    await _add_sink(db_session)
    renewals: list[str] = []
    real_acquire = dispatcher_module.acquire_lease

    async def counting_acquire(db, holder, **kwargs):
        renewals.append(holder)
        return await real_acquire(db, holder, **kwargs)

    monkeypatch.setattr(dispatcher_module, "acquire_lease", counting_acquire)
    monkeypatch.setattr(dispatcher_module, "lease_renew_interval", lambda: 0.02)
    monkeypatch.setattr(get_settings(), "audit_stream_poll_seconds", 60.0)
    stop = asyncio.Event()
    loop = asyncio.create_task(dispatcher_module.run_dispatcher_loop(factory, stop))
    try:
        await asyncio.wait_for(blocked.started.wait(), 5)
        await asyncio.sleep(0.2)
        # Polling waits 60 s; the lease still renewed every 0.02 s mid-send.
        assert len(renewals) >= 4
    finally:
        stop.set()
        blocked.release.set()
        await asyncio.wait_for(loop, 5)
        registry.reset_for_tests(None)


@pytest.mark.asyncio
async def test_a_preset_crash_is_recorded_by_type_only(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    def build(config: dict[str, Any]) -> dict[str, Any]:
        raise KeyError(f"token {config['token']}")

    registry.AuditSinkRegistry().register_preset(
        sink_type="vendor",
        display_name="Vendor",
        description="Vendor preset",
        base_sink_type="fake",
        build_config=build,
    )
    db_session.add(_entry(0))
    await db_session.commit()
    sink = await _add_sink(db_session, sink_type="vendor", config={"token": "hunter2"})

    await _pass(_dispatcher(factory))

    failed = await _sink(db_session, sink.id)
    assert failed.status == AuditSinkStatus.FAILING.value
    assert failed.last_error == "Unexpected KeyError from the sink type"


@pytest.mark.asyncio
async def test_no_send_starts_when_the_lease_was_lost_while_numbering(
    fake: FakeSink, factory, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_session.add(_entry(0))
    await db_session.commit()
    await _add_sink(db_session)
    answers = iter([True, False])  # held at the start of the pass, gone after numbering

    async def lease(db, holder, **kwargs):
        return next(answers)

    monkeypatch.setattr(dispatcher_module, "acquire_lease", lease)

    assert await _pass(_dispatcher(factory)) is False
    assert fake.batches == []


@pytest.mark.asyncio
async def test_a_send_started_before_an_admin_change_cannot_undo_it(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    db_session.add(_entry(0))
    await db_session.commit()
    sink = await _add_sink(db_session)
    await sequence_audit_entries(db_session)
    await db_session.commit()
    snapshot = _SinkSnapshot.of(await _sink(db_session, sink.id))
    # The admin fixes the sink while the old configuration's send is in flight.
    await db_session.execute(
        update(AuditSink).where(AuditSink.id == sink.id).values(revision=AuditSink.revision + 1)
    )
    await db_session.commit()
    fake.answer = lambda batch: PermanentDeliveryError("401 with the old token")

    await _dispatcher(factory).deliver(snapshot)

    fixed = await _sink(db_session, sink.id)
    assert fixed.status == AuditSinkStatus.HEALTHY.value
    assert fixed.last_error is None
    assert await _entries(db_session, "audit_stream.sink_failing") == []


@pytest.mark.asyncio
async def test_a_partial_ack_moves_the_checkpoint_by_what_was_accepted(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    db_session.add_all([_entry(0), _entry(1), _entry(2)])
    await db_session.commit()
    sink = await _add_sink(db_session)
    fake.answer = lambda batch: BatchAck(2)

    more = await _pass(_dispatcher(factory))

    assert more is True
    assert (await _sink(db_session, sink.id)).delivered_seq == 2
    await _pass(_dispatcher(factory))
    assert [event.seq for event in fake.batches[1].events] == [3]


@pytest.mark.asyncio
async def test_retrying_keeps_what_was_accepted_and_waits(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    db_session.add_all([_entry(0), _entry(1)])
    await db_session.commit()
    sink = await _add_sink(db_session)
    fake.answer = lambda batch: RetryableDeliveryError("503 busy", accepted=1, retry_after=120)

    before = datetime.now(UTC)
    await _pass(_dispatcher(factory))

    saved = await _sink(db_session, sink.id)
    assert saved.status == AuditSinkStatus.RETRYING.value
    assert saved.consecutive_failures == 1
    assert saved.last_error == "503 busy"
    assert saved.delivered_seq == 1
    assert saved.next_attempt_at is not None
    next_attempt = saved.next_attempt_at.replace(tzinfo=UTC)
    assert next_attempt >= before + timedelta(seconds=119)

    fake.answer = lambda batch: BatchAck(len(batch.events))
    await _pass(_dispatcher(factory))
    assert len(fake.batches) == 1, "a waiting sink is not sent to before its time"


@pytest.mark.asyncio
async def test_an_unexpected_exception_keeps_only_its_type(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    db_session.add(_entry(0))
    await db_session.commit()
    sink = await _add_sink(db_session)
    fake.answer = lambda batch: KeyError("Authorization: Bearer leaked")

    await _pass(_dispatcher(factory))

    saved = await _sink(db_session, sink.id)
    assert saved.status == AuditSinkStatus.RETRYING.value
    assert saved.last_error == "Unexpected KeyError from the sink"


@pytest.mark.asyncio
async def test_a_permanent_failure_stops_the_sink_and_is_audited_once(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    db_session.add(_entry(0))
    await db_session.commit()
    sink = await _add_sink(db_session)
    fake.answer = lambda batch: PermanentDeliveryError("401 token refused")

    await _pass(_dispatcher(factory))

    saved = await _sink(db_session, sink.id)
    assert saved.status == AuditSinkStatus.FAILING.value
    assert saved.next_attempt_at is None
    assert saved.delivered_seq == 0
    [failing] = await _entries(db_session, "audit_stream.sink_failing")
    assert failing.resource_type == "audit_sink"
    assert failing.resource_id == str(sink.id)
    assert failing.outcome == "failure"
    assert failing.actor_sub == "system:audit_stream"
    assert failing.details_json["error"] == "401 token refused"

    await _pass(_dispatcher(factory))
    assert len(fake.batches) == 1


@pytest.mark.asyncio
async def test_a_sink_whose_plugin_is_gone_fails_permanently(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    db_session.add(_entry(0))
    await db_session.commit()
    sink = await _add_sink(db_session, sink_type="uninstalled")

    await _pass(_dispatcher(factory))

    saved = await _sink(db_session, sink.id)
    assert saved.status == AuditSinkStatus.FAILING.value
    assert "not installed" in (saved.last_error or "")


@pytest.mark.asyncio
async def test_entries_retention_deleted_become_one_gap_entry(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    db_session.add_all([_entry(minute) for minute in range(5)])
    await db_session.commit()
    sink = await _add_sink(db_session)
    dispatcher = _dispatcher(factory)
    await sequence_audit_entries(db_session)
    await db_session.commit()
    # Retention deletes in bulk, as cleanup_old_audit_logs does.
    await db_session.execute(delete(AuditLog).where(AuditLog.seq <= 3))
    await db_session.commit()

    result = await dispatcher.deliver(_SinkSnapshot.of(await _sink(db_session, sink.id)))

    assert result.gap == (1, 3)
    assert [event.seq for event in fake.batches[0].events] == [4, 5]
    assert (await _sink(db_session, sink.id)).delivered_seq == 5
    [gap] = await _entries(db_session, "audit_stream.gap")
    assert gap.action == "prune"
    assert gap.details_json["first_missing_seq"] == 1
    assert gap.details_json["last_missing_seq"] == 3
    assert gap.details_json["missing_count"] == 3


@pytest.mark.asyncio
async def test_a_batch_stops_at_the_byte_limit(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    registry.reset_for_tests({"fake": _info(fake, max_batch_bytes=1)})
    db_session.add_all([_entry(0), _entry(1)])
    await db_session.commit()
    await _add_sink(db_session)

    more = await _pass(_dispatcher(factory))

    assert [event.seq for event in fake.batches[0].events] == [1]
    assert more is True


@pytest.mark.asyncio
async def test_a_checkpoint_moved_during_a_send_is_not_overwritten(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    db_session.add_all([_entry(0), _entry(1)])
    await db_session.commit()
    sink = await _add_sink(db_session)

    async def send_while_another_instance_delivers(context, batch):
        async with factory() as db:
            await db.execute(update(AuditSink).values(delivered_seq=2))
            await db.commit()
        raise PermanentDeliveryError("401 token refused")

    registry.reset_for_tests({"fake": _info(fake, send_batch=send_while_another_instance_delivers)})

    await _pass(_dispatcher(factory))

    saved = await _sink(db_session, sink.id)
    assert saved.delivered_seq == 2
    assert saved.status == AuditSinkStatus.HEALTHY.value
    assert await _entries(db_session, "audit_stream.sink_failing") == []


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


@pytest.fixture
def no_metrics() -> Any:
    metrics_module.publish(leader=False)
    yield metrics_module
    metrics_module.publish(leader=False)


def _observed(callback) -> dict[tuple[tuple[str, Any], ...], int | float]:
    return {
        tuple(sorted((observation.attributes or {}).items())): observation.value
        for observation in callback(None)
    }


@pytest.mark.usefixtures("no_metrics")
def test_the_gauges_report_only_the_lease_holders_view() -> None:
    sinks = [
        metrics_module.SinkStatus("siem", "fake", True, AuditSinkStatus.RETRYING.value, 7),
        metrics_module.SinkStatus("old", "fake", False, AuditSinkStatus.HEALTHY.value, 40),
    ]
    metrics_module.confirm_leader(60)
    metrics_module.publish(leader=True, sinks=sinks, valid_for=60)

    assert _observed(metrics_module._observe_lag) == {
        (("sink.name", "siem"), ("sink.type", "fake")): 7
    }
    states = _observed(metrics_module._observe_sinks)
    assert states[(("sink.state", "retrying"),)] == 1
    assert states[(("sink.state", "disabled"),)] == 1
    assert states[(("sink.state", "failing"),)] == 0
    assert _observed(metrics_module._observe_leader) == {(): 1}

    metrics_module.publish(leader=False, sinks=sinks)

    assert _observed(metrics_module._observe_lag) == {}
    assert _observed(metrics_module._observe_sinks) == {}
    assert _observed(metrics_module._observe_leader) == {(): 0}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_metrics")
async def test_a_pass_publishes_each_sinks_lag_and_state(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    db_session.add_all([_entry(0), _entry(1), _entry(2)])
    await db_session.commit()
    await _add_sink(db_session, name="siem")
    await _add_sink(db_session, name="broken", status=AuditSinkStatus.FAILING.value)
    await _add_sink(db_session, name="off", enabled=False)

    await _pass(_dispatcher(factory))

    # Read once the entries are numbered and before the sends: 3 waiting each.
    assert _observed(metrics_module._observe_lag) == {
        (("sink.name", "broken"), ("sink.type", "fake")): 3,
        (("sink.name", "siem"), ("sink.type", "fake")): 3,
    }
    states = _observed(metrics_module._observe_sinks)
    assert states[(("sink.state", "healthy"),)] == 1
    assert states[(("sink.state", "failing"),)] == 1
    assert states[(("sink.state", "disabled"),)] == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_metrics")
async def test_an_instance_without_the_lease_reports_no_sinks(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    await _add_sink(db_session)
    metrics_module.confirm_leader(60)
    metrics_module.publish(
        leader=True,
        valid_for=60,
        sinks=[metrics_module.SinkStatus("siem", "fake", True, "healthy", 5)],
    )
    assert await acquire_lease(db_session, "other")
    await db_session.commit()

    await _dispatcher(factory, holder="me").run_once()

    assert _observed(metrics_module._observe_lag) == {}
    assert _observed(metrics_module._observe_leader) == {(): 0}


@pytest.mark.asyncio
async def test_delivery_outcomes_move_the_counters(
    fake: FakeSink, factory, db_session: AsyncSession, monkeypatch
) -> None:
    counted: list[tuple[str, str, Any]] = []
    monkeypatch.setattr(
        metrics_module, "record_delivered", lambda name, _type, n: counted.append(("ok", name, n))
    )
    monkeypatch.setattr(
        metrics_module,
        "record_failure",
        lambda name, _type, *, permanent: counted.append(("fail", name, permanent)),
    )
    monkeypatch.setattr(
        metrics_module, "record_missed", lambda name, _type, n: counted.append(("missed", name, n))
    )
    db_session.add_all([_entry(minute) for minute in range(5)])
    await db_session.commit()
    sink = await _add_sink(db_session)
    await sequence_audit_entries(db_session)
    await db_session.commit()
    await db_session.execute(delete(AuditLog).where(AuditLog.seq <= 2))
    await db_session.commit()
    fake.answer = lambda batch: RetryableDeliveryError("503 busy", accepted=1)
    dispatcher = _dispatcher(factory)

    await dispatcher.deliver(_SinkSnapshot.of(await _sink(db_session, sink.id)))
    fake.answer = lambda batch: PermanentDeliveryError("401 token refused")
    await dispatcher.deliver(_SinkSnapshot.of(await _sink(db_session, sink.id)))

    assert counted == [
        ("missed", "siem", 2),
        ("fail", "siem", False),
        ("ok", "siem", 1),
        ("fail", "siem", True),
    ]


@pytest.mark.usefixtures("no_metrics")
def test_the_leader_claim_and_figures_expire(monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(metrics_module.time, "monotonic", lambda: clock[0])
    metrics_module.confirm_leader(60)
    metrics_module.publish(
        leader=True,
        sinks=[metrics_module.SinkStatus("siem", "fake", True, "healthy", 5)],
        valid_for=30,
    )

    clock[0] += 31  # the figures are too old; the lease still holds
    assert _observed(metrics_module._observe_leader) == {(): 1}
    assert _observed(metrics_module._observe_lag) == {}
    assert _observed(metrics_module._observe_sinks) == {}

    clock[0] += 30  # the lease this instance last confirmed has run out
    assert _observed(metrics_module._observe_leader) == {(): 0}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_metrics")
async def test_a_failed_pass_stops_the_leader_claim(factory, monkeypatch) -> None:
    metrics_module.confirm_leader(60)
    metrics_module.publish(
        leader=True,
        sinks=[metrics_module.SinkStatus("siem", "fake", True, "healthy", 5)],
        valid_for=60,
    )
    stop = asyncio.Event()

    async def unreachable(self) -> bool:
        stop.set()
        raise OSError("database unreachable")

    monkeypatch.setattr(dispatcher_module.AuditStreamDispatcher, "run_once", unreachable)
    seen: list[dict] = []
    publish = metrics_module.publish

    def spy(**kwargs) -> None:
        seen.append(_observed(metrics_module._observe_leader))
        publish(**kwargs)

    monkeypatch.setattr(metrics_module, "publish", spy)

    await dispatcher_module.run_dispatcher_loop(factory, stop)

    assert _observed(metrics_module._observe_leader) == {(): 0}
    # Cleared by the failed pass itself, before the loop's shutdown clears it.
    assert seen[0] == {(): 1} and len(seen) >= 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_metrics")
async def test_a_hanging_metrics_read_neither_delays_nor_holds_up_the_sends(
    fake: FakeSink, factory, db_session: AsyncSession, monkeypatch
) -> None:
    db_session.add_all([_entry(0), _entry(1), _entry(2)])
    await db_session.commit()
    await _add_sink(db_session)
    started: list[int] = []

    async def hang(_db) -> int:
        # The sends were already started when the metrics read begins.
        started.append(len(dispatcher._in_flight))
        await asyncio.sleep(30)
        return 0

    monkeypatch.setattr(dispatcher_module, "highest_audit_seq", hang)
    monkeypatch.setattr(dispatcher_module, "METRICS_READ_TIMEOUT_SECONDS", 0.05)
    dispatcher = _dispatcher(factory)

    async with asyncio.timeout(5):
        await _pass(dispatcher)

    assert started == [1]
    assert [event.seq for event in fake.batches[0].events] == [1, 2, 3]
    assert _observed(metrics_module._observe_leader) == {(): 1}


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_metrics")
async def test_lag_counts_entries_not_numbered_yet(
    fake: FakeSink, factory, db_session: AsyncSession
) -> None:
    # A failing sink is never due, so nothing numbers the new entries.
    await _add_sink(db_session, status=AuditSinkStatus.FAILING.value)
    db_session.add_all([_entry(0), _entry(1)])
    await db_session.commit()
    await sequence_audit_entries(db_session)
    await db_session.commit()
    db_session.add_all([_entry(2), _entry(3), _entry(4)])
    await db_session.commit()
    dispatcher = _dispatcher(factory)
    metrics_module.confirm_leader(60)

    await dispatcher._refresh_metrics(force=True)

    assert _observed(metrics_module._observe_lag) == {
        (("sink.name", "siem"), ("sink.type", "fake")): 5
    }


@pytest.mark.asyncio
async def test_a_permanent_error_on_a_sink_saved_meanwhile_does_not_count_as_stopping_it(
    fake: FakeSink, factory, db_session: AsyncSession, monkeypatch
) -> None:
    counted: list[bool] = []
    monkeypatch.setattr(
        metrics_module,
        "record_failure",
        lambda _name, _type, *, permanent: counted.append(permanent),
    )
    db_session.add(_entry(0))
    await db_session.commit()
    await sequence_audit_entries(db_session)
    await db_session.commit()
    sink = await _add_sink(db_session)
    snapshot = _SinkSnapshot.of(await _sink(db_session, sink.id))
    saved = await _sink(db_session, sink.id)
    saved.revision += 1  # an admin saved the sink while the send was out
    await db_session.commit()
    fake.answer = lambda batch: PermanentDeliveryError("401 token refused")

    await _dispatcher(factory).deliver(snapshot)

    assert counted == [False]
    assert (await _sink(db_session, sink.id)).status == AuditSinkStatus.HEALTHY.value


@pytest.mark.asyncio
async def test_a_gap_that_rolls_back_is_not_counted(
    fake: FakeSink, factory, db_session: AsyncSession, monkeypatch
) -> None:
    missed: list[int] = []
    monkeypatch.setattr(metrics_module, "record_missed", lambda _n, _t, count: missed.append(count))

    async def broken_audit(*_args, **_kwargs) -> None:
        raise RuntimeError("audit write failed")

    monkeypatch.setattr(dispatcher_module, "emit_audit_log", broken_audit)
    db_session.add_all([_entry(minute) for minute in range(5)])
    await db_session.commit()
    sink = await _add_sink(db_session)
    await sequence_audit_entries(db_session)
    await db_session.commit()
    await db_session.execute(delete(AuditLog).where(AuditLog.seq <= 2))
    await db_session.commit()

    with pytest.raises(RuntimeError):
        await _dispatcher(factory).deliver(_SinkSnapshot.of(await _sink(db_session, sink.id)))

    assert missed == []
    assert (await _sink(db_session, sink.id)).delivered_seq == 0


def test_metrics_are_exported_only_with_an_endpoint(monkeypatch) -> None:
    from types import SimpleNamespace

    from packages.core import otel

    installed: list[Any] = []
    monkeypatch.setattr(otel.metrics, "set_meter_provider", installed.append)
    settings = SimpleNamespace(otel_exporter_otlp_metrics_endpoint=None, environment="test")
    monkeypatch.setattr(otel, "get_settings", lambda: settings)

    assert otel.setup_metrics("hegemony-api") is False
    assert installed == []

    settings.otel_exporter_otlp_metrics_endpoint = "http://otel-collector:4318/v1/metrics"
    assert otel.setup_metrics("hegemony-api") is True
    [provider] = installed
    assert provider.__class__.__name__ == "MeterProvider"
    provider.shutdown(timeout_millis=100)


def test_the_alert_rules_use_only_exported_metrics() -> None:
    """The shipped Prometheus rules must name metrics the module documents."""
    import re
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[2]
    rules = yaml.safe_load((root / "deploy/prometheus/audit-stream.rules.yml").read_text())
    documented = set(re.findall(r"``(hegemony_audit_stream_\w+)``", metrics_module.__doc__ or ""))
    used = {
        name
        for rule in rules["groups"][0]["rules"]
        for name in re.findall(r"hegemony_audit_stream_\w+", rule["expr"])
    }
    states = {
        state
        for rule in rules["groups"][0]["rules"]
        for state in re.findall(r'sink_state="(\w+)"', rule["expr"])
    }

    assert used and used <= documented
    assert states <= set(metrics_module.STATES)
