# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The audit sink settings API: platform admins add, change, test and remove sinks."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from hegemony_audit_sink_sdk import BatchAck, EventFormat, PermanentDeliveryError
from sqlalchemy import select, update

from apps.api.auth.org_scope import classify_route
from apps.api.models import AuditLog, AuditSink, PersonalAccessToken
from apps.api.routers import audit_sinks as audit_sinks_router
from apps.api.services import api_tokens as pat_svc
from apps.api.services.audit_sequence import sequence_audit_entries
from apps.api.services.audit_stream import registry
from packages.core.enums import AuditSinkStatus
from packages.core.settings import get_settings

URL = "/settings/audit-sinks"
REF = "{{ env('SIEM_TOKEN') }}"


class _Transport:
    def __init__(self) -> None:
        self.check_error: BaseException | None = None

    async def send_batch(self, context, batch) -> BatchAck:
        return BatchAck(len(batch.events))

    async def check(self, context) -> None:
        if self.check_error is not None:
            raise self.check_error


@pytest.fixture
def transport() -> Any:
    fake = _Transport()
    registry.reset_for_tests(
        {
            "fake": registry.SinkTypeInfo(
                sink_type="fake",
                display_name="Fake",
                description="Test transport",
                config_schema={
                    "type": "object",
                    "properties": {
                        "url": {"type": "string"},
                        "token": {"type": "string", "x_secret_ref": True},
                    },
                    "required": ["url"],
                },
                formats=(EventFormat.HEGEMONY_JSON, EventFormat.CEF, EventFormat.OCSF_JSON),
                send_batch=fake.send_batch,
                check=fake.check,
            ),
            "vendor": registry.SinkTypeInfo(
                sink_type="vendor",
                display_name="Vendor",
                description="Preset over fake",
                base_sink_type="fake",
                build_config=lambda config: {"url": f"https://{config['host']}"},
            ),
        }
    )
    yield fake
    registry.reset_for_tests(None)


def _body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "siem",
        "sink_type": "fake",
        "config": {"url": "https://siem.example", "token": REF},
    }
    body.update(overrides)
    return body


async def _audit(db_session, event_type: str) -> list[AuditLog]:
    rows = await db_session.execute(
        select(AuditLog)
        .where(AuditLog.event_type == event_type, AuditLog.resource_type == "audit_sink")
        .order_by(AuditLog.ts)
    )
    return list(rows.scalars().all())


def test_the_routes_are_platform_scoped() -> None:
    assert classify_route(URL) == "platform"
    assert classify_route(f"{URL}/{uuid4()}/test") == "platform"


@pytest.mark.asyncio
async def test_types_list_installed_transports_and_presets_with_writable_formats(
    transport, api_client
) -> None:
    response = await api_client.get(f"{URL}/types")

    assert response.status_code == 200
    by_type = {item["sink_type"]: item for item in response.json()}
    assert by_type["fake"]["formats"] == ["hegemony.v1", "cef"]
    assert by_type["fake"]["can_check"] is True
    assert by_type["vendor"]["base_sink_type"] == "fake"
    assert by_type["vendor"]["formats"] == ["hegemony.v1", "cef"]


@pytest.mark.asyncio
async def test_a_new_sink_starts_now_or_from_the_beginning(
    transport, api_client, db_session
) -> None:
    db_session.add_all(
        [
            AuditLog(
                id=uuid4(),
                event_type="entity.created",
                actor_sub="sub-1",
                resource_type="device",
                action="create",
                outcome="success",
                details_json={},
            )
            for _ in range(3)
        ]
    )
    await db_session.commit()
    await sequence_audit_entries(db_session)
    await db_session.commit()

    now = await api_client.post(URL, json=_body(name="from-now"))
    everything = await api_client.post(URL, json=_body(name="all", start_from="beginning"))

    assert now.status_code == 201, now.text
    assert now.json()["delivered_seq"] == 3
    assert now.json()["pending"] == 0
    assert everything.json()["delivered_seq"] == 0
    assert everything.json()["pending"] == 3
    [created, _] = await _audit(db_session, "entity.created")
    assert created.org_id is None
    assert created.details_json["after"]["config"]["token"] == "***REDACTED***"
    assert created.details_json["after"]["config"]["url"] == "https://siem.example"
    assert created.details_json["start_from"] == "now"


