# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Who may read the inventory object types, judged by the organization role.

The object types and their counts are what the inventory browse pages read
next to the objects themselves, under the same ``inventory_object:view``
permission. A member who is an operator only inside an organization (their
sign-in carries no realm operator role) must reach all three, the way they
reach the objects.

The tests sign in members through the real middleware (a stub JWT validator
hands it the principal), so classification, org resolution and the
effective-role check all run.
"""

import types
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest

import apps.api.auth.rbac_middleware as rbac_mod
from apps.api.auth.principal import Principal
from apps.api.models import InventoryObject, OrgMembership, User
from packages.core import get_settings

PATHS = ("/inventory/object-types", "/inventory/object-types/counts")


@pytest.fixture
def sign_in(db_session, monkeypatch) -> Callable[..., Any]:
    """Return an async helper that adds a member and returns their request headers."""
    monkeypatch.setattr(get_settings(), "auth_disabled", False)
    monkeypatch.setattr(rbac_mod, "should_attempt_provisioning", lambda _sub: False)
    principals: dict[str, Principal] = {}
    validator = types.SimpleNamespace(validate_token=lambda token: principals[token])
    monkeypatch.setattr(rbac_mod, "get_jwt_validator", lambda: validator)

    async def _sign_in(
        *, memberships: dict[UUID, str], realm_roles: list[str] | None = None
    ) -> dict[str, str]:
        sub = f"kc-{uuid4().hex}"
        user = User(id=uuid4(), sub=sub, username=f"user-{sub[-8:]}")
        db_session.add(user)
        await db_session.flush()
        for org_id, role in memberships.items():
            db_session.add(OrgMembership(user_id=user.id, org_id=org_id, role=role))
        await db_session.commit()
        token = f"jwt-{sub}"
        principals[token] = Principal(
            sub=sub, username=user.username, realm_roles=list(realm_roles or [])
        )
        return {"Authorization": f"Bearer {token}"}

    return _sign_in


def _widget(org_id: UUID, external_id: str) -> InventoryObject:
    row = InventoryObject(
        object_type="widget",
        provider_id="acme:1",
        external_id=external_id,
        name=external_id,
        attributes={},
        sync_status="active",
    )
    row.org_id = org_id
    return row


@pytest.mark.asyncio
async def test_an_organization_operator_reads_the_object_types(api_client, sign_in, default_org):
    # The sign-in's realm roles say viewer; the membership says operator.
    headers = await sign_in(memberships={default_org.id: "operator"}, realm_roles=["viewer"])
    for path in PATHS:
        response = await api_client.get(path, headers=headers)
        assert response.status_code == 200, (path, response.text)


@pytest.mark.asyncio
async def test_an_organization_viewer_is_refused(api_client, sign_in, default_org):
    headers = await sign_in(memberships={default_org.id: "viewer"})
    for path in PATHS:
        response = await api_client.get(path, headers=headers)
        assert response.status_code == 403, (path, response.text)


@pytest.mark.asyncio
async def test_counts_hold_only_the_active_organizations_objects(
    api_client, db_session, sign_in, default_org, second_org
):
    db_session.add_all(
        [
            _widget(default_org.id, "mine"),
            _widget(second_org.id, "theirs-1"),
            _widget(second_org.id, "theirs-2"),
        ]
    )
    await db_session.commit()
    headers = await sign_in(memberships={default_org.id: "operator"})

    response = await api_client.get("/inventory/object-types/counts", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["counts"] == {"widget": 1}
