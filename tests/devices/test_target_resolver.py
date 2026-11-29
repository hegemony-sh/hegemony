# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for target resolver behavior."""

from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.models import Device
from apps.api.services.inventory.materialization import (
    _device_row_values,
    _site_row_values,
    materialize_device_descriptors,
)
from apps.api.services.inventory.provider import DeviceDescriptor, SiteRef
from apps.api.target_resolver import resolve_targets

# ==============================================================================
# Provider materialization integration tests
# ==============================================================================


class TestProviderMaterialization:
    """Tests that exercise provider-descriptor materialization end-to-end."""

    def test_postgresql_site_and_device_rows_include_active_org(self):
        org_id = uuid4()
        site = SiteRef(provider_id="netbox:local", external_id="site-1", name="Site 1")
        site_id = uuid4()
        descriptor = DeviceDescriptor(
            provider_id="netbox:local",
            external_id="router-1",
            name="router-1",
            mgmt_host="192.0.2.10",
            site=site,
        )

        assert _site_row_values(site, org_id=org_id)["org_id"] == org_id
        device_values = _device_row_values(
            descriptor, {(site.provider_id, site.external_id): site_id}, org_id=org_id
        )
        assert device_values["org_id"] == org_id
        assert device_values["site_id"] == site_id

    @pytest.mark.asyncio
    async def test_role_selector_yields_empty_payload(self, db_session):
        """Role selectors contribute nothing; devices come from related_targets."""
        result = await resolve_targets(
            [{"type": "role", "role": "primary"}],
        )
        assert result == {"ips": []}

    @pytest.mark.asyncio
    async def test_ip_selector_collects_addresses(self, db_session):
        """IP selectors yield a deduplicated address list."""
        result = await resolve_targets(
            [{"type": "ip", "addresses": ["192.0.2.10", "192.0.2.10", "2001:db8::1"]}],
        )
        assert result == {"ips": ["192.0.2.10", "2001:db8::1"]}

    @pytest.mark.asyncio
    async def test_ip_selector_rejects_non_list_addresses(self, db_session):
        """IP selector addresses must be a non-empty list, not a bare string."""
        with pytest.raises(ValueError, match="non-empty 'addresses' list"):
            await resolve_targets([{"type": "ip", "addresses": "192.0.2.10"}])

    @pytest.mark.asyncio
    async def test_ip_selector_rejects_invalid_address_values(self, db_session):
        """IP selector address values must be non-empty valid IP strings."""
        with pytest.raises(ValueError, match="Invalid IP address"):
            await resolve_targets([{"type": "ip", "addresses": ["not-an-ip"]}])

        with pytest.raises(ValueError, match="non-empty strings"):
            await resolve_targets([{"type": "ip", "addresses": [""]}])

    @pytest.mark.asyncio
    async def test_unsupported_selector_raises(self, db_session):
        with pytest.raises(ValueError, match="Unsupported target selector type"):
            await resolve_targets([{"type": "tags", "match": {"role": "core"}}])

    @pytest.mark.asyncio
    async def test_materialize_external_descriptor_preserves_access_config(self, db_session):
        """Provider-query materialization carries safe access refs to worker payloads."""
        access_config = {
            "ssh": {"username_ref": "{{ secret('vault://netbox/router1/username') }}"},
            "enable": {"password_ref": "{{ secret('vault://netbox/router1/enable') }}"},
        }
        result = await materialize_device_descriptors(
            [
                DeviceDescriptor(
                    provider_id="netbox:local",
                    external_id="router-1",
                    name="router-1",
                    mgmt_host="192.0.2.10",
                    platform="cisco-ios",
                    access_config=access_config,
                )
            ],
            db_session,
            selector_type="provider_sync",
            selector_index=0,
        )

        assert len(result.device_ids) == 1
        assert result.resolved_targets[0]["provider_id"] == "netbox:local"
        materialized = (
            await db_session.execute(
                select(Device).where(
                    Device.provider_id == "netbox:local",
                    Device.external_id == "router-1",
                )
            )
        ).scalar_one()
        assert materialized.platform == "cisco-ios"
        assert materialized.access_config == access_config

    @pytest.mark.asyncio
    async def test_resync_refreshes_provider_access_config(self, db_session):
        """Provider access-config changes reach already-synced devices.

        The provider owns credentials for provider-backed devices. A resync must
        therefore replace stale scopes as well as add new ones, so rotating an
        SSH reference and introducing a bastion hop take effect together.
        """
        first = {"ssh": {"username_ref": "{{ secret('vault://x/u') }}"}}
        await materialize_device_descriptors(
            [
                DeviceDescriptor(
                    provider_id="git:local",
                    external_id="lab-router",
                    name="lab-router",
                    mgmt_host="172.20.30.41",
                    platform="cisco-ios",
                    access_config=first,
                )
            ],
            db_session,
            selector_type="provider_sync",
        )

        second = {
            # The SSH ref rotates at the same time as a bastion scope is added.
            "ssh": {"username_ref": "{{ secret('vault://x/CHANGED') }}"},
            "jump_host": {
                "host": "dind",
                "port": 2222,
                "username_ref": "{{ secret('vault://x/ju') }}",
                "password_ref": "{{ secret('vault://x/jp') }}",
            },
        }
        await materialize_device_descriptors(
            [
                DeviceDescriptor(
                    provider_id="git:local",
                    external_id="lab-router",
                    name="lab-router",
                    mgmt_host="172.20.30.41",
                    platform="cisco-ios",
                    access_config=second,
                )
            ],
            db_session,
            selector_type="provider_sync",
        )

        materialized = (
            await db_session.execute(
                select(Device).where(
                    Device.provider_id == "git:local",
                    Device.external_id == "lab-router",
                )
            )
        ).scalar_one()
        # Both the added scope and the provider-owned credential rotation land.
        assert materialized.access_config["jump_host"]["host"] == "dind"
        assert materialized.access_config["jump_host"]["port"] == 2222
        assert materialized.access_config["ssh"] == second["ssh"]

    @pytest.mark.asyncio
    async def test_provider_query_materialization_refreshes_platform_and_tags(self, db_session):
        """Provider resyncs should refresh fields used by later selectors.

        The provider's own tags live in ``tags``; ``tags_local`` is the
        operator-owned overlay beside them, which a sync never writes. Device
        search matches on either, so refreshing ``tags`` is what keeps a
        selector seeing the current value.
        """
        await materialize_device_descriptors(
            [
                DeviceDescriptor(
                    provider_id="netbox:local",
                    external_id="router-refresh",
                    name="router-refresh",
                    mgmt_host="192.0.2.10",
                    platform="cisco-ios",
                    tags={"role": "old"},
                )
            ],
            db_session,
            selector_type="provider_sync",
            selector_index=0,
        )

        await materialize_device_descriptors(
            [
                DeviceDescriptor(
                    provider_id="netbox:local",
                    external_id="router-refresh",
                    name="router-refresh",
                    mgmt_host="192.0.2.10",
                    platform="junos",
                    tags={"role": "new"},
                )
            ],
            db_session,
            selector_type="provider_sync",
            selector_index=0,
        )

        materialized = (
            await db_session.execute(
                select(Device).where(
                    Device.provider_id == "netbox:local",
                    Device.external_id == "router-refresh",
                )
            )
        ).scalar_one()
        assert materialized.platform == "junos"
        assert materialized.tags == {"role": "new"}
        assert materialized.tags_local == {}
