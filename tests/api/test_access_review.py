# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the access review export."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.auth.org_scope import classify_route
from apps.api.auth.permissions import lookup_permission
from apps.api.models import AuditLog, Organization, OrgMembership, PersonalAccessToken, User
from apps.api.services import access_review, api_tokens as pat_svc
from packages.core import get_settings

URL = "/platform/access-review"


def _token(username: str, *, name: str, **fields) -> PersonalAccessToken:
    _, token_hash, display = pat_svc.generate_token()
    return PersonalAccessToken(
        id=uuid4(),
        user_username=username,
        name=name,
        token_hash=token_hash,
        display_prefix=display,
        scopes=fields.pop("scopes", ["viewer"]),
        issued_by_username="root",
        **fields,
    )


@pytest.fixture
async def people(db_session, default_org, second_org):
    """Alice: two organizations and three tokens. Bob: nothing. A token with no user."""
    now = datetime.now(UTC)
    alice = User(
        id=uuid4(),
        sub="kc-alice",
        username="alice",
        email="alice@example.test",
        display_name="Alice",
        last_login_at=now - timedelta(days=2),
    )
    bob = User(id=uuid4(), sub="kc-bob", username="bob", email=None)
    db_session.add_all([alice, bob])
    await db_session.flush()
    db_session.add_all(
        [
            OrgMembership(user_id=alice.id, org_id=default_org.id, role="admin", source="manual"),
            OrgMembership(user_id=alice.id, org_id=second_org.id, role="viewer", source="idp"),
            _token("alice", name="laptop", org_id=default_org.id, scopes=["operator"]),
            _token("alice", name="old", expires_at=now - timedelta(days=1)),
            _token("alice", name="gone", revoked_at=now - timedelta(hours=1)),
            _token("ci-bot", name='=HYPERLINK("http://x")', scopes=["admin"]),
        ]
    )
    await db_session.commit()
    return {"alice": alice, "bob": bob}


def _user(body: dict, username: str) -> dict:
    [user] = [user for user in body["users"] if user["username"] == username]
    return user


def test_the_route_is_platform_classified_and_admin_only() -> None:
    """On an org-classified path an organization admin would satisfy ``admin``."""
    assert classify_route(URL) == "platform"
    rule = lookup_permission("GET", URL)
    assert rule is not None
    assert rule.required_roles == frozenset({"admin"})


@pytest.mark.asyncio
@pytest.mark.usefixtures("people")
async def test_the_export_lists_users_roles_and_tokens(api_client) -> None:
    response = await api_client.get(URL)

    assert response.status_code == 200
    body = response.json()
    alice = _user(body, "alice")
    assert alice["email"] == "alice@example.test"
    assert alice["last_login_at"] is not None
    assert [(m["org_slug"], m["role"], m["source"]) for m in alice["memberships"]] == [
        ("default", "admin", "manual"),
        ("org-b", "viewer", "idp"),
    ]
    tokens = {token["name"]: token for token in alice["tokens"]}
    assert set(tokens) == {"laptop", "old"}, "a revoked token is left out by default"
    assert tokens["laptop"]["status"] == "active"
    assert tokens["laptop"]["org_slug"] == "default"
    assert tokens["old"]["status"] == "expired"
    assert tokens["old"]["org_id"] is None
    # Never the token, nor its digest.
    assert "token_hash" not in tokens["laptop"] and "token" not in tokens["laptop"]

    bob = _user(body, "bob")
    assert bob["memberships"] == [] and bob["tokens"] == []
    assert [token["owner_username"] for token in body["tokens_without_user"]] == ["ci-bot"]


