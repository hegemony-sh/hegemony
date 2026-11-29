# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Real Git YAML → discovery → sync → inventory API → resolved flow inputs."""

from contextlib import asynccontextmanager
from typing import cast
from uuid import uuid4

import pytest
import yaml
from sqlalchemy import select

from apps.api.models import Device, InventoryObject, InventoryProviderConfig, Site
from apps.api.schemas import InterfaceGraph
from apps.api.services.flow_interface.base import RequestContext, resolve_option_filters
from apps.api.services.flow_interface.compiler import compile_interface_graph
from apps.api.services.flow_interface.option_sources.inventory import InventoryObjectsOptionSource
from apps.api.services.flow_interface.registry import get_registry
from apps.api.services.flow_interface.resolver import resolve_contract_inputs
from apps.api.services.inventory import registry as registry_mod
from apps.api.services.inventory.discovery import available_object_types
from apps.api.services.inventory.sync import run_provider_sync
from hegemony_inventory_sdk import GitWorkdir, PlatformServices
from tests.inventory_fakes import FakeGitFetcher, FakePlatformServices
from tests.tenancy_helpers import DEFAULT_ORG_CTX

# Git is optional in the core installation. The plugin-enabled integration job
# installs its wheel/source; the rest of core's tests need no Git dependency.
git_plugin = pytest.importorskip("hegemony_inventory_git")


def write(root, relative, value):
    path = root / "inventory" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(value))


def setup_repo(root):
    for kind, attributes in (
        ("example.scope", {"region": {"type": "string"}}),
        (
            "example.service",
            {"scope": {"type": "string"}, "port": {"type": "integer"}, "owner": {"type": "string"}},
        ),
    ):
        write(
            root,
            f"object-types/{kind}.yaml",
            {
                "schema_version": 1,
                "kind": "object_type",
                "id": kind,
                "display_name": kind,
                "field_schema": {"type": "object", "properties": attributes},
                "filters": list(attributes),
                "ui": {"columns": list(attributes), "search_fields": list(attributes)},
            },
        )
    write(
        root,
        "objects/example.scope/east.yaml",
        {
            "schema_version": 1,
            "kind": "object",
            "object_type": "example.scope",
            "external_id": "east",
            "name": "East",
            "attributes": {"region": "eu"},
        },
    )
    write_service(root)


def write_service(root, *, port=443, scope="east"):
    write(
        root,
        "objects/example.service/portal.yaml",
        {
            "schema_version": 1,
            "kind": "object",
            "object_type": "example.service",
            "external_id": "portal",
            "name": "Portal",
            "attributes": {"scope": scope, "port": port, "owner": "operations"},
        },
    )


class Fetcher(FakeGitFetcher):
    def __init__(self, root):
        super().__init__(path=str(root))
        self.root = root

    async def get_workdir(self, **kwargs):
        return GitWorkdir(path=str(self.root), head_sha="a" * 40)

    @asynccontextmanager
    async def locked_workdir(self, **kwargs):
        yield await self.get_workdir(**kwargs)


@pytest.fixture
def git_inventory(tmp_path, monkeypatch):
    setup_repo(tmp_path)
    registry_mod.ensure_provider_modules_loaded()
    previous = registry_mod._PROVIDER_TYPES.get("git")
    registry_mod._PROVIDER_TYPES.pop("git", None)
    git_plugin.register(registry_mod.PluginRegistry())
    # Use the real provider factory/registry; only external checkout services are fake.
    GitInventoryProvider = pytest.importorskip(
        "hegemony_inventory_git.provider"
    ).GitInventoryProvider

    original = GitInventoryProvider.__init__

    def init(self, *, provider_id, config, services):
        original(
            self,
            provider_id=provider_id,
            config=config,
            services=cast(PlatformServices, FakePlatformServices(git=Fetcher(tmp_path))),
        )

    monkeypatch.setattr(GitInventoryProvider, "__init__", init)
    yield tmp_path
    if previous is None:
        registry_mod._PROVIDER_TYPES.pop("git", None)
    else:
        registry_mod._PROVIDER_TYPES["git"] = previous


async def config(db, name="generic", selected=None):
    row = InventoryProviderConfig(
        id=f"git:{name}",
        provider_type="git",
        name=name,
        enabled=True,
        config={"git_repo_id": str(uuid4()), "path": "inventory"},
        config_version=1,
        object_types=selected,
    )
    db.add(row)
    await db.commit()
    return row.id


def graph():
    nodes = [
        {
            "id": "section",
            "kind": "section",
            "position_x": 0,
            "position_y": 0,
            "data": {"label": "Service selection"},
        }
    ]
    for key, kind, value in (
        ("scope", "example.scope", "external_id"),
        ("port", "example.service", "attr.port"),
    ):
        nodes.append(
            {
                "id": key,
                "kind": "field",
                "parent_id": "section",
                "position_x": 0,
                "position_y": 10,
                "data": {
                    "label": key,
                    "field_id": key,
                    "field_type": "core.enum",
                    "config": {
                        "option_source": {
                            "kind": "inventory.objects",
                            "config": {"object_type": kind, "value_field": value},
                        }
                    },
                },
            }
        )
    return InterfaceGraph.model_validate(
        {
            "nodes": nodes,
            "edges": [
                {
                    "id": "cascade",
                    "source": "scope",
                    "target": "port",
                    "relations": [{"semantic_type": "options_filter", "value": "attr.scope"}],
                }
            ],
        }
    )


