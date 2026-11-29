# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Storing what a configured provider says its own instance serves.

The registry holds the object types a provider *type* offers. These belong to one
instance, and the gap between the two is the point: a NetBox with plugins installed
serves models its plugin never knew about, and only that instance can say so.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import (
    InventoryDiscoveredObjectType,
    InventoryObject,
    InventoryProviderConfig,
    InventorySyncWatermark,
)
from apps.api.services.inventory.discovery import (
    ProviderDoesNotDiscoverError,
    available_object_types,
    discover_provider_object_types,
    discovered_object_types,
    mapping_from_json,
    mapping_to_json,
    spec_from_json,
    spec_to_json,
)
from hegemony_inventory_sdk import (
    DiscoveryResult,
    InventoryProvider,
    ObjectFieldMapping,
    ObjectTypeRelationshipSpec,
    ObjectTypeSpec,
    ObjectTypeUIHints,
    ProviderCallContext,
    RelationshipMapping,
)
from tests.inventory_fakes import (
    registered_discovering_provider_type,
    registered_object_type,
    registered_object_type_provider_type,
)
from tests.tenancy_helpers import DEFAULT_ORG_CTX

PROVIDER = "discoverer:primary"


def _spec(object_type: str = "netbox_dns.records") -> ObjectTypeSpec:
    return ObjectTypeSpec(
        id=object_type,
        display_name="DNS Record",
        plural="DNS Records",
        description="Records served by a NetBox plugin nothing shipped knows about.",
        group="Netbox Dns",
        field_schema={"type": "object", "properties": {"name": {"type": "string"}}},
        query_schema={
            "type": "object",
            "properties": {
                "tenant": {"type": "string"},
                "status": {"type": "string", "enum": ["active", "offline"]},
            },
        },
        identity_keys=("id",),
        relationships=(
            ObjectTypeRelationshipSpec(rel="zone", target_object_type="netbox_dns.zones"),
        ),
        ui=ObjectTypeUIHints(icon="globe", columns=("name",), search_fields=("name",)),
    )


def _mapping(object_type: str = "netbox_dns.records") -> ObjectFieldMapping:
    return ObjectFieldMapping(
        object_type=object_type,
        identity="id",
        name_field="name",
        field_map={"name": "name"},
        display_name_field="display",
        relationships=(
            RelationshipMapping(
                rel="zone", target_object_type="netbox_dns.zones", source="zone.id"
            ),
        ),
    )


def _result(*object_types: str) -> DiscoveryResult:
    types = object_types or ("netbox_dns.records",)
    return DiscoveryResult(
        source_version="4.3.0",
        object_types=tuple(_spec(name) for name in types),
        mappings={name: _mapping(name) for name in types},
    )


def _config(provider_id: str = PROVIDER, name: str = "primary") -> InventoryProviderConfig:
    return InventoryProviderConfig(
        id=provider_id,
        provider_type="discoverer",
        name=name,
        enabled=True,
        config={"url": "https://netbox.example", "token_ref": "{{ env('NETBOX_TOKEN') }}"},
        config_version=1,
    )


# ── Serialization ─────────────────────────────────────────────────────────────


def test_a_spec_survives_the_round_trip_through_storage() -> None:
    """A stored spec is what the platform renders with, so losing a field renders wrong.

    Written out field by field rather than by ``asdict`` for exactly this reason: a new
    SDK field has to be added here deliberately, instead of silently vanishing.
    """
    assert spec_from_json(spec_to_json(_spec())) == _spec()


def test_a_mapping_survives_the_round_trip_through_storage() -> None:
    """A stored mapping is what the provider is handed back to read a family with."""
    assert mapping_from_json(mapping_to_json(_mapping())) == _mapping()


@pytest.mark.asyncio
async def test_provider_type_manifest_contains_only_its_registered_types(
    db_session: AsyncSession,
) -> None:
    """A create form has no instance and must not borrow another provider's schema."""
    with (
        registered_object_type("alpha.widgets"),
        registered_object_type("beta.widgets"),
        registered_object_type("device"),
        registered_object_type("site"),
        registered_object_type_provider_type("alpha", "alpha.widgets"),
    ):
        specs = await available_object_types(db_session, org=DEFAULT_ORG_CTX, provider_type="alpha")

    assert [spec.id for spec in specs] == ["alpha.widgets", "device", "site"]