@pytest.mark.asyncio
async def test_an_organization_added_during_the_export_does_not_break_it(
    db_session, people, monkeypatch
) -> None:
    """Under READ COMMITTED each query sees rows committed since the one before it."""
    execute = db_session.execute
    calls = 0

    async def execute_then_add_an_organization(statement, *args, **kwargs):
        nonlocal calls
        result = await execute(statement, *args, **kwargs)
        calls += 1
        if calls == 1:
            late = Organization(id=uuid4(), slug="late", name="Late", is_active=True)
            db_session.add(late)
            await db_session.flush()
            db_session.add_all(
                [
                    OrgMembership(
                        user_id=people["alice"].id, org_id=late.id, role="viewer", source="manual"
                    ),
                    _token("alice", name="late", org_id=late.id),
                ]
            )
            await db_session.flush()
        return result

    monkeypatch.setattr(db_session, "execute", execute_then_add_an_organization)

    export = await access_review.build(db_session, include_revoked=False, now=datetime.now(UTC))

    [alice] = [user for user in export.users if user.username == "alice"]
    # A token bound to an organization is never shown as a platform token.
    assert all(token.org_slug for token in alice.tokens if token.org_id is not None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("people")
async def test_revoked_tokens_on_request(api_client) -> None:
    response = await api_client.get(URL, params={"include_revoked": "true"})

    tokens = {token["name"]: token for token in _user(response.json(), "alice")["tokens"]}
    assert tokens["gone"]["status"] == "revoked"
    assert response.json()["include_revoked"] is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("people")
async def test_the_csv_has_a_row_per_role_and_token(api_client) -> None:
    response = await api_client.get(URL, params={"format": "csv"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    assert "hegemony-access-review-" in response.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(response.text)))
    alice = [(row["access"], row["organization"]) for row in rows if row["username"] == "alice"]
    assert alice == [
        ("organization", "default"),
        ("organization", "org-b"),
        ("token", "default"),
        ("token", "(platform)"),
    ]
    assert [row["access"] for row in rows if row["username"] == "bob"] == ["none"]
    [bot] = [row for row in rows if row["username"] == "ci-bot"]
    assert bot["sub"] == ""
    assert bot["role_or_scopes"] == "admin"


@pytest.mark.asyncio
@pytest.mark.usefixtures("people")
async def test_a_cell_a_spreadsheet_would_run_is_written_as_text(api_client) -> None:
    """A token name is chosen by its creator; =HYPERLINK(...) must not become a formula."""
    response = await api_client.get(URL, params={"format": "csv"})

    [bot] = [
        row for row in csv.DictReader(io.StringIO(response.text)) if row["username"] == "ci-bot"
    ]
    assert bot["token_name"] == '\'=HYPERLINK("http://x")'


@pytest.mark.asyncio
@pytest.mark.usefixtures("people")
async def test_every_download_is_audited(api_client, db_session) -> None:
    await api_client.get(URL, params={"format": "csv"})

    [entry] = (
        await db_session.execute(select(AuditLog).where(AuditLog.event_type == "entity.exported"))
    ).scalars()
    assert entry.action == "export"
    assert entry.resource_type == "user"
    assert entry.org_id is None
    details = entry.details_json
    assert details["format"] == "csv"
    assert details["users"] >= 2
    assert details["tokens"] == 3


class TestOnlyPlatformAdmins:
    @pytest.fixture(autouse=True)
    def _enable_auth(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "auth_disabled", False)

    async def _bearer(self, db_session, **fields) -> dict[str, str]:
        plaintext, token_hash, display = pat_svc.generate_token()
        db_session.add(
            PersonalAccessToken(
                id=uuid4(),
                user_username="carol",
                name="probe",
                token_hash=token_hash,
                display_prefix=display,
                issued_by_username="root",
                **fields,
            )
        )
        await db_session.commit()
        return {"Authorization": f"Bearer {plaintext}"}

    @pytest.mark.asyncio
    async def test_an_organization_admin_is_refused(self, api_client, db_session, default_org):
        headers = await self._bearer(db_session, org_id=default_org.id, scopes=["admin"])

        response = await api_client.get(URL, headers=headers)

        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_a_viewer_is_refused(self, api_client, db_session):
        headers = await self._bearer(db_session, scopes=["viewer"])

        response = await api_client.get(URL, headers=headers)

        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_a_platform_admin_token_is_allowed(self, api_client, db_session):
        headers = await self._bearer(db_session, scopes=["admin"])

        response = await api_client.get(URL, headers=headers)

        assert response.status_code == 200
