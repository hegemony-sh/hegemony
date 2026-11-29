# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Access denials are recorded: 403s and identity-bearing 401s in the table, the rest log-only.

Driven through the real ASGI app with personal access tokens, which exercise
every refusal path in ``RBACMiddleware`` (org role, platform role, target-org
membership, revoked and expired credentials) without minting JWTs.
"""

import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.auth import access_audit, permissions as permissions_module
from apps.api.auth.permissions import PermissionOverridesSnapshot
from apps.api.models import AuditLog, PersonalAccessToken
from apps.api.services import api_tokens as pat_svc
from apps.api.services.api_tokens import TOKEN_PREFIX
from packages.core import get_settings
from tests.service_tokens import use_service_tokens


async def _mint_pat(
    db_session, *, scopes, org_id=None, revoked=False, expired=False
) -> tuple[str, PersonalAccessToken]:
    plaintext, token_hash, display = pat_svc.generate_token()
    row = PersonalAccessToken(
        id=uuid4(),
        org_id=org_id,
        user_username="bot",
        name="test",
        token_hash=token_hash,
        display_prefix=display,
        scopes=scopes,
        issued_by_username="admin",
        revoked_at=datetime.now(UTC) if revoked else None,
        expires_at=datetime.now(UTC) - timedelta(days=1) if expired else None,
    )
    db_session.add(row)
    await db_session.commit()
    return plaintext, row


def _auth(token: str, org_ref: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}", "User-Agent": "denial-test/1.0"}
    if org_ref:
        headers["X-Org-Id"] = org_ref
    return headers


async def _route_rows(db_session) -> list[AuditLog]:
    result = await db_session.execute(
        select(AuditLog).where(AuditLog.resource_type == "api_route").order_by(AuditLog.ts)
    )
    return list(result.scalars().all())


def _disable(monkeypatch, method: str, path_pattern: str) -> None:
    """Switch one route off, the way a stored permission override does.

    The middleware reads the in-process overrides snapshot, so writing the
    snapshot directly is the same input a refreshed cache would produce;
    monkeypatch puts the previous one back afterwards.
    """
    monkeypatch.setattr(
        permissions_module,
        "_overrides_snapshot",
        PermissionOverridesSnapshot(
            loaded_at_monotonic=0.0,
            expires_at_monotonic=1e12,
            overrides={(method, path_pattern): "disabled"},
            orphaned_count=0,
            action_overrides={},
            orphaned_action_count=0,
        ),
    )


@pytest.fixture(autouse=True)
def _real_auth(monkeypatch):
    monkeypatch.setattr(get_settings(), "auth_disabled", False)
    access_audit.reset_denial_windows_for_tests()
    yield
    access_audit.reset_denial_windows_for_tests()


class TestAuthorizationDenials:
    @pytest.mark.asyncio
    async def test_org_role_denial_answers_who_what_and_why(
        self, api_client, db_session, default_org
    ):
        token, pat = await _mint_pat(db_session, scopes=["viewer"], org_id=default_org.id)

        response = await api_client.post(
            "/variables", json={"name": "X", "value": "v"}, headers=_auth(token)
        )
        assert response.status_code == 403, response.text

        rows = await _route_rows(db_session)
        assert len(rows) == 1
        row = rows[0]
        assert row.event_type == "authz.denied"
        assert row.action == "access"
        assert row.outcome == "denied"
        assert row.resource_type == "api_route"
        assert row.resource_id == "POST /variables"
        assert row.actor_sub == f"pat:{pat.id}"
        assert row.actor_username == "bot"
        assert row.actor_auth_method == "pat"
        assert row.org_id == default_org.id
        assert row.client_ip is not None
        assert row.user_agent == "denial-test/1.0"
        details = row.details_json
        assert details["reason"] == "org_role"
        assert details["status_code"] == 403
        assert details["policy"] == "roles"
        assert "admin" in details["required_roles"]
        assert "viewer" in details["effective_roles"]
        assert details["request"] == {"method": "POST", "path": "/variables"}
        assert "suppressed_count" not in details

    @pytest.mark.asyncio
    async def test_platform_role_denial_is_platform_level(self, api_client, db_session):
        token, pat = await _mint_pat(db_session, scopes=["viewer"], org_id=None)

        response = await api_client.post("/orgs", json={}, headers=_auth(token))
        assert response.status_code == 403, response.text

        rows = await _route_rows(db_session)
        assert len(rows) == 1
        assert rows[0].resource_id == "POST /orgs"
        assert rows[0].org_id is None
        assert rows[0].actor_sub == f"pat:{pat.id}"
        assert rows[0].details_json["reason"] == "platform_role"
        assert "admin" in rows[0].details_json["required_roles"]

    @pytest.mark.asyncio
    async def test_target_org_denial_names_the_target_org(
        self, api_client, db_session, default_org, second_org
    ):
        token, _pat = await _mint_pat(db_session, scopes=["viewer"], org_id=default_org.id)

        response = await api_client.post(
            f"/orgs/{second_org.slug}/members",
            json={"user_id": str(uuid4()), "role": "viewer"},
            headers=_auth(token),
        )
        assert response.status_code == 403, response.text

        rows = await _route_rows(db_session)
        assert len(rows) == 1
        assert rows[0].resource_id == "POST /orgs/{org_ref}/members"
        assert rows[0].org_id == second_org.id
        assert rows[0].details_json["reason"] == "not_a_member"
        assert rows[0].details_json["policy"] == "target_org_roles"


class TestDisabledRoute:
    """A route an administrator switched off is refused, and the refusal is kept."""

    @pytest.mark.asyncio
    async def test_a_kill_switch_denial_is_recorded_without_a_principal(
        self, api_client, db_session, default_org, monkeypatch
    ):
        _disable(monkeypatch, "POST", "/variables")
        # An admin token: the kill switch refuses the caller who would
        # otherwise pass, which is the point of switching a route off.
        token, _pat = await _mint_pat(db_session, scopes=["admin"], org_id=default_org.id)

        response = await api_client.post(
            "/variables", json={"name": "X", "value": "v"}, headers=_auth(token)
        )
        assert response.status_code == 403, response.text

        rows = await _route_rows(db_session)
        assert len(rows) == 1
        row = rows[0]
        assert row.event_type == "authz.denied"
        assert row.action == "access"
        assert row.outcome == "denied"
        assert row.resource_id == "POST /variables"
        # The check runs before authentication, so the row names the address
        # the request came from rather than the token's owner.
        assert row.actor_sub is None
        assert row.client_ip is not None
        assert row.user_agent == "denial-test/1.0"
        details = row.details_json
        assert details["reason"] == "policy_disabled"
        assert details["status_code"] == 403
        assert details["policy"] == "disabled"
        assert details["request"] == {"method": "POST", "path": "/variables"}

    @pytest.mark.asyncio
    async def test_the_route_next_to_it_still_works(
        self, api_client, db_session, default_org, monkeypatch
    ):
        """Disabling one route leaves its siblings reachable, and unrecorded."""
        _disable(monkeypatch, "POST", "/variables")
        token, _pat = await _mint_pat(db_session, scopes=["admin"], org_id=default_org.id)

        response = await api_client.get("/variables", headers=_auth(token))
        assert response.status_code == 200, response.text
        assert await _route_rows(db_session) == []


class TestThrottle:
    @pytest.mark.asyncio
    async def test_a_burst_is_one_row_and_the_next_window_carries_the_count(
        self, api_client, db_session, default_org
    ):
        token, pat = await _mint_pat(db_session, scopes=["viewer"], org_id=default_org.id)

        for _ in range(20):
            response = await api_client.post("/variables", json={}, headers=_auth(token))
            assert response.status_code == 403

        rows = await _route_rows(db_session)
        assert len(rows) == 1

        key = (f"pat:{pat.id}", "POST /variables")
        started, suppressed = access_audit._windows[key]
        assert suppressed == 19
        # Age the window past the throttle so the next denial opens a new one.
        access_audit._windows[key] = (started - 10_000.0, suppressed)

        response = await api_client.post("/variables", json={}, headers=_auth(token))
        assert response.status_code == 403

        rows = await _route_rows(db_session)
        assert len(rows) == 2
        assert rows[-1].details_json["suppressed_count"] == 19

    @pytest.mark.asyncio
    async def test_window_of_zero_records_every_denial(
        self, api_client, db_session, default_org, monkeypatch
    ):
        monkeypatch.setattr(get_settings(), "audit_denial_throttle_seconds", 0)
        token, _pat = await _mint_pat(db_session, scopes=["viewer"], org_id=default_org.id)

        for _ in range(3):
            response = await api_client.post("/variables", json={}, headers=_auth(token))
            assert response.status_code == 403

        assert len(await _route_rows(db_session)) == 3

    @pytest.mark.asyncio
    async def test_different_callers_are_not_throttled_together(
        self, api_client, db_session, default_org
    ):
        token_a, _ = await _mint_pat(db_session, scopes=["viewer"], org_id=default_org.id)
        token_b, _ = await _mint_pat(db_session, scopes=["viewer"], org_id=default_org.id)

        for token in (token_a, token_b, token_a, token_b):
            response = await api_client.post("/variables", json={}, headers=_auth(token))
            assert response.status_code == 403

        rows = await _route_rows(db_session)
        assert len(rows) == 2
        assert {row.actor_sub for row in rows} == {
            row.actor_sub for row in rows if row.actor_sub is not None
        }
        assert len({row.actor_sub for row in rows}) == 2


class TestAuthenticationFailures:
    @pytest.mark.asyncio
    async def test_revoked_token_is_attributed_to_its_owner(
        self, api_client, db_session, default_org
    ):
        token, pat = await _mint_pat(
            db_session, scopes=["viewer"], org_id=default_org.id, revoked=True
        )

        response = await api_client.get("/variables", headers=_auth(token))
        assert response.status_code == 401, response.text

        rows = await _route_rows(db_session)
        assert len(rows) == 1
        row = rows[0]
        assert row.event_type == "auth.failed"
        assert row.action == "authenticate"
        assert row.outcome == "denied"
        assert row.resource_id == "GET /variables"
        assert row.actor_sub == f"pat:{pat.id}"
        assert row.actor_username == "bot"
        assert row.actor_auth_method == "pat"
        assert row.org_id == default_org.id
        assert row.details_json["reason"] == "pat_revoked"
        assert row.details_json["status_code"] == 401

    @pytest.mark.asyncio
    async def test_expired_token_is_recorded(self, api_client, db_session, default_org):
        token, pat = await _mint_pat(
            db_session, scopes=["viewer"], org_id=default_org.id, expired=True
        )

        response = await api_client.get("/variables", headers=_auth(token))
        assert response.status_code == 401, response.text

        rows = await _route_rows(db_session)
        assert len(rows) == 1
        assert rows[0].event_type == "auth.failed"
        assert rows[0].actor_sub == f"pat:{pat.id}"
        assert rows[0].details_json["reason"] == "pat_expired"

    @pytest.mark.asyncio
    async def test_anonymous_failures_are_log_only(
        self, api_client, db_session, caplog, monkeypatch
    ):
        use_service_tokens(monkeypatch, worker="worker-secret")
        caplog.set_level(logging.INFO, logger="hegemony.audit")

        assert (await api_client.get("/variables")).status_code == 401
        assert (
            await api_client.get("/variables", headers={"Authorization": "Token nope"})
        ).status_code == 401
        assert (
            await api_client.get("/variables", headers=_auth(TOKEN_PREFIX + "0" * 40))
        ).status_code == 401
        assert (
            await api_client.post(
                "/internal/workers/heartbeat",
                json={"worker_id": "w", "host_task_queue": "q", "capabilities": []},
            )
        ).status_code == 401

        assert await _route_rows(db_session) == []
        records = [
            r for r in caplog.records if r.name == "hegemony.audit" and r.msg == "auth_failed"
        ]
        reasons = [r.audit["reason"] for r in records]
        assert reasons == [
            "missing_token",
            "invalid_authorization_header",
            "pat_unknown",
            "service_token_missing",
        ]
        levels = {r.audit["reason"]: r.levelno for r in records}
        assert levels["missing_token"] == logging.INFO
        # No credential at all, the same story as a browser that has not
        # signed in — not an incident, so not a warning.
        assert levels["service_token_missing"] == logging.INFO
        # A credential that was presented and rejected is a different matter.
        assert levels["pat_unknown"] == logging.WARNING
        first = records[0].audit
        assert first["resource_id"] == "GET /variables"
        assert first["status_code"] == 401
        assert first["client_ip"] is not None