# ── Discovery ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_discovery_stores_both_halves_of_the_answer(db_session: AsyncSession) -> None:
    """A spec without its mapping is an object type nothing could fetch."""
    db_session.add(_config())
    await db_session.commit()

    with registered_discovering_provider_type("discoverer", _result()):
        outcome = await discover_provider_object_types(db_session, provider_id=PROVIDER)
        await db_session.commit()

    assert outcome.added == ("netbox_dns.records",)
    assert outcome.source_version == "4.3.0"
    stored = await discovered_object_types(db_session, provider_id=PROVIDER)
    spec, mapping = stored["netbox_dns.records"]
    assert spec == _spec()
    assert mapping == _mapping()


@pytest.mark.asyncio
async def test_provider_manifest_uses_only_that_instances_query_schema(
    db_session: AsyncSession,
) -> None:
    """The editor for provider A must not offer a filter discovered only on provider B."""
    other = "discoverer:secondary"
    db_session.add_all([_config(), _config(other, "secondary")])
    await db_session.commit()

    def result_with_filter(name: str) -> DiscoveryResult:
        spec = replace(
            _spec(),
            query_schema={"type": "object", "properties": {name: {"type": "string"}}},
        )
        return DiscoveryResult(
            source_version="4.3.0",
            object_types=(spec,),
            mappings={spec.id: _mapping()},
        )

    with registered_discovering_provider_type("discoverer", result_with_filter("alpha")):
        await discover_provider_object_types(db_session, provider_id=PROVIDER)
        await db_session.commit()
    with registered_discovering_provider_type("discoverer", result_with_filter("beta")):
        await discover_provider_object_types(db_session, provider_id=other)
        await db_session.commit()

    provider_specs = {
        spec.id: spec
        for spec in await available_object_types(
            db_session, org=DEFAULT_ORG_CTX, provider_id=PROVIDER
        )
    }
    union_specs = {
        spec.id: spec for spec in await available_object_types(db_session, org=DEFAULT_ORG_CTX)
    }

    assert set(provider_specs[_spec().id].query_schema["properties"]) == {"alpha"}
    assert set(union_specs[_spec().id].query_schema["properties"]) == {"alpha", "beta"}


@pytest.mark.asyncio
async def test_rediscovery_forgets_a_family_the_instance_stopped_serving(
    db_session: AsyncSession,
) -> None:
    """The stored set describes one instance at one moment, so it replaces rather than merges.

    Merging would leave an object type an upgrade removed selectable forever, and
    selecting it is how a sync comes to return nothing at all.
    """
    db_session.add(_config())
    await db_session.commit()

    with registered_discovering_provider_type("discoverer", _result("a.ones", "b.twos")):
        await discover_provider_object_types(db_session, provider_id=PROVIDER)
        await db_session.commit()
    assert set(await discovered_object_types(db_session, provider_id=PROVIDER)) == {
        "a.ones",
        "b.twos",
    }

    with registered_discovering_provider_type("discoverer", _result("a.ones")):
        outcome = await discover_provider_object_types(db_session, provider_id=PROVIDER)
        await db_session.commit()

    assert outcome.updated == ()
    assert outcome.unchanged == ("a.ones",)
    assert outcome.removed == ("b.twos",)
    assert set(await discovered_object_types(db_session, provider_id=PROVIDER)) == {"a.ones"}


@pytest.mark.asyncio
async def test_a_provider_that_cannot_describe_itself_is_not_asked(
    db_session: AsyncSession,
) -> None:
    """Discovery is opt-in, and a source of truth with a fixed shape opts out."""
    db_session.add(_config())
    await db_session.commit()

    with registered_discovering_provider_type("discoverer", _result(), discovers=False):
        with pytest.raises(ProviderDoesNotDiscoverError):
            await discover_provider_object_types(db_session, provider_id=PROVIDER)


@pytest.mark.asyncio
async def test_an_unusable_object_type_id_is_refused_before_anything_is_stored(
    db_session: AsyncSession,
) -> None:
    """An id is addressed in URLs, stored in configs and written into flow definitions.

    One the rest of the platform cannot round-trip is worse stored than missing, so the
    whole result is refused rather than partly applied.
    """
    db_session.add(_config())
    await db_session.commit()

    with pytest.raises(ValueError, match="object type id"):
        _spec(" leading.space")

    assert (await db_session.execute(select(InventoryDiscoveredObjectType))).first() is None


