# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Test notifications carry the destination's org to the worker.

The worker resolves ``vars`` and ``secret()`` only inside the org the
dispatch names; without one it fails closed. The Test buttons must name it,
as a real run notification does.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.api.models import NotificationDestination, Organization
from apps.api.services.notifications import notification_org_scope


@pytest.fixture
def executed(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    class _FakeClient:
        async def execute_workflow(self, name, payload, **kwargs):
            calls.append({"name": name, "payload": payload})
            return {"sent": 1, "failed": 0, "failures": []}

    async def _fake_client():
        return _FakeClient()

    monkeypatch.setattr("apps.api.services.notifications.get_temporal_client", _fake_client)
    return calls


def _email_config() -> dict:
    return {"to": ["noc@example.com"], "smtp_host_ref": "{{ vars['SMTP_HOST'] }}"}


class TestTestButtonsNameTheOrg:
    @pytest.mark.asyncio
    async def test_saved_destination_test_sends_its_org(
        self, api_client, db_session, default_org, executed
    ):
        destination = NotificationDestination(
            id=uuid4(),
            org_id=default_org.id,
            name="mail",
            type="email",
            enabled=True,
            config_json=_email_config(),
        )
        db_session.add(destination)
        await db_session.commit()

        response = await api_client.post(f"/notifications/destinations/{destination.id}/test")

        assert response.status_code == 200, response.text
        assert response.json()["ok"] is True
        payload = executed[-1]["payload"]
        assert payload["org_id"] == str(default_org.id)
        assert payload["org_slug"] == default_org.slug
        assert payload["shared_org_slug"] == ""

    @pytest.mark.asyncio
    async def test_unsaved_config_test_sends_the_current_org(
        self, api_client, default_org, executed
    ):
        response = await api_client.post(
            "/notifications/destinations/test-config",
            json={"name": "draft", "type": "email", "config_json": _email_config()},
        )

        assert response.status_code == 200, response.text
        payload = executed[-1]["payload"]
        assert payload["org_id"] == str(default_org.id)
        assert payload["org_slug"] == default_org.slug


class TestNotificationOrgScope:
    @pytest.mark.asyncio
    async def test_no_org_stays_empty(self, db_session):
        assert await notification_org_scope(db_session, None) == ("", "")

    @pytest.mark.asyncio
    async def test_shared_destination_admits_shared_namespace(
        self, db_session, default_org, monkeypatch
    ):
        monkeypatch.setattr(
            "apps.api.services.notifications.get_settings",
            lambda: SimpleNamespace(shared_org_secret_scope="shared_resources"),
        )
        shared = Organization(
            id=uuid4(), slug="shared", name="Shared Organization", is_active=True, is_shared=True
        )
        db_session.add(shared)
        await db_session.flush()
        own = NotificationDestination(
            id=uuid4(), org_id=default_org.id, name="own", type="email", config_json={}
        )
        theirs = NotificationDestination(
            id=uuid4(), org_id=shared.id, name="theirs", type="email", config_json={}
        )
        db_session.add_all([own, theirs])
        await db_session.commit()

        assert await notification_org_scope(
            db_session, default_org.id, destination_ids=[own.id]
        ) == (default_org.slug, "")
        assert await notification_org_scope(
            db_session, default_org.id, destination_ids=[theirs.id]
        ) == (default_org.slug, "shared")