@pytest.mark.asyncio
async def test_starting_now_skips_entries_not_numbered_yet(
    transport, api_client, db_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no sink yet nothing numbers new entries; "now" must still start after them."""
    db_session.add_all(
        [
            AuditLog(
                id=uuid4(),
                event_type="entity.created",
                actor_sub="sub-1",
                resource_type="device",
                action="create",
                outcome="success",
                details_json={},
            )
            for _ in range(5)
        ]
    )
    await db_session.commit()
    # A backlog bigger than one numbering batch.
    monkeypatch.setattr(audit_sinks_router, "SEQUENCE_BATCH_SIZE", 2)

    response = await api_client.post(URL, json=_body(name="from-now"))

    assert response.status_code == 201, response.text
    assert response.json()["delivered_seq"] == 5
    assert response.json()["pending"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        (_body(config={"url": "https://x", "token": "hunter2"}), "must be secret references"),
        (_body(config={}), "Missing required config fields: url"),
        (_body(event_format="ocsf"), "Format 'ocsf' is not available"),
        (_body(sink_type="nope"), "Unknown audit sink type"),
    ],
)
async def test_a_config_the_type_cannot_take_is_refused(
    transport, api_client, body, fragment
) -> None:
    response = await api_client.post(URL, json=body)

    assert response.status_code == 400
    assert fragment in response.json()["detail"]


@pytest.mark.asyncio
async def test_names_are_unique(transport, api_client) -> None:
    assert (await api_client.post(URL, json=_body())).status_code == 201
    duplicate = await api_client.post(URL, json=_body())

    assert duplicate.status_code == 409


@pytest.mark.asyncio
async def test_a_change_makes_a_failing_sink_due_again_and_is_audited(
    transport, api_client, db_session
) -> None:
    created = (await api_client.post(URL, json=_body())).json()
    sink = (
        await db_session.execute(select(AuditSink).where(AuditSink.name == "siem"))
    ).scalar_one()
    sink.status = AuditSinkStatus.FAILING.value
    sink.consecutive_failures = 4
    sink.last_error = "401 token refused"
    await db_session.commit()

    response = await api_client.patch(
        f"{URL}/{created['id']}", json={"config": {"url": "https://new.example", "token": REF}}
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "healthy"
    assert response.json()["consecutive_failures"] == 0
    db_session.expire_all()
    revision = await db_session.scalar(select(AuditSink.revision).where(AuditSink.name == "siem"))
    assert revision == 1  # fences the outcome of a send started before the change
    [updated] = await _audit(db_session, "entity.updated")
    assert updated.details_json["before"]["config"]["url"] == "https://siem.example"
    assert updated.details_json["after"]["config"]["url"] == "https://new.example"


@pytest.mark.asyncio
async def test_a_change_is_checked_like_a_new_sink(transport, api_client) -> None:
    created = (await api_client.post(URL, json=_body())).json()

    response = await api_client.patch(
        f"{URL}/{created['id']}", json={"config": {"url": "https://x", "token": "hunter2"}}
    )

    assert response.status_code == 400


@pytest.mark.asyncio
async def test_an_empty_format_is_refused_not_ignored(transport, api_client) -> None:
    created = (await api_client.post(URL, json=_body())).json()

    response = await api_client.patch(f"{URL}/{created['id']}", json={"event_format": ""})

    assert response.status_code == 400
    assert "Format '' is not available" in response.json()["detail"]


@pytest.mark.asyncio
async def test_a_sink_whose_plugin_is_gone_can_still_be_turned_off(
    transport, api_client, db_session
) -> None:
    created = (await api_client.post(URL, json=_body())).json()
    await db_session.execute(
        update(AuditSink).where(AuditSink.name == "siem").values(sink_type="uninstalled")
    )
    await db_session.commit()

    off = await api_client.patch(f"{URL}/{created['id']}", json={"enabled": False})
    renamed = await api_client.patch(f"{URL}/{created['id']}", json={"name": "other"})

    assert off.status_code == 200, off.text
    assert off.json()["enabled"] is False
    assert renamed.status_code == 400  # anything else still needs the plugin


@pytest.mark.asyncio
async def test_adding_or_enabling_a_sink_waits_for_retention(
    transport, api_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real = audit_sinks_router.lock_audit_sequence

    async def spy(db):
        calls.append("lock")
        await real(db)

    monkeypatch.setattr(audit_sinks_router, "lock_audit_sequence", spy)
    created = (await api_client.post(URL, json=_body(enabled=False))).json()
    await api_client.patch(f"{URL}/{created['id']}", json={"name": "renamed"})
    await api_client.patch(f"{URL}/{created['id']}", json={"enabled": True})

    assert calls == ["lock", "lock"]  # adding and enabling; a rename does not


@pytest.mark.asyncio
async def test_delete_removes_the_sink_and_is_audited(transport, api_client, db_session) -> None:
    created = (await api_client.post(URL, json=_body())).json()

    response = await api_client.delete(f"{URL}/{created['id']}")

    assert response.status_code == 204
    assert (await api_client.get(f"{URL}/{created['id']}")).status_code == 404
    [deleted] = await _audit(db_session, "entity.deleted")
    assert deleted.details_json["before"]["name"] == "siem"


@pytest.mark.asyncio
async def test_the_connection_test_reports_the_outcome_without_echoing_secrets(
    transport, api_client
) -> None:
    created = (await api_client.post(URL, json=_body())).json()
    test_url = f"{URL}/{created['id']}/test"

    assert (await api_client.post(test_url)).json() == {"success": True, "message": None}

    transport.check_error = PermanentDeliveryError("401 from https://siem.example")
    failed = (await api_client.post(test_url)).json()
    assert failed == {
        "success": False,
        "message": "PermanentDeliveryError: 401 from https://siem.example",
    }

    transport.check_error = KeyError("Bearer hunter2")
    opaque = (await api_client.post(test_url)).json()
    assert opaque == {"success": False, "message": "Unexpected KeyError from the sink"}


async def _pat(db_session, *, scopes: list[str], org_id) -> str:
    plaintext, token_hash, display = pat_svc.generate_token()
    db_session.add(
        PersonalAccessToken(
            id=uuid4(),
            org_id=org_id,
            user_username="bot",
            name="test",
            token_hash=token_hash,
            display_prefix=display,
            scopes=scopes,
            issued_by_username="admin",
        )
    )
    await db_session.commit()
    return plaintext


@pytest.mark.asyncio
async def test_only_a_platform_admin_sees_or_changes_sinks(
    transport, api_client, db_session, default_org, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "auth_disabled", False)
    org_admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    headers = {"Authorization": f"Bearer {org_admin}", "X-Org-Id": "default"}

    assert (await api_client.get(URL, headers=headers)).status_code == 403
    assert (await api_client.post(URL, json=_body(), headers=headers)).status_code == 403