@pytest.mark.asyncio
async def test_a_discovered_family_syncs_with_the_mapping_the_instance_returned(
    db_session: AsyncSession,
) -> None:
    """The payoff: a family no catalogue names is read, mapped and stored.

    ``supported_resources`` is a property of the provider *type* and identical for every
    instance of it, so a discovered family is not in it and would never be reached. It is
    unioned in here, and the mapping the instance returned travels back on the call
    context -- the only route there is, because the provider is built fresh for the call
    and the family is absent from the catalogue it shipped.
    """
    from apps.api.services.inventory.sync import _sync_generic_object_types
    from hegemony_inventory_sdk import ObjectDescriptor

    seen: list[ProviderCallContext] = []

    class _Provider:
        id = PROVIDER
        provider_type = "discoverer"
        supported_resources = frozenset({"device", "site"})

        async def list_objects(
            self, object_type: str, query: object = None, **kwargs: object
        ) -> list[ObjectDescriptor]:
            context = kwargs["context"]
            assert isinstance(context, ProviderCallContext)
            seen.append(context)
            return [
                ObjectDescriptor(
                    provider_id=PROVIDER,
                    object_type=object_type,
                    external_id="12",
                    name="www",
                    attributes={"zone": "example.com"},
                )
            ]

    mapping = ObjectFieldMapping(
        object_type="netbox_dns.records",
        identity="id",
        name_field="name",
        source={"endpoint": "/api/plugins/netbox-dns/records/"},
    )
    outcome = await _sync_generic_object_types(
        _Provider(),  # type: ignore[arg-type]
        db_session,
        provider_id=PROVIDER,
        config_version=1,
        seen_at=datetime.now(UTC),
        query_hash="",
        discovered={"netbox_dns.records": mapping},
        query_schemas={"netbox_dns.records": _spec().query_schema},
    )

    assert outcome.added == 1
    assert not outcome.failures
    (context,) = seen
    assert context.operation == "auto_sync_objects:netbox_dns.records"
    assert context.object_mapping is not None
    assert context.object_mapping.source == {"endpoint": "/api/plugins/netbox-dns/records/"}
    assert context.object_query_schema == _spec().query_schema

    stored = (
        (await db_session.execute(select(InventoryObject.object_type, InventoryObject.name)))
        .tuples()
        .all()
    )
    assert stored == [("netbox_dns.records", "www")]


@pytest.mark.asyncio
async def test_a_catalogue_family_is_read_with_its_instance_half_too(
    db_session: AsyncSession,
) -> None:
    """A family the provider already declares still gets what only the instance knows.

    The two halves answer different questions. The plugin says how a family is reached
    and what key its rows are stored under; the instance says which custom fields are
    defined on it and what its release added. The platform publishes the union of both
    as the object type, so withholding the instance's half here would advertise columns
    no read could ever fill.

    Which half wins a disagreement is deliberately not decided here -- it is the
    provider's, because the plugin is what a provider upgrade updates and the stored
    answer is what a discovery that ran once left behind.
    """
    from apps.api.services.inventory.sync import _sync_generic_object_types
    from hegemony_inventory_sdk import ObjectDescriptor

    seen: list[ProviderCallContext] = []

    class _Provider:
        id = PROVIDER
        provider_type = "discoverer"
        supported_resources = frozenset({"device", "site", "vlan"})

        async def list_objects(
            self, object_type: str, query: object = None, **kwargs: object
        ) -> list[ObjectDescriptor]:
            context = kwargs["context"]
            assert isinstance(context, ProviderCallContext)
            seen.append(context)
            return []

    await _sync_generic_object_types(
        _Provider(),  # type: ignore[arg-type]
        db_session,
        provider_id=PROVIDER,
        config_version=1,
        seen_at=datetime.now(UTC),
        query_hash="",
        discovered={"vlan": _mapping("vlan")},
    )

    (context,) = seen
    assert context.operation == "auto_sync_objects:vlan"
    assert context.object_mapping is not None
    assert context.object_mapping.object_type == "vlan"


