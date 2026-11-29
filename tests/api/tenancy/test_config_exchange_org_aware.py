# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Org-aware Config Exchange bundles.

Exports stamp the active organization and carry the platform's org directory
(organizations, memberships, IdP mappings); imports restore the directory and
bind every resource apply to the bundle's target org instead of whatever org
the caller's request happened to resolve. Pre-tenancy bundles (no org fields)
keep importing into the ambient org.
"""

from uuid import uuid4

import pytest
import yaml
from sqlalchemy import select

from apps.api.models import Organization, OrgIdpMapping, OrgMembership, User, Variable
from apps.api.schemas_config_exchange import ImportRequest
from apps.api.services.sync.serialization.layouts.single_yaml import (
    export_single_yaml,
    import_single_yaml,
)
from apps.api.tenancy import DEFAULT_ORG_SLUG, current_org_id


async def _add_user(db_session, *, sub: str, username: str) -> User:
    user = User(sub=sub, username=username, is_active=True)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


class TestExportCarriesOrgDirectory:
    @pytest.mark.asyncio
    async def test_export_includes_orgs_members_and_mappings(
        self, db_session, default_org, second_org
    ):
        user = await _add_user(db_session, sub="kc-alice", username="alice")
        db_session.add(
            OrgMembership(user_id=user.id, org_id=second_org.id, role="admin", source="manual")
        )
        db_session.add(
            OrgIdpMapping(
                org_id=second_org.id,
                claim="groups",
                value="/orgs/org-b",
                role="operator",
                is_active=True,
            )
        )
        await db_session.commit()

        data = yaml.safe_load(await export_single_yaml(db_session))

        orgs = {o["slug"]: o for o in data["organizations"]}
        assert set(orgs) == {DEFAULT_ORG_SLUG, second_org.slug}
        org_b = orgs[second_org.slug]
        assert org_b["name"] == second_org.name
        assert org_b["members"] == [
            {"user": "kc-alice", "username": "alice", "role": "admin", "source": "manual"}
        ]
        assert org_b["idp_mappings"] == [
            {"claim": "groups", "value": "/orgs/org-b", "role": "operator", "is_active": True}
        ]

    @pytest.mark.asyncio
    async def test_export_stamps_active_org_slug(self, db_session, second_org):
        token = current_org_id.set(second_org.id)
        try:
            data = yaml.safe_load(await export_single_yaml(db_session))
        finally:
            current_org_id.reset(token)
        assert data["organization"] == second_org.slug


class TestImportRestoresOrgDirectory:
    @pytest.mark.asyncio
    async def test_creates_org_with_membership_and_mapping(self, db_session):
        await _add_user(db_session, sub="kc-bob", username="bob")
        bundle = {
            "schema_version": 2,
            "organizations": [
                {
                    "slug": "acme",
                    "name": "Acme",
                    "description": "Imported org",
                    "members": [{"user": "kc-bob", "role": "admin"}],
                    "idp_mappings": [{"claim": "groups", "value": "/orgs/acme", "role": "viewer"}],
                }
            ],
        }

        result = await import_single_yaml(
            ImportRequest(yaml_content=yaml.dump(bundle), dry_run=False),
            db_session,
            created_by="test",
        )
        await db_session.commit()

        assert result.success, result.warnings
        assert result.organizations.created == 1

        org = await db_session.scalar(select(Organization).where(Organization.slug == "acme"))
        assert org is not None and org.name == "Acme"
        membership = await db_session.scalar(
            select(OrgMembership).where(OrgMembership.org_id == org.id)
        )
        assert membership is not None and membership.role == "admin"
        mapping = await db_session.scalar(
            select(OrgIdpMapping).where(OrgIdpMapping.org_id == org.id)
        )
        assert mapping is not None and mapping.value == "/orgs/acme"

    @pytest.mark.asyncio
    async def test_unknown_member_subject_is_skipped_with_warning(self, db_session):
        bundle = {
            "schema_version": 2,
            "organizations": [
                {
                    "slug": "ghost",
                    "name": "Ghost",
                    "members": [{"user": "kc-nobody", "role": "viewer"}],
                }
            ],
        }

        result = await import_single_yaml(
            ImportRequest(yaml_content=yaml.dump(bundle), dry_run=False),
            db_session,
            created_by="test",
        )
        await db_session.commit()

        assert result.success
        assert any("kc-nobody" in w for w in result.organizations.warnings)
        org = await db_session.scalar(select(Organization).where(Organization.slug == "ghost"))
        assert org is not None
        assert (
            await db_session.scalar(select(OrgMembership).where(OrgMembership.org_id == org.id))
        ) is None

    @pytest.mark.asyncio
    async def test_existing_org_is_updated_by_slug(self, db_session, second_org):
        bundle = {
            "schema_version": 2,
            "organizations": [{"slug": second_org.slug, "name": "Renamed B", "is_active": False}],
        }

        result = await import_single_yaml(
            ImportRequest(yaml_content=yaml.dump(bundle), dry_run=False),
            db_session,
            created_by="test",
        )
        await db_session.commit()

        assert result.success
        assert result.organizations.updated == 1
        await db_session.refresh(second_org)
        assert second_org.name == "Renamed B"
        assert second_org.is_active is False

    @pytest.mark.asyncio
    async def test_dry_run_creates_nothing(self, db_session):
        bundle = {
            "schema_version": 2,
            "organizations": [{"slug": "phantom", "name": "Phantom"}],
        }

        result = await import_single_yaml(
            ImportRequest(yaml_content=yaml.dump(bundle), dry_run=True),
            db_session,
            created_by="test",
        )
        await db_session.commit()

        assert result.success
        assert result.organizations.created == 1
        assert (
            await db_session.scalar(select(Organization).where(Organization.slug == "phantom"))
        ) is None


class TestImportBindsTargetOrg:
    @pytest.mark.asyncio
    async def test_resources_land_in_the_bundle_org(self, db_session, second_org):
        bundle = {
            "schema_version": 2,
            "organization": second_org.slug,
            "variables": [{"name": "CX_TARGETED", "value": "yes"}],
        }

        # Ambient context is unscoped (would default-stamp to the default org
        # via the test session hook) — the binding must override that.
        result = await import_single_yaml(
            ImportRequest(yaml_content=yaml.dump(bundle), dry_run=False),
            db_session,
            created_by="test",
        )
        await db_session.commit()

        assert result.success, result.warnings
        assert result.organization == second_org.slug
        variable = await db_session.scalar(select(Variable).where(Variable.name == "CX_TARGETED"))
        assert variable is not None
        assert variable.org_id == second_org.id

    @pytest.mark.asyncio
    async def test_bundle_can_create_its_own_target_org(self, db_session):
        bundle = {
            "schema_version": 2,
            "organization": "fresh",
            "organizations": [{"slug": "fresh", "name": "Fresh"}],
            "variables": [{"name": "CX_FRESH", "value": "yes"}],
        }

        result = await import_single_yaml(
            ImportRequest(yaml_content=yaml.dump(bundle), dry_run=False),
            db_session,
            created_by="test",
        )
        await db_session.commit()

        assert result.success, result.warnings
        org = await db_session.scalar(select(Organization).where(Organization.slug == "fresh"))
        assert org is not None
        variable = await db_session.scalar(select(Variable).where(Variable.name == "CX_FRESH"))
        assert variable is not None
        assert variable.org_id == org.id

    @pytest.mark.asyncio
    async def test_unknown_target_org_fails_closed(self, db_session):
        bundle = {
            "schema_version": 2,
            "organization": f"missing-{uuid4().hex[:8]}",
            "variables": [{"name": "CX_LOST", "value": "no"}],
        }

        result = await import_single_yaml(
            ImportRequest(yaml_content=yaml.dump(bundle), dry_run=False),
            db_session,
            created_by="test",
        )
        await db_session.commit()

        assert result.success is False
        assert any("does not exist" in w for w in result.warnings)
        assert (await db_session.scalar(select(Variable).where(Variable.name == "CX_LOST"))) is None

    @pytest.mark.asyncio
    async def test_legacy_bundle_without_org_fields_still_imports(self, db_session, default_org):
        bundle = {
            "schema_version": 2,
            "variables": [{"name": "CX_LEGACY", "value": "ok"}],
        }

        result = await import_single_yaml(
            ImportRequest(yaml_content=yaml.dump(bundle), dry_run=False),
            db_session,
            created_by="test",
        )
        await db_session.commit()

        assert result.success, result.warnings
        variable = await db_session.scalar(select(Variable).where(Variable.name == "CX_LEGACY"))
        assert variable is not None
        # The test-session hook defaults unset org_id to the default org,
        # mirroring the pre-tenancy behavior of ambient-org imports.
        assert variable.org_id == default_org.id
