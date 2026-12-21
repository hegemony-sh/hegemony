# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The platform auditor token: an unbound PAT whose one scope is ``auditor``.

It reads, and exports, the audit log of every organization and does nothing
else that is organization-scoped. Any other scope, or an organization binding,
makes it an ordinary token. The tests go through the real middleware, so org
resolution, the action allowlist and the router's scoping all run.
"""

import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth.org_resolution import is_platform_auditor_token
from apps.api.models import AuditLog as AuditLogModel
from packages.core import get_settings
from tests.api.tenancy.test_org_rbac import _auth, _client_with_db, _mint_pat


@pytest.fixture(autouse=True)
def _enable_auth(monkeypatch):
    # The real-auth path, so PATs are validated and org resolution is strict.
    monkeypatch.setattr(get_settings(), "auth_disabled", False)


async def _seed(db: AsyncSession, *org_ids: UUID | None) -> None:
    for org_id in org_ids:
        db.add(
            AuditLogModel(
                id=uuid4(),
                org_id=org_id,
                ts=datetime.now(UTC),
                event_type="entity.updated",
                actor_sub="sub-actor",
                actor_username="actor",
                resource_type="variable",
                resource_id=str(org_id),
                action="update",
                outcome="success",
                details_json={},
            )
        )
    await db.commit()


def test_only_an_unbound_auditor_only_token_is_a_platform_auditor():
    assert is_platform_auditor_token(None, ["auditor"])
    assert not is_platform_auditor_token(uuid4(), ["auditor"])
    assert not is_platform_auditor_token(None, ["auditor", "viewer"])
    assert not is_platform_auditor_token(None, ["admin"])
    assert not is_platform_auditor_token(None, [])


@pytest.mark.asyncio
async def test_reads_every_organizations_entries(db_session, default_org, second_org):
    await _seed(db_session, default_org.id, second_org.id, None)
    token = await _mint_pat(db_session, scopes=["auditor"])
    async with _client_with_db(db_session) as client:
        r = await client.get("/audit-logs", headers=_auth(token))
    assert r.status_code == 200, r.text
    orgs = {item["org_id"] for item in r.json()["items"]}
    assert orgs == {str(default_org.id), str(second_org.id), None}


@pytest.mark.asyncio
async def test_exports_every_organizations_entries(db_session, default_org, second_org):
    await _seed(db_session, default_org.id, second_org.id, None)
    token = await _mint_pat(db_session, scopes=["auditor"])
    async with _client_with_db(db_session) as client:
        r = await client.get("/audit-logs/export", headers=_auth(token))
    assert r.status_code == 200, r.text
    orgs = {json.loads(line)["org_id"] for line in r.text.splitlines()}
    assert orgs == {str(default_org.id), str(second_org.id), None}


@pytest.mark.asyncio
async def test_may_not_call_other_org_routes(db_session, default_org, second_org):
    token = await _mint_pat(db_session, scopes=["auditor"])
    async with _client_with_db(db_session) as client:
        r = await client.get("/variables", headers=_auth(token))
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == "A platform auditor token may only read the audit log"


@pytest.mark.asyncio
async def test_may_not_name_an_organization(db_session, default_org, second_org):
    # It has no membership, so choosing an organization fails like any
    # non-admin unbound token's; it reads every organization without one.
    token = await _mint_pat(db_session, scopes=["auditor"])
    async with _client_with_db(db_session) as client:
        r = await client.get("/audit-logs", headers=_auth(token, org_ref="org-b"))
    assert r.status_code == 403, r.text


@pytest.mark.asyncio
async def test_may_not_run_retention_cleanup(db_session, default_org):
    token = await _mint_pat(db_session, scopes=["auditor"])
    async with _client_with_db(db_session) as client:
        r = await client.post("/audit-logs/cleanup", headers=_auth(token))
    assert r.status_code == 403, r.text


@pytest.mark.asyncio
async def test_an_extra_scope_makes_an_ordinary_unbound_token(db_session, default_org, second_org):
    # Without the platform auditor rule an unbound non-admin token resolves
    # no organization, so the audit log stays closed to it.
    token = await _mint_pat(db_session, scopes=["auditor", "viewer"])
    async with _client_with_db(db_session) as client:
        r = await client.get("/audit-logs", headers=_auth(token))
    assert r.status_code == 403, r.text


@pytest.mark.asyncio
async def test_a_bound_auditor_token_reads_its_organization_only(
    db_session, default_org, second_org
):
    await _seed(db_session, default_org.id, second_org.id, None)
    token = await _mint_pat(db_session, scopes=["auditor"], org_id=second_org.id)
    async with _client_with_db(db_session) as client:
        r = await client.get("/audit-logs", headers=_auth(token))
    assert r.status_code == 200, r.text
    assert {item["org_id"] for item in r.json()["items"]} == {str(second_org.id)}


@pytest.mark.asyncio
async def test_still_reads_when_the_default_org_is_deactivated(db_session, default_org, second_org):
    # The default org is only a placeholder for this token, so its lifecycle
    # must not stop platform-wide audit collection.
    await _seed(db_session, second_org.id)
    default_org.is_active = False
    await db_session.commit()
    token = await _mint_pat(db_session, scopes=["auditor"])
    async with _client_with_db(db_session) as client:
        r = await client.get("/audit-logs", headers=_auth(token))
        denied = await client.get("/variables", headers=_auth(token))
    assert r.status_code == 200, r.text
    assert {item["org_id"] for item in r.json()["items"]} == {str(second_org.id)}
    assert denied.status_code == 403


@pytest.mark.asyncio
async def test_names_the_missing_default_org(db_session, default_org, monkeypatch):
    # Without the default org the token has no placeholder; the refusal says
    # so instead of claiming the token has no memberships.
    monkeypatch.setattr(get_settings(), "default_org_slug", "no-such-org")
    token = await _mint_pat(db_session, scopes=["auditor"])
    async with _client_with_db(db_session) as client:
        r = await client.get("/audit-logs", headers=_auth(token))
    assert r.status_code == 403
    assert "default organization 'no-such-org'" in r.text
