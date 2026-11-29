# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Per-organization identity for inventory provider configs.

``(provider_type, name)`` is unique per organization, not globally, so two
tenants can configure a provider under the same name. The string primary key
embeds the org for non-default orgs while the default org keeps the
pre-tenancy ``{provider_type}:{name}`` form so existing ids and provenance
references stay stable.
"""

from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from apps.api.models import InventoryProviderConfig
from apps.api.services.inventory.registry import derive_provider_id
from apps.api.tenancy import DEFAULT_ORG_ID


class TestDeriveProviderId:
    def test_local_is_always_local(self):
        assert derive_provider_id("local", "whatever") == "local"
        assert derive_provider_id("local", "whatever", uuid4()) == "local"

    def test_default_org_keeps_legacy_form(self):
        assert derive_provider_id("netbox", "prod") == "netbox:prod"
        assert derive_provider_id("netbox", "prod", DEFAULT_ORG_ID) == "netbox:prod"

    def test_non_default_org_embeds_org_id(self):
        org = uuid4()
        assert derive_provider_id("netbox", "prod", org) == f"netbox:prod:{org}"

    def test_two_orgs_never_collide(self):
        org_a, org_b = uuid4(), uuid4()
        ids = {
            derive_provider_id("netbox", "prod", org_a),
            derive_provider_id("netbox", "prod", org_b),
            derive_provider_id("netbox", "prod", DEFAULT_ORG_ID),
        }
        assert len(ids) == 3


class TestPerOrgUniqueness:
    @pytest.mark.asyncio
    async def test_same_type_and_name_allowed_across_orgs(
        self, db_session, default_org, second_org
    ):
        for org in (default_org, second_org):
            db_session.add(
                InventoryProviderConfig(
                    id=derive_provider_id("netbox", "shared", org.id),
                    provider_type="netbox",
                    name="shared",
                    org_id=org.id,
                    config={},
                )
            )
        await db_session.commit()

        rows = await db_session.run_sync(
            lambda s: s.query(InventoryProviderConfig).filter_by(name="shared").all()
        )
        assert {r.org_id for r in rows} == {default_org.id, second_org.id}

    @pytest.mark.asyncio
    async def test_duplicate_within_one_org_conflicts(self, db_session, second_org):
        db_session.add(
            InventoryProviderConfig(
                id=derive_provider_id("netbox", "dup", second_org.id),
                provider_type="netbox",
                name="dup",
                org_id=second_org.id,
                config={},
            )
        )
        await db_session.commit()

        db_session.add(
            InventoryProviderConfig(
                # A second insert must collide on (org_id, provider_type, name)
                # even if it somehow carried a distinct id.
                id=f"netbox:dup:{uuid4()}",
                provider_type="netbox",
                name="dup",
                org_id=second_org.id,
                config={},
            )
        )
        with pytest.raises(IntegrityError):
            await db_session.commit()
        await db_session.rollback()