@pytest.mark.asyncio
async def test_a_type_that_stopped_being_served_leaves_the_selection_too(
    db_session: AsyncSession,
) -> None:
    """A stored selection must never name something the provider no longer offers.

    A selection is validated against what the provider serves, so a type left in it
    after its discovery row is deleted becomes a stored value that fails its own
    validation. Nothing notices until the next unrelated edit of this provider -- a
    changed interval, a rotated token -- resubmits the selection untouched and is
    rejected for naming a type nobody serves, with nothing on the form to explain it.

    ``next_sync_at`` is cleared for the same reason the update route clears it: rows of
    a type that is gone should be stale-marked at the next tick rather than staying
    active until the interval elapses.
    """
    config = _config()
    config.object_types = ["netbox_dns.records", "netbox_dns.zones"]
    db_session.add(config)
    await db_session.commit()

    # The instance serves both, and the operator has ticked both.
    with registered_discovering_provider_type(
        "discoverer", _result("netbox_dns.records", "netbox_dns.zones")
    ):
        await discover_provider_object_types(db_session, provider_id=PROVIDER)
    await db_session.commit()
    await db_session.refresh(config)
    assert config.object_types == ["netbox_dns.records", "netbox_dns.zones"]
    config.next_sync_at = datetime.now(UTC) + timedelta(hours=1)
    await db_session.commit()

    # The plugin providing zones is uninstalled, and the instance stops serving them.
    with registered_discovering_provider_type("discoverer", _result("netbox_dns.records")):
        outcome = await discover_provider_object_types(db_session, provider_id=PROVIDER)
    await db_session.commit()

    assert outcome.removed == ("netbox_dns.zones",)
    await db_session.refresh(config)
    assert config.object_types == ["netbox_dns.records"]
    assert config.next_sync_at is None


@pytest.mark.asyncio
async def test_rediscovery_only_forgets_watermarks_for_updated_mappings(
    db_session: AsyncSession,
) -> None:
    config = _config()
    db_session.add(config)
    await db_session.commit()

    with registered_discovering_provider_type("discoverer", _result("netbox_dns.records")):
        await discover_provider_object_types(db_session, provider_id=PROVIDER)
    await db_session.commit()

    now = datetime.now(UTC)
    db_session.add(
        InventorySyncWatermark(
            provider_config_id=PROVIDER,
            object_type="netbox_dns.records",
            marker="2026-09-16T00:00:00Z",
            updated_at=now,
            full_sync_at=now,
        )
    )
    await db_session.commit()

    with registered_discovering_provider_type("discoverer", _result("netbox_dns.records")):
        outcome = await discover_provider_object_types(db_session, provider_id=PROVIDER)

    rows = (await db_session.execute(select(InventorySyncWatermark))).scalars().all()
    assert outcome.unchanged == ("netbox_dns.records",)
    assert [row.marker for row in rows] == ["2026-09-16T00:00:00Z"]

    changed = replace(
        _result("netbox_dns.records"),
        mappings={"netbox_dns.records": replace(_mapping(), field_map={"name": "display"})},
    )
    with registered_discovering_provider_type("discoverer", changed):
        outcome = await discover_provider_object_types(db_session, provider_id=PROVIDER)

    assert outcome.updated == ("netbox_dns.records",)
    assert (await db_session.execute(select(InventorySyncWatermark))).scalars().all() == []


@pytest.mark.asyncio
async def test_a_binding_survives_storage_and_is_what_switches_projection_on(
    db_session: AsyncSession,
) -> None:
    """The binding is what tells a sync to stop asking for devices and sites separately.

    It has to round-trip through storage intact, because the provider is built fresh for
    every operation and the instance is only asked to describe itself on request -- the
    stored row is the whole of what a later sync knows.
    """
    from apps.api.services.inventory.discovery import provider_bindings
    from hegemony_inventory_sdk import ProjectionBinding

    db_session.add(_config())
    await db_session.commit()

    result = DiscoveryResult(
        source_version="4.3.0",
        object_types=(_spec("device"), _spec("site"), _spec("region")),
        mappings={name: _mapping(name) for name in ("device", "site", "region")},
        bindings=(
            ProjectionBinding(
                target="device",
                object_type="device",
                hostname="primary_ip4",
                device_hostname="name",
                site_edge="site",
                maintenance_state_map={"offline": "disabled"},
                default_access_config={"ssh": {"username_ref": "{{ secret('vault://shared') }}"}},
                descriptive={"asset_tag": "asset_tag"},
                tag_list="tags",
                tag_prefix="tag:",
            ),
            ProjectionBinding(
                target="site",
                object_type="site",
                parent_edge="region",
                location="physical_address",
                tags={"region": "region_slug"},
                descriptive={"slug": "slug"},
            ),
            ProjectionBinding(
                target="site",
                object_type="region",
                parent_edge="parent",
                external_id_prefix="region:",
            ),
        ),
    )
    with registered_discovering_provider_type("discoverer", result):
        await discover_provider_object_types(db_session, provider_id=PROVIDER)

    stored = {
        binding.object_type: binding
        for binding in await provider_bindings(db_session, provider_id=PROVIDER)
    }
    assert set(stored) == {"device", "site", "region"}
    assert stored["device"].hostname == "primary_ip4"
    assert stored["device"].device_hostname == "name"
    assert stored["device"].site_edge == "site"
    assert stored["device"].maintenance_state_map == {"offline": "disabled"}
    assert stored["device"].default_access_config["ssh"]["username_ref"] == (
        "{{ secret('vault://shared') }}"
    )
    assert stored["device"].descriptive == {"asset_tag": "asset_tag"}
    # The tag list survives too: a field that does not round-trip is a binding that
    # works on the pass that discovered it and silently stops on every sync after.
    assert (stored["device"].tag_list, stored["device"].tag_prefix) == ("tags", "tag:")
    assert stored["region"].external_id_prefix == "region:"
    assert stored["site"].parent_edge == "region"
    assert stored["site"].location == "physical_address"
    assert stored["site"].tags == {"region": "region_slug"}
    assert stored["site"].descriptive == {"slug": "slug"}