@pytest.mark.asyncio
async def test_yaml_to_inventory_and_cascading_flow_inputs(db_session, git_inventory):
    provider_id = await config(db_session)
    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    assert result.status == "ok", result
    rows = (await db_session.execute(select(InventoryObject))).scalars().all()
    assert {row.object_type for row in rows} == {"example.scope", "example.service"}
    assert not (await db_session.execute(select(Device))).scalars().all()
    assert not (await db_session.execute(select(Site))).scalars().all()
    specs = await available_object_types(db_session, org=DEFAULT_ORG_CTX, provider_id=provider_id)
    assert {spec.id for spec in specs} >= {"example.scope", "example.service"}
    service = next(spec for spec in specs if spec.id == "example.service")
    assert "port" in service.ui.columns
    assert service.field_schema["properties"]["port"]["type"] == "integer"
    from starlette.requests import Request

    from apps.api.routers.inventory import get_inventory_object, list_inventory_objects

    page = await list_inventory_objects(
        Request({"type": "http", "query_string": b""}),
        "example.service",
        DEFAULT_ORG_CTX,
        db=db_session,
        provider_id=[provider_id],
        q="operations",
    )
    assert page.total == 1
    detail = await get_inventory_object("example.service", page.items[0].id, db=db_session)
    assert detail.attributes["port"] == 443
    contract, problems = compile_interface_graph(graph(), get_registry())
    assert not [p for p in problems if p.severity.value == "error"]
    context = RequestContext(user_subject="tester", db=db_session, org_id=DEFAULT_ORG_CTX.org_id)
    assert contract.fields["port"].option_source is not None
    filters = resolve_option_filters(contract.fields["port"].option_source, {"scope": "east"})
    source = InventoryObjectsOptionSource()
    options = await source.fetch({**filters, "provider_id": provider_id}, "operations", 10, context)
    assert [option.value for option in options.options] == ["443"]
    resolved, errors, _ = await resolve_contract_inputs(
        contract, {"scope": "east", "port": "443"}, context, get_registry()
    )
    assert not errors
    assert resolved == {"scope": "east", "port": "443"}
    _, errors, _ = await resolve_contract_inputs(
        contract, {"scope": "west", "port": "443"}, context, get_registry()
    )
    assert errors
    assert not await source.contains("443", {**filters, "attr.scope": "west"}, context)


@pytest.mark.asyncio
async def test_updates_failures_removal_and_recovery(db_session, git_inventory):
    provider_id = await config(db_session)

    async def sync():
        return await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")

    assert (await sync()).status == "ok"
    row = (
        await db_session.execute(
            select(InventoryObject).where(InventoryObject.object_type == "example.service")
        )
    ).scalar_one()
    identity = row.id
    write_service(git_inventory, port=8443)
    assert (await sync()).status == "ok"
    await db_session.refresh(row)
    assert row.id == identity and row.attributes["port"] == 8443
    write_service(git_inventory, port="invalid")
    assert (await sync()).status != "ok"
    await db_session.refresh(row)
    assert row.sync_status == "active" and row.attributes["port"] == 8443
    (git_inventory / "inventory/objects/example.service/portal.yaml").unlink()
    assert (await sync()).status == "ok"
    await db_session.refresh(row)
    assert row.sync_status == "stale"
    write_service(git_inventory)
    assert (await sync()).status == "ok"
    await db_session.refresh(row)
    assert row.id == identity and row.sync_status == "active"


