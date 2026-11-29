# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Access changes in a configuration bundle take the rights of their direct routes.

A plan, import or apply that would change the organization directory
(organizations, memberships, IdP mappings) or the permission overrides needs
the rights of the routes that make those changes directly, or the platform
admin role, and the import holds each such write to those rights as it makes
it. The HTTP tests drive the real ASGI app with personal access tokens; a
platform administrator first allocates ``config_exchange:execute`` to the
operator role on the Permissions page.
"""

import dataclasses
import time
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import pytest
import yaml
from sqlalchemy import select

from apps.api.auth import access_audit, permissions as permissions_module
from apps.api.auth.permissions import PermissionOverridesSnapshot
from apps.api.auth.principal import Principal
from apps.api.models import (
    AuditLog,
    ConfigExchangeImportPlan,
    Organization,
    OrgIdpMapping,
    OrgMembership,
    PermissionActionOverride,
    PermissionOverride,
    PermissionStepUpOverride,
    PersonalAccessToken,
    SecretBackend,
    Site,
    User,
)
from apps.api.routers import config_exchange as cx_router, permissions as permissions_router
from apps.api.routers.config_exchange import (
    DispatchContext,
    _access_change_check,
    _ensure_access_changes_permitted,
)
from apps.api.schemas_config_exchange import ImportRequest
from apps.api.services import api_tokens as pat_svc
from apps.api.services.sync.operations.errors import (
    AccessChangeNotPermittedError,
    StepUpRequiredError,
)
from apps.api.services.sync.serialization.layouts.single_yaml import (
    access_change_routes,
    export_single_yaml,
    import_single_yaml,
)
from packages.core import get_settings
from packages.core.enums import ConfigExchangeActorKind

OPERATIONS = "/config-exchange/operations"


async def _mint_pat(db_session, *, scopes, username: str) -> str:
    plaintext, token_hash, display = pat_svc.generate_token()
    db_session.add(
        PersonalAccessToken(
            id=uuid4(),
            org_id=None,
            user_username=username,
            name="test",
            token_hash=token_hash,
            display_prefix=display,
            scopes=scopes,
            issued_by_username="root",
        )
    )
    await db_session.commit()
    return plaintext


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Correlation-ID": str(uuid4())}


def _operation(operation: str, yaml_content: str) -> dict:
    return {
        "operation": operation,
        "layout": "single_yaml",
        "transport": "inline",
        "scope": "platform",
        "yaml_content": yaml_content,
    }


def _bundle(default_org, **sections) -> str:
    """A bundle that lists the default org unchanged, plus ``sections``."""
    org = {"slug": default_org.slug, "name": default_org.name, "members": []}
    org.update(sections.pop("org", {}))
    return yaml.safe_dump({"schema_version": 2, "organizations": [org], **sections})


async def _no_run_record(*_args, **_kwargs) -> None:
    return None


@pytest.fixture(autouse=True)
def _real_auth(monkeypatch, db_session):
    """Real authentication, with every session the request opens sharing ``db_session``."""

    @asynccontextmanager
    async def _shared_session():
        yield db_session

    monkeypatch.setattr(get_settings(), "auth_disabled", False)
    # Tokens stand in for signed-in administrators here, also on the routes
    # that need step-up authentication (setting an override).
    monkeypatch.setattr(get_settings(), "step_up_allow_tokens", True)
    # The test owns the override snapshot; monkeypatch restores the previous one.
    monkeypatch.setattr(permissions_module, "_overrides_snapshot", None)
    monkeypatch.setattr(permissions_router, "async_session_factory", _shared_session)
    monkeypatch.setattr(cx_router, "async_session_factory", _shared_session)
    # The run record opens a session of its own, which SQLite locks out here.
    monkeypatch.setattr(cx_router, "_record_config_exchange_run", _no_run_record)
    access_audit.reset_denial_windows_for_tests()
    yield
    access_audit.reset_denial_windows_for_tests()


@pytest.fixture
async def admin_token(db_session) -> str:
    return await _mint_pat(db_session, scopes=["admin"], username="root")


@pytest.fixture
async def operator(db_session, default_org) -> User:
    """A user who is a viewer of the default organization."""
    user = User(sub="kc-op", username="op", is_active=True)
    db_session.add(user)
    await db_session.flush()
    db_session.add(
        OrgMembership(user_id=user.id, org_id=default_org.id, role="viewer", source="manual")
    )
    await db_session.commit()
    return user


@pytest.fixture
async def operator_token(api_client, db_session, admin_token, operator) -> str:
    """An operator PAT, after an administrator allocated the importer to operators."""
    response = await api_client.put(
        "/settings/permissions/actions/override",
        json={"action": "config_exchange:execute", "policy": "operator"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert response.status_code == 200, response.text
    return await _mint_pat(db_session, scopes=["operator"], username="op")


async def _membership_role(db_session, user: User, org) -> str | None:
    return await db_session.scalar(
        select(OrgMembership.role).where(
            OrgMembership.user_id == user.id, OrgMembership.org_id == org.id
        )
    )


_ACTION_OVERRIDE = yaml.safe_dump(
    {
        "schema_version": 2,
        "permission_action_overrides": [{"action": "audit_log:view", "policy": "operator"}],
    }
)


def _access_changes(default_org) -> dict[str, str]:
    return {
        "membership": _bundle(default_org, org={"members": [{"user": "kc-op", "role": "admin"}]}),
        "idp_mapping": _bundle(
            default_org,
            org={"idp_mappings": [{"claim": "groups", "value": "/ops", "role": "admin"}]},
        ),
        "new_org": yaml.safe_dump(
            {"schema_version": 2, "organizations": [{"slug": "acme", "name": "Acme"}]}
        ),
        "action_override": _ACTION_OVERRIDE,
        "route_override": yaml.safe_dump(
            {
                "schema_version": 2,
                "permission_overrides": [
                    {"method": "GET", "path": "/audit-logs", "policy": "operator"}
                ],
            }
        ),
        # Switching off the fresh sign-in an action asks for.
        "step_up_override": yaml.safe_dump(
            {
                "schema_version": 2,
                "permission_step_up_overrides": [
                    {"action": "secret_backend:manage", "required": False}
                ],
            }
        ),
        # A platform setting: only a platform admin may change one.
        "platform_setting": yaml.safe_dump(
            {
                "schema_version": 2,
                "platform_settings": [{"key": "org_auto_join", "value": False}],
            }
        ),
    }


class TestDelegatedImporter:
    @pytest.mark.asyncio
    async def test_direct_routes_refuse_the_operator(
        self, api_client, operator, operator_token, default_org
    ):
        """The baseline the import is held to."""
        member = await api_client.patch(
            f"/orgs/{default_org.slug}/members/{operator.id}",
            json={"role": "admin"},
            headers=_headers(operator_token),
        )
        matrix = await api_client.put(
            "/settings/permissions/actions/override",
            json={"action": "audit_log:view", "policy": "operator"},
            headers=_headers(operator_token),
        )
        assert (member.status_code, matrix.status_code) == (403, 403)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "change",
        [
            "membership",
            "idp_mapping",
            "new_org",
            "action_override",
            "route_override",
            "step_up_override",
            "platform_setting",
        ],
    )
    async def test_import_with_access_changes_is_refused(
        self, api_client, db_session, operator, operator_token, default_org, change
    ):
        response = await api_client.post(
            OPERATIONS,
            json=_operation("import", _access_changes(default_org)[change]),
            headers=_headers(operator_token),
        )

        assert response.status_code == 403, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "ACCESS_CHANGE_NOT_PERMITTED"
        assert detail["details"]["routes"]
        assert await _membership_role(db_session, operator, default_org) == "viewer"
        assert await db_session.scalar(select(OrgIdpMapping.id)) is None
        assert (
            await db_session.scalar(select(Organization.id).where(Organization.slug == "acme"))
            is None
        )
        assert await db_session.scalar(select(PermissionOverride.id)) is None
        assert (
            await db_session.scalar(
                select(PermissionActionOverride.id).where(
                    PermissionActionOverride.action == "audit_log:view"
                )
            )
            is None
        )
        assert await db_session.scalar(select(PermissionStepUpOverride.id)) is None

    @pytest.mark.asyncio
    async def test_refusal_is_audited_as_an_access_denial(
        self, api_client, db_session, operator_token, default_org
    ):
        response = await api_client.post(
            OPERATIONS,
            json=_operation("import", _access_changes(default_org)["membership"]),
            headers=_headers(operator_token),
        )
        assert response.status_code == 403, response.text

        row = await db_session.scalar(select(AuditLog).where(AuditLog.event_type == "authz.denied"))
        assert row is not None
        assert (row.action, row.outcome, row.resource_type) == ("access", "denied", "api_route")
        assert row.resource_id == f"POST {OPERATIONS}"
        assert row.actor_username == "op"
        assert row.details_json["reason"] == "bundle_access_changes"
        assert "/members" in row.details_json["detail"]
        assert "operator" in row.details_json["effective_roles"]

    @pytest.mark.asyncio
    async def test_unchanged_directory_and_other_sections_still_import(
        self, api_client, db_session, operator, operator_token
    ):
        """An exported bundle carries the whole directory; unchanged, it needs no extra rights."""
        bundle = yaml.safe_load(await export_single_yaml(db_session))
        bundle["sites"] = [{"name": "Delegated HQ"}]

        response = await api_client.post(
            OPERATIONS,
            json=_operation("import", yaml.safe_dump(bundle)),
            headers=_headers(operator_token),
        )

        assert response.status_code == 200, response.text
        assert await db_session.scalar(select(Site.id).where(Site.name == "Delegated HQ"))

    @pytest.mark.asyncio
    async def test_plan_is_refused_and_an_admins_plan_waits_for_an_admin(
        self, api_client, db_session, operator, operator_token, admin_token, default_org
    ):
        bundle = _access_changes(default_org)["membership"]
        refused_plan = await api_client.post(
            OPERATIONS, json=_operation("plan", bundle), headers=_headers(operator_token)
        )
        assert refused_plan.status_code == 403, refused_plan.text

        plan = await api_client.post(
            OPERATIONS, json=_operation("plan", bundle), headers=_headers(admin_token)
        )
        assert plan.status_code == 200, plan.text
        apply = {
            "operation": "apply",
            "layout": "single_yaml",
            "transport": "upload",
            "scope": "platform",
            "plan_id": plan.json()["plan_id"],
            "content_sha256": plan.json()["content_sha256"],
        }

        refused_apply = await api_client.post(
            OPERATIONS, json=apply, headers=_headers(operator_token)
        )
        assert refused_apply.status_code == 403, refused_apply.text
        stored = await db_session.get(ConfigExchangeImportPlan, UUID(plan.json()["plan_id"]))
        assert stored is not None and not stored.consumed and not stored.invalidated
        assert await _membership_role(db_session, operator, default_org) == "viewer"

        applied = await api_client.post(OPERATIONS, json=apply, headers=_headers(admin_token))
        assert applied.status_code == 200, applied.text
        assert await _membership_role(db_session, operator, default_org) == "admin"


class TestPlatformAdmin:
    @pytest.mark.asyncio
    async def test_admin_imports_memberships_and_overrides(
        self, api_client, db_session, operator, admin_token, default_org
    ):
        bundle = yaml.safe_load(_access_changes(default_org)["membership"])
        bundle["permission_action_overrides"] = [{"action": "audit_log:view", "policy": "operator"}]

        response = await api_client.post(
            OPERATIONS,
            json=_operation("import", yaml.safe_dump(bundle)),
            headers=_headers(admin_token),
        )

        assert response.status_code == 200, response.text
        assert await _membership_role(db_session, operator, default_org) == "admin"
        override = await db_session.scalar(
            select(PermissionActionOverride.policy).where(
                PermissionActionOverride.action == "audit_log:view"
            )
        )
        assert override == "operator"


def _ctx(
    principal: Principal | None,
    *,
    signed_in_ago: float | None = 0,
    auth_method: str | None = "jwt",
) -> DispatchContext:
    """A caller that signed in ``signed_in_ago`` seconds ago (None: no sign-in time)."""
    if principal is not None:
        principal = dataclasses.replace(
            principal,
            auth_time=None if signed_in_ago is None else int(time.time() - signed_in_ago),
        )
    return DispatchContext(
        correlation_id=str(uuid4()),
        actor="op",
        actor_kind=ConfigExchangeActorKind.USER,
        principal=principal,
        auth_method=auth_method,
    )


_OPERATOR = Principal(sub="kc-op", username="op", realm_roles=["operator"])


class TestDirectRouteRights:
    """The check follows the effective policy of each direct route, overrides included."""

    @pytest.mark.asyncio
    async def test_org_admin_may_change_members_of_that_org_only(
        self, db_session, operator, default_org, second_org
    ):
        membership = await db_session.scalar(
            select(OrgMembership).where(OrgMembership.user_id == operator.id)
        )
        membership.role = "admin"
        other = User(sub="kc-other", username="other", is_active=True)
        db_session.add(other)
        await db_session.commit()
        own_org = _bundle(default_org, org={"members": [{"user": "kc-other", "role": "viewer"}]})
        other_org = yaml.safe_dump(
            {
                "schema_version": 2,
                "organizations": [
                    {
                        "slug": second_org.slug,
                        "name": second_org.name,
                        "members": [{"user": "kc-other", "role": "viewer"}],
                    }
                ],
            }
        )

        await _ensure_access_changes_permitted(db_session, _ctx(_OPERATOR), own_org)
        with pytest.raises(AccessChangeNotPermittedError) as refused:
            await _ensure_access_changes_permitted(db_session, _ctx(_OPERATOR), other_org)
        assert refused.value.detail["routes"] == [f"POST /orgs/{second_org.slug}/members"]

    @pytest.mark.asyncio
    async def test_reallocated_member_management_is_honoured(
        self, monkeypatch, db_session, operator, default_org
    ):
        bundle = _access_changes(default_org)["membership"]
        with pytest.raises(AccessChangeNotPermittedError):
            await _ensure_access_changes_permitted(db_session, _ctx(_OPERATOR), bundle)

        monkeypatch.setattr(
            permissions_module,
            "_overrides_snapshot",
            PermissionOverridesSnapshot(
                loaded_at_monotonic=0.0,
                expires_at_monotonic=1e12,
                overrides={},
                orphaned_count=0,
                action_overrides={"org_member:manage": "operator"},
                orphaned_action_count=0,
            ),
        )
        await _ensure_access_changes_permitted(db_session, _ctx(_OPERATOR), bundle)

    @pytest.mark.asyncio
    async def test_override_changes_need_the_platform_admin_role(self, db_session):
        with pytest.raises(AccessChangeNotPermittedError):
            await _ensure_access_changes_permitted(db_session, _ctx(_OPERATOR), _ACTION_OVERRIDE)
        with pytest.raises(AccessChangeNotPermittedError):
            await _ensure_access_changes_permitted(db_session, _ctx(None), _ACTION_OVERRIDE)
        admin = Principal(sub="kc-root", username="root", realm_roles=["admin"])
        await _ensure_access_changes_permitted(db_session, _ctx(admin), _ACTION_OVERRIDE)

    @pytest.mark.asyncio
    async def test_unchanged_overrides_need_no_rights(self, db_session):
        db_session.add(PermissionActionOverride(action="audit_log:view", policy="operator"))
        db_session.add(PermissionOverride(method="GET", path="/audit-logs", policy="operator"))
        await db_session.commit()
        bundle = yaml.safe_dump(
            {
                "schema_version": 2,
                "permission_overrides": [
                    {"method": "get", "path": "/audit-logs", "policy": "operator"}
                ],
                "permission_action_overrides": [{"action": "audit_log:view", "policy": "operator"}],
            }
        )
        assert await access_change_routes(db_session, bundle) == []


_REFUSED = "left as it is: you do not have the rights to change it"


def _change_live_state_after_the_check(monkeypatch, change) -> None:
    """Run ``change(db)`` once the up-front check has passed, before the import writes."""
    check = cx_router._ensure_access_changes_permitted

    async def check_then_change(db, ctx, yaml_content):
        await check(db, ctx, yaml_content)
        await change(db)

    monkeypatch.setattr(cx_router, "_ensure_access_changes_permitted", check_then_change)


class TestImportWrites:
    """The import asks for the right of each access write against the live row it changes."""

    @pytest.mark.asyncio
    async def test_an_override_changed_after_the_check_is_left_to_the_holder_of_its_right(
        self, monkeypatch, api_client, db_session, operator_token, default_org
    ):
        db_session.add(PermissionOverride(method="GET", path="/audit-logs", policy="operator"))
        await db_session.commit()

        async def an_admin_sets_another_policy(db):
            override = await db.scalar(select(PermissionOverride))
            override.policy = "admin"
            await db.flush()

        _change_live_state_after_the_check(monkeypatch, an_admin_sets_another_policy)
        response = await api_client.post(
            OPERATIONS,
            json=_operation("import", _access_changes(default_org)["route_override"]),
            headers=_headers(operator_token),
        )

        assert response.status_code == 200, response.text
        assert f"permission override 'GET /audit-logs' {_REFUSED}" in response.json()["warnings"]
        assert await db_session.scalar(select(PermissionOverride.policy)) == "admin"

    @pytest.mark.asyncio
    async def test_a_membership_changed_after_the_check_is_left_to_the_holder_of_its_right(
        self, monkeypatch, api_client, db_session, operator_token, default_org
    ):
        other = User(sub="kc-other", username="other", is_active=True)
        db_session.add(other)
        await db_session.flush()
        db_session.add(
            OrgMembership(user_id=other.id, org_id=default_org.id, role="viewer", source="manual")
        )
        await db_session.commit()

        async def an_admin_changes_the_role(db):
            membership = await db.scalar(
                select(OrgMembership).where(OrgMembership.user_id == other.id)
            )
            membership.role = "operator"
            await db.flush()

        _change_live_state_after_the_check(monkeypatch, an_admin_changes_the_role)
        bundle = _bundle(default_org, org={"members": [{"user": "kc-other", "role": "viewer"}]})
        response = await api_client.post(
            OPERATIONS, json=_operation("import", bundle), headers=_headers(operator_token)
        )

        assert response.status_code == 200, response.text
        assert (
            f"organization '{default_org.slug}': membership for 'kc-other' {_REFUSED}"
            in response.json()["warnings"]
        )
        assert await _membership_role(db_session, other, default_org) == "operator"

    @pytest.mark.asyncio
    async def test_the_shared_designation_moves_only_with_the_right_to_change_its_holder(
        self, db_session, operator, default_org, second_org
    ):
        second_org.is_shared = True
        await db_session.commit()
        bundle = _bundle(default_org, org={"is_shared": True})

        result = await import_single_yaml(
            ImportRequest(yaml_content=bundle, dry_run=False),
            db_session,
            may_change_access=_access_change_check(db_session, _ctx(_OPERATOR)),
        )

        assert (
            f"organization directory (shared designation held by '{second_org.slug}') {_REFUSED}"
            in result.warnings
        )
        shared = await db_session.scalars(
            select(Organization.slug).where(Organization.is_shared.is_(True))
        )
        assert shared.all() == [second_org.slug]


async def _org_name(db_session, org) -> str | None:
    return await db_session.scalar(select(Organization.name).where(Organization.id == org.id))


class TestOrganizationNames:
    """Organization names are compared as the import applies them: trimmed."""

    @pytest.mark.asyncio
    async def test_a_name_differing_only_in_surrounding_whitespace_needs_no_rights(
        self, api_client, db_session, operator_token, default_org
    ):
        name = default_org.name
        bundle = _bundle(default_org, org={"name": f" {name} "})
        assert await access_change_routes(db_session, bundle) == []

        response = await api_client.post(
            OPERATIONS, json=_operation("import", bundle), headers=_headers(operator_token)
        )

        assert response.status_code == 200, response.text
        assert await _org_name(db_session, default_org) == name

    @pytest.mark.asyncio
    async def test_a_stored_name_is_trimmed_only_by_the_holder_of_the_right(
        self, api_client, db_session, operator, admin_token, default_org
    ):
        default_org.name = " Padded "
        await db_session.commit()
        bundle = _bundle(default_org, org={"name": " Padded "})
        assert await access_change_routes(db_session, bundle) == [
            ("PATCH", f"/orgs/{default_org.slug}")
        ]

        may_change_access = _access_change_check(db_session, _ctx(_OPERATOR))
        for dry_run in (True, False):
            result = await import_single_yaml(
                ImportRequest(yaml_content=bundle, dry_run=dry_run),
                db_session,
                may_change_access=may_change_access,
            )
            assert f"organization '{default_org.slug}' {_REFUSED}" in result.warnings
            assert await _org_name(db_session, default_org) == " Padded "

        response = await api_client.post(
            OPERATIONS, json=_operation("import", bundle), headers=_headers(admin_token)
        )
        assert response.status_code == 200, response.text
        assert await _org_name(db_session, default_org) == "Padded"


_ADMIN = Principal(sub="kc-admin", username="admin", realm_roles=["admin"])
_SETTING_BUNDLE = yaml.safe_dump(
    {"schema_version": 2, "platform_settings": [{"key": "org_auto_join", "value": False}]}
)
_SETTING_ROUTE = "PUT /settings/platform-configuration/org_auto_join"


@pytest.fixture
def step_up_on(monkeypatch):
    """Step-up at its defaults: a sign-in counts for 300 s, tokens may not."""
    import apps.api.auth.step_up as step_up_mod

    settings = get_settings().model_copy(
        update={"step_up_max_age_seconds": 300, "step_up_allow_tokens": False}
    )
    monkeypatch.setattr(step_up_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(cx_router, "get_settings", lambda: settings)
    return settings


@pytest.mark.usefixtures("step_up_on")
class TestFreshSignIn:
    """An import needs the fresh sign-in the direct routes of its changes need."""

    @pytest.mark.asyncio
    async def test_an_old_sign_in_is_asked_to_sign_in_again(self, db_session):
        with pytest.raises(StepUpRequiredError) as asked:
            await _ensure_access_changes_permitted(
                db_session, _ctx(_ADMIN, signed_in_ago=3600), _SETTING_BUNDLE
            )

        assert asked.value.http_status == 401
        assert asked.value.max_age == 300
        assert asked.value.detail["routes"] == [_SETTING_ROUTE]

    @pytest.mark.asyncio
    async def test_a_recent_sign_in_passes(self, db_session):
        await _ensure_access_changes_permitted(
            db_session, _ctx(_ADMIN, signed_in_ago=10), _SETTING_BUNDLE
        )

    @pytest.mark.asyncio
    async def test_a_preview_does_not_ask(self, db_session):
        await _ensure_access_changes_permitted(
            db_session, _ctx(_ADMIN, signed_in_ago=3600), _SETTING_BUNDLE, writes=False
        )

    @pytest.mark.asyncio
    async def test_a_token_cannot_give_one(self, db_session):
        with pytest.raises(AccessChangeNotPermittedError) as refused:
            await _ensure_access_changes_permitted(
                db_session, _ctx(_ADMIN, auth_method="pat"), _SETTING_BUNDLE
            )

        assert refused.value.detail == {"routes": [_SETTING_ROUTE], "reason": "step_up_token"}

    @pytest.mark.asyncio
    async def test_permission_changes_need_one_too(self, db_session, default_org):
        bundle = _access_changes(default_org)["route_override"]

        with pytest.raises(StepUpRequiredError):
            await _ensure_access_changes_permitted(
                db_session, _ctx(_ADMIN, signed_in_ago=3600), bundle
            )

    @pytest.mark.asyncio
    async def test_other_changes_need_none(self, db_session):
        bundle = yaml.safe_dump(
            {"schema_version": 2, "variables": [{"name": "region", "value": "eu"}]}
        )

        await _ensure_access_changes_permitted(db_session, _ctx(_ADMIN, signed_in_ago=3600), bundle)

    def test_the_answer_carries_the_challenge_the_web_app_answers(self) -> None:
        exc = cx_router._to_http_exception(
            StepUpRequiredError("needs a fresh sign-in", max_age=300), correlation_id="c"
        )

        assert exc.status_code == 401
        assert exc.headers is not None
        challenge = exc.headers["WWW-Authenticate"]
        assert 'error="insufficient_user_authentication"' in challenge
        assert 'max_age="300"' in challenge


@pytest.mark.asyncio
async def test_an_import_writes_its_audit_entries_before_it_commits(monkeypatch, db_session):
    """The commit that applies imported settings stores the audit entries with them."""
    from datetime import UTC, datetime

    from apps.api.schemas_config_exchange import ConfigExchangeOperationRequest

    calls: list[str] = []
    emit = cx_router._emit_config_exchange_audit_logs

    async def _emit(*args, **kwargs):
        calls.append("audit")
        return await emit(*args, **kwargs)

    async def _apply(_db, _result) -> None:
        calls.append("commit and apply")

    monkeypatch.setattr(cx_router, "_emit_config_exchange_audit_logs", _emit)
    monkeypatch.setattr(cx_router, "_apply_platform_settings_if_changed", _apply)
    request = ConfigExchangeOperationRequest.model_validate(_operation("import", _SETTING_BUNDLE))

    await cx_router._dispatch_import_single_yaml(
        db_session, request, _ctx(_ADMIN), datetime.now(UTC)
    )

    assert calls == ["audit", "commit and apply"]


def _backend_bundle(**overrides) -> str:
    backend = {
        "tag": "vault_ext",
        "scheme": "vault_ext",
        "name": "External",
        "type": "vault_kv2",
        "config": {"token": "{{ env('VAULT_TOKEN') }}"},
        **overrides,
    }
    return yaml.safe_dump({"schema_version": 3, "secret_backends": [backend]})


@pytest.mark.usefixtures("step_up_on", "default_org")
class TestFreshSignInForSecretBackends:
    """Adding or changing a secret backend asks for a fresh sign-in, as its page does."""

    @pytest.mark.asyncio
    async def test_a_new_backend_asks(self, db_session):
        with pytest.raises(StepUpRequiredError) as asked:
            await _ensure_access_changes_permitted(
                db_session, _ctx(_ADMIN, signed_in_ago=3600), _backend_bundle()
            )

        assert asked.value.detail["routes"] == ["POST /settings/secrets-backends"]

    @pytest.mark.asyncio
    async def test_an_unchanged_backend_does_not_ask_and_a_changed_one_does(self, db_session):
        bundle = _backend_bundle()
        result = await import_single_yaml(
            ImportRequest(yaml_content=bundle, dry_run=False), db_session
        )
        assert result.secret_backends.created == 1, result
        await db_session.commit()
        stale = _ctx(_ADMIN, signed_in_ago=3600)

        await _ensure_access_changes_permitted(db_session, stale, bundle)
        with pytest.raises(StepUpRequiredError) as asked:
            await _ensure_access_changes_permitted(
                db_session, stale, _backend_bundle(name="Renamed")
            )

        backend_id = await db_session.scalar(
            select(SecretBackend.id).where(SecretBackend.tag == "vault_ext")
        )
        assert asked.value.detail["routes"] == [f"PATCH /settings/secrets-backends/{backend_id}"]

    @pytest.mark.asyncio
    async def test_a_preview_does_not_ask(self, db_session):
        await _ensure_access_changes_permitted(
            db_session, _ctx(_ADMIN, signed_in_ago=3600), _backend_bundle(), writes=False
        )