@pytest.mark.asyncio
async def test_a_family_with_no_binding_is_stored_and_nothing_more(
    db_session: AsyncSession,
) -> None:
    """Almost every family. A binding is the exception, not the shape of a row."""
    from apps.api.services.inventory.discovery import provider_bindings

    db_session.add(_config())
    await db_session.commit()

    with registered_discovering_provider_type("discoverer", _result()):
        await discover_provider_object_types(db_session, provider_id=PROVIDER)

    assert await provider_bindings(db_session, provider_id=PROVIDER) == []


@pytest.mark.asyncio
async def test_an_automatic_discovery_never_plans_and_an_explicit_one_does(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan is for the operator who asked; an adoption nobody asked for discards it.

    Every sync and every provider page read may adopt a refreshed shared schema, and
    each used to compute a plan under the provider row lock -- every stored row of every
    bound family loaded and validated -- for an answer thrown away on return.
    """
    from apps.api.services.inventory import discovery as discovery_mod
    from apps.api.services.inventory.projection import ProjectionPlan, ProjectionPlanEntry
    from hegemony_inventory_sdk import ProjectionBinding

    db_session.add(_config())
    await db_session.commit()
    planned: list[str] = []
    entry = ProjectionPlanEntry(
        object_type="device",
        target="device",
        external_id_prefix="",
        source_objects=0,
        projects=0,
        skipped=0,
    )

    async def plan(db: AsyncSession, *, provider_id: str, bindings: object) -> ProjectionPlan:
        planned.append(provider_id)
        return ProjectionPlan(entries=(entry,))

    monkeypatch.setattr(discovery_mod, "plan_bound_families", plan)
    result = DiscoveryResult(
        source_version="4.3.0",
        object_types=(_spec("device"),),
        mappings={"device": _mapping("device")},
        bindings=(
            ProjectionBinding(target="device", object_type="device", hostname="primary_ip4"),
        ),
    )
    with registered_discovering_provider_type("discoverer", result):
        automatic = await discover_provider_object_types(
            db_session, provider_id=PROVIDER, automatic=True
        )
        assert planned == []
        assert automatic.projection_plan == ProjectionPlan()

        explicit = await discover_provider_object_types(db_session, provider_id=PROVIDER)

    assert planned == [PROVIDER]
    assert explicit.projection_plan.entries == (entry,)


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["extras.object_types", "core.object_types"])
@pytest.mark.parametrize("explicit_selection", [True, False])
async def test_discovery_replaces_catalogue_availability_and_reports_removed_selection(
    db_session: AsyncSession,
    family: str,
    explicit_selection: bool,
) -> None:
    """Old and new NetBox endpoints follow the instance, not the bundled catalogue."""
    from apps.api.services.inventory.discovery import (
        object_types_by_provider,
        object_types_for_provider,
    )

    config = _config()
    config.object_types = ["extras.object_types"] if explicit_selection else None
    old = InventoryObject(
        provider_id=PROVIDER,
        object_type="extras.object_types",
        external_id="old",
        name="old",
        sync_status="active",
    )
    db_session.add(old)
    db_session.add(config)
    await db_session.commit()
    with (
        registered_object_type("extras.object_types"),
        registered_discovering_provider_type(
            "discoverer",
            _result(family),
            resources=["extras.object_types"],
        ),
    ):
        assert "extras.object_types" in await object_types_for_provider(
            db_session, provider_id=PROVIDER
        )
        outcome = await discover_provider_object_types(db_session, provider_id=PROVIDER)
        await db_session.commit()
        expected = {"device", "site", family}
        assert await object_types_for_provider(db_session, provider_id=PROVIDER) == expected
        assert set((await object_types_by_provider(db_session, [PROVIDER]))[PROVIDER]) == expected
        manifest = await available_object_types(
            db_session, org=DEFAULT_ORG_CTX, provider_id=PROVIDER
        )
        assert {spec.id for spec in manifest} - {"device", "site"} == {family}
        await db_session.refresh(config)
        if family == "core.object_types":
            assert outcome.removed == ("extras.object_types",)
            assert config.object_types == ([] if explicit_selection else None)
            await db_session.refresh(old)
            assert old.sync_status == "stale"
            assert config.config_version == 2
        else:
            assert not outcome.removed
            assert config.object_types == ([family] if explicit_selection else None)
        again = await discover_provider_object_types(db_session, provider_id=PROVIDER)
        assert not again.removed


@pytest.mark.asyncio
async def test_empty_success_does_not_restore_catalogue_but_failure_keeps_previous_discovery(
    db_session: AsyncSession,
) -> None:
    """An empty complete answer differs from no answer or a failed request."""
    from apps.api.services.inventory.discovery import object_types_for_provider
    from hegemony_inventory_sdk import Capability

    db_session.add(_config())
    await db_session.commit()
    with registered_discovering_provider_type(
        "discoverer", DiscoveryResult(), resources=["extras.object_types"]
    ):
        await discover_provider_object_types(db_session, provider_id=PROVIDER)
        await db_session.commit()
        assert await object_types_for_provider(db_session, provider_id=PROVIDER) == {
            "device",
            "site",
        }

        class FailedDiscovery:
            capabilities = {Capability.DISCOVER}

            async def discover(self, *, context: ProviderCallContext) -> DiscoveryResult:
                """Simulate a failed schema request without publishing a replacement."""
                raise RuntimeError("schema unavailable")

        with pytest.raises(RuntimeError, match="schema unavailable"):
            await discover_provider_object_types(
                db_session,
                provider_id=PROVIDER,
                provider=cast(InventoryProvider, FailedDiscovery()),
            )
        await db_session.rollback()
        assert await object_types_for_provider(db_session, provider_id=PROVIDER) == {
            "device",
            "site",
        }


@pytest.mark.asyncio
async def test_first_empty_discovery_fences_an_inflight_catalogue_sync(
    db_session: AsyncSession,
) -> None:
    """A response captured before empty discovery must not commit obsolete objects."""
    from apps.api.services.inventory.sync import SyncSupersededError, _sync_generic_object_types
    from hegemony_inventory_sdk import ObjectDescriptor

    config = _config()
    config.sync_claim_token = "inflight-sync"
    db_session.add(config)
    await db_session.commit()
    captured_version = config.config_version
    captured_scope = {"extras.object_types"}

    class InflightProvider:
        supported_resources = frozenset(captured_scope)

        async def list_objects(
            self, object_type: str, *, context: ProviderCallContext
        ) -> list[ObjectDescriptor]:
            """Complete discovery while the old sync is waiting for its source response."""
            with registered_discovering_provider_type(
                "discoverer", DiscoveryResult(), resources=list(captured_scope)
            ):
                outcome = await discover_provider_object_types(db_session, provider_id=PROVIDER)
                await db_session.commit()
            assert not (outcome.added or outcome.updated or outcome.removed)
            return [
                ObjectDescriptor(
                    provider_id=PROVIDER, object_type=object_type, external_id="late", name="late"
                )
            ]

    with pytest.raises(SyncSupersededError):
        await _sync_generic_object_types(
            cast(InventoryProvider, InflightProvider()),
            db_session,
            provider_id=PROVIDER,
            config_version=captured_version,
            seen_at=datetime.now(UTC),
            query_hash="",
            available_types=captured_scope,
            claim_token="inflight-sync",
        )
    await db_session.rollback()
    assert not (await db_session.execute(select(InventoryObject))).scalars().all()
    await db_session.refresh(config)
    assert config.config_version == captured_version + 1
    assert config.discovery_checked_at is not None

    # The empty result is now established; repeating it changes no read semantics.
    with registered_discovering_provider_type(
        "discoverer", DiscoveryResult(), resources=list(captured_scope)
    ):
        await discover_provider_object_types(db_session, provider_id=PROVIDER)
        await db_session.commit()
    await db_session.refresh(config)
    assert config.config_version == captured_version + 1