@pytest.mark.asyncio
async def test_conflicting_provider_schema_does_not_replace_existing(db_session, git_inventory):
    first = await config(db_session, "first")
    assert (
        await run_provider_sync(db_session, provider_id=first, trigger_source="manual")
    ).status == "ok"
    second = await config(db_session, "second")
    assert (
        await run_provider_sync(db_session, provider_id=second, trigger_source="manual")
    ).status == "ok"
    path = git_inventory / "inventory/object-types/example.service.yaml"
    payload = yaml.safe_load(path.read_text())
    payload["field_schema"]["properties"]["port"] = {"type": "string"}
    path.write_text(yaml.safe_dump(payload))
    write_service(git_inventory, port="443")
    result = await run_provider_sync(db_session, provider_id=second, trigger_source="manual")
    assert result.status != "ok"
    rows = (
        (
            await db_session.execute(
                select(InventoryObject).where(InventoryObject.object_type == "example.service")
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 2
    assert all(row.attributes["port"] == 443 and row.sync_status == "active" for row in rows)


@pytest.mark.asyncio
async def test_selection_and_schema_addition(db_session, git_inventory):
    provider_id = await config(db_session, selected=["example.service"])
    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    assert result.status == "ok"
    rows = (await db_session.execute(select(InventoryObject))).scalars().all()
    assert [row.object_type for row in rows] == ["example.service"]
    settings = await db_session.get(InventoryProviderConfig, provider_id)
    settings.object_types = []
    settings.config_version += 1
    await db_session.commit()
    assert (
        await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    ).status == "ok"
    await db_session.refresh(rows[0])
    assert rows[0].sync_status == "stale"
    settings.object_types = None
    settings.config_version += 1
    await db_session.commit()
    assert (
        await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    ).status == "ok"
    await db_session.refresh(rows[0])
    assert rows[0].sync_status == "active"
    path = git_inventory / "inventory/object-types/example.service.yaml"
    payload = yaml.safe_load(path.read_text())
    payload["field_schema"]["properties"]["team"] = {"type": "string"}
    path.write_text(yaml.safe_dump(payload))
    assert (
        await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    ).status == "ok"
    specs = await available_object_types(db_session, org=DEFAULT_ORG_CTX, provider_id=provider_id)
    assert "team" in next(s for s in specs if s.id == "example.service").field_schema["properties"]


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [False, True])
async def test_schema_namespace_is_tenant_scoped_and_checks_shared_publication(
    db_session, git_inventory, shared
):
    from apps.api.models import Organization

    first = await config(db_session)
    assert (
        await run_provider_sync(db_session, provider_id=first, trigger_source="manual")
    ).status == "ok"
    org = Organization(id=uuid4(), name="Other", slug="other", is_shared=shared)
    db_session.add(org)
    await db_session.commit()
    provider_id = "git:other"
    db_session.add(
        InventoryProviderConfig(
            id=provider_id,
            provider_type="git",
            name="other",
            enabled=True,
            org_id=org.id,
            config={"git_repo_id": str(uuid4()), "path": "inventory"},
            config_version=1,
        )
    )
    await db_session.commit()
    path = git_inventory / "inventory/object-types/example.service.yaml"
    payload = yaml.safe_load(path.read_text())
    payload["field_schema"]["properties"]["team"] = {"type": "string"}
    path.write_text(yaml.safe_dump(payload))
    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    assert (result.status == "ok") is (not shared)
    first_rows = (
        (
            await db_session.execute(
                select(InventoryObject).where(InventoryObject.provider_id == first)
            )
        )
        .scalars()
        .all()
    )
    assert len(first_rows) == 2 and all(row.sync_status == "active" for row in first_rows)


@pytest.mark.asyncio
async def test_mixed_inventory_preserves_legacy_views(db_session, git_inventory):
    write(
        git_inventory,
        "sites/east.yaml",
        {"schema_version": 1, "kind": "site", "external_id": "east", "name": "East"},
    )
    write(
        git_inventory,
        "devices/router.yaml",
        {
            "schema_version": 1,
            "kind": "device",
            "external_id": "router",
            "name": "Router",
            "mgmt_host": "192.0.2.1",
            "site": "east",
        },
    )
    provider_id = await config(db_session)
    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    assert result.status == "ok"
    assert len((await db_session.execute(select(Device))).scalars().all()) == 1
    assert len((await db_session.execute(select(Site))).scalars().all()) == 1
    assert {
        row.object_type for row in (await db_session.execute(select(InventoryObject))).scalars()
    } == {"example.scope", "example.service"}


@pytest.mark.asyncio
async def test_later_page_failure_rolls_back_type(db_session, git_inventory, monkeypatch):
    from dataclasses import replace

    GitInventoryProvider = pytest.importorskip(
        "hegemony_inventory_git.provider"
    ).GitInventoryProvider

    from hegemony_inventory_sdk import (
        InventoryProviderError,
        ProviderErrorCode,
        ProviderErrorEnvelope,
    )

    provider_id = await config(db_session)
    assert (
        await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    ).status == "ok"
    original = GitInventoryProvider.iter_object_pages

    async def fail_late(self, object_type, query=None, *, context):
        async for page in original(self, object_type, query, context=context):
            if object_type == "example.service":
                yield [replace(obj, attributes={**obj.attributes, "port": 9443}) for obj in page]
                raise InventoryProviderError(
                    ProviderErrorEnvelope(
                        provider_id=self.id,
                        provider_type="git",
                        operation=context.operation,
                        code=ProviderErrorCode.UNAVAILABLE,
                        message="later page failed",
                    )
                )
            yield page

    monkeypatch.setattr(GitInventoryProvider, "iter_object_pages", fail_late)
    result = await run_provider_sync(db_session, provider_id=provider_id, trigger_source="manual")
    assert result.status == "partial"
    row = (
        await db_session.execute(
            select(InventoryObject).where(InventoryObject.object_type == "example.service")
        )
    ).scalar_one()
    assert row.sync_status == "active" and row.attributes["port"] == 443
