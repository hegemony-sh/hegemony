# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flows name devices and repository files portably on export, and resolve them on import."""

from __future__ import annotations

import copy
from typing import Any
from uuid import uuid4

import pytest
import yaml
from sqlalchemy import select

from apps.api.models import (
    Device,
    FileRepository,
    FlowDefinition,
    InventoryProviderConfig,
    StoredFile,
)
from apps.api.schemas_config_exchange import ImportRequest
from apps.api.services.sync.serialization.adapters.flow import (
    FlowAdapter,
    resolve_references_for_save,
)
from apps.api.services.sync.serialization.adapters.portable_refs import (
    DeviceRef,
    device_ids_by_ref,
    file_refs_to_ids,
    file_refs_to_payloads,
    parse_device_ref,
)
from apps.api.services.sync.serialization.layouts.single_yaml import (
    export_single_yaml,
    import_single_yaml,
)

SHA_A = "ab" * 32
SHA_B = "cd" * 32


def _definition(device_default: list[Any], file_ids: list[Any]) -> dict[str, Any]:
    """A flow with a device-target field and a step that takes a repository file."""
    return {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                {
                    "id": "push",
                    "type": "step",
                    "name": "Push image",
                    "handler": "shell.file_download",
                    "config": {"file_ids": file_ids, "dest_dir": "/tmp"},
                },
                {"id": "done", "type": "terminal", "name": "Done", "terminal_status": "success"},
            ],
            "edges": [
                {"id": "e1", "source": "start:start", "target": "push"},
                {"id": "e2", "source": "push:success", "target": "done"},
            ],
        },
        "form": {
            "nodes": [
                {
                    "id": "f_targets",
                    "kind": "field",
                    "position_x": 0,
                    "position_y": 0,
                    "data": {
                        "field_id": "targets",
                        "field_type": "inventory.device",
                        "label": "Routers",
                        "config": {"role": "targets", "multiple": True},
                        "default_value": device_default,
                    },
                }
            ],
            "edges": [],
        },
    }


def _default(definition: dict[str, Any]) -> list[Any]:
    return definition["form"]["nodes"][0]["data"]["default_value"]


def _file_ids(definition: dict[str, Any]) -> list[Any]:
    push = next(n for n in definition["graph"]["nodes"] if n["id"] == "push")
    return push["config"]["file_ids"]


async def _inventory(db) -> dict[str, Any]:
    """Two devices named r1, one local and one from the netbox-prod provider, and a file."""
    db.add(
        InventoryProviderConfig(
            id="netbox:netbox-prod",
            provider_type="netbox",
            name="netbox-prod",
            enabled=True,
            config={"url": "https://netbox.example", "token_ref": "{{ env('NETBOX_TOKEN') }}"},
            config_version=1,
        )
    )
    local = Device(id=uuid4(), name="r1", mgmt_host="192.0.2.1")
    synced = Device(
        id=uuid4(),
        name="r1",
        mgmt_host="192.0.2.2",
        provider_id="netbox:netbox-prod",
        external_id="42",
    )
    repository = FileRepository(
        id=uuid4(), name="firmware", endpoint_url="http://s3:9000", bucket="files"
    )
    db.add_all([local, synced, repository])
    await db.flush()
    stored = StoredFile(
        id=uuid4(),
        file_repository_id=repository.id,
        type="file",
        filename="c9300.bin",
        size_bytes=10,
        sha256=SHA_A,
        object_key=f"files/{uuid4().hex}/c9300.bin",
        source="upload",
        folder_path="ios",
    )
    db.add(stored)
    await db.flush()
    return {"local": local, "synced": synced, "repository": repository, "file": stored}


async def _exported_flow(db, name: str) -> dict[str, Any]:
    items = await FlowAdapter().export_items(db)
    return next(i.payload for i in items if i.payload.get("name") == name)


@pytest.mark.asyncio
async def test_export_names_devices_by_inventory_and_files_by_repository_path(db_session) -> None:
    objects = await _inventory(db_session)
    db_session.add(
        FlowDefinition(
            id=uuid4(),
            name="Upgrade",
            version=1,
            definition_json=_definition(
                [str(objects["local"].id), str(objects["synced"].id)],
                [str(objects["file"].id)],
            ),
        )
    )
    await db_session.flush()

    definition = (await _exported_flow(db_session, "Upgrade"))["definition"]

    # A provider's device names its inventory; a local one has none.
    assert sorted(_default(definition), key=lambda ref: ref.get("inventory", "")) == [
        {"name": "r1"},
        {"inventory": "netbox-prod", "name": "r1"},
    ]
    assert _file_ids(definition) == [
        {"repository": "firmware", "path": "ios/c9300.bin", "sha256": SHA_A}
    ]


@pytest.mark.asyncio
async def test_import_resolves_each_reference_to_the_one_object_it_names(db_session) -> None:
    objects = await _inventory(db_session)
    warnings: list[str] = []

    await FlowAdapter().apply_upsert(
        db_session,
        "Imported",
        {
            "kind": "definition",
            "name": "Imported",
            "definition": _definition(
                [{"inventory": "netbox-prod", "name": "r1"}, {"inventory": "local", "name": "r1"}],
                [{"repository": "firmware", "path": "ios/c9300.bin", "sha256": SHA_A}],
            ),
        },
        reference_warnings=warnings,
    )
    await db_session.flush()

    flow = (
        await db_session.execute(select(FlowDefinition).where(FlowDefinition.name == "Imported"))
    ).scalar_one()
    assert _default(flow.definition_json) == [
        str(objects["synced"].id),
        str(objects["local"].id),
    ]
    assert _file_ids(flow.definition_json) == [str(objects["file"].id)]
    assert warnings == []


@pytest.mark.asyncio
async def test_a_bare_name_two_inventories_share_is_not_guessed(db_session) -> None:
    objects = await _inventory(db_session)
    resolved = await device_ids_by_ref(
        db_session, [DeviceRef(None, "r1"), DeviceRef("netbox-prod", "r1")]
    )
    # Older bundles name a device alone; which r1 is meant cannot be told.
    assert resolved == {DeviceRef("netbox-prod", "r1"): str(objects["synced"].id)}


@pytest.mark.asyncio
async def test_missing_or_changed_files_are_warnings_not_silent(db_session) -> None:
    objects = await _inventory(db_session)
    warnings: list[str] = []

    await FlowAdapter().apply_upsert(
        db_session,
        "Partly here",
        {
            "kind": "definition",
            "name": "Partly here",
            "definition": _definition(
                [],
                [
                    {"repository": "firmware", "path": "ios/c9300.bin", "sha256": SHA_B},
                    {"repository": "firmware", "path": "ios/missing.bin"},
                ],
            ),
        },
        reference_warnings=warnings,
    )
    await db_session.flush()

    flow = (
        await db_session.execute(select(FlowDefinition).where(FlowDefinition.name == "Partly here"))
    ).scalar_one()
    # The file found here is used; the missing one is left out.
    assert _file_ids(flow.definition_json) == [str(objects["file"].id)]
    assert len(warnings) == 2
    assert "firmware:ios/c9300.bin" in warnings[0]
    assert "other contents" in warnings[0]
    assert "firmware:ios/missing.bin" in warnings[1]
    assert "not found" in warnings[1]


@pytest.mark.asyncio
async def test_preview_reports_what_the_import_would_not_find(db_session) -> None:
    await _inventory(db_session)
    definition = _definition(
        [{"inventory": "netbox-prod", "name": "gone"}],
        [{"repository": "firmware", "path": "ios/missing.bin"}],
    )
    bundle = {
        "flows": [{"name": "Preview me", "definition": copy.deepcopy(definition)}],
    }

    preview = await import_single_yaml(
        ImportRequest(yaml_content=yaml.safe_dump(bundle), dry_run=True), db_session
    )

    assert preview.flows.created == 1
    assert any("netbox-prod/gone" in warning for warning in preview.warnings)
    assert any("firmware:ios/missing.bin" in warning for warning in preview.warnings)


@pytest.mark.asyncio
async def test_preview_counts_devices_and_files_the_same_bundle_adds(db_session) -> None:
    repository = FileRepository(
        id=uuid4(), name="firmware", endpoint_url="http://s3:9000", bucket="files"
    )
    db_session.add(repository)
    await db_session.flush()
    live = yaml.safe_load(await export_single_yaml(db_session))
    bundle = {
        "devices": [{"name": "new-r1", "mgmt_host": "192.0.2.9"}],
        "file_repositories": [
            {
                **next(r for r in live["file_repositories"] if r["name"] == "firmware"),
                "files": [
                    {
                        "filename": "new.bin",
                        "folder_path": "ios",
                        "object_key": "files/ios/new.bin",
                        "sha256": SHA_A,
                        "size_bytes": 1,
                    }
                ],
            }
        ],
        "flows": [
            {
                "name": "Brings its own",
                "definition": _definition(
                    [{"inventory": "local", "name": "new-r1"}],
                    [{"repository": "firmware", "path": "ios/new.bin"}],
                ),
            }
        ],
    }

    preview = await import_single_yaml(
        ImportRequest(yaml_content=yaml.safe_dump(bundle), dry_run=True), db_session
    )

    # The preview did reach the flow.
    assert preview.success, preview
    assert preview.flows.created == 1
    assert preview.flows.errors == []
    assert not any("new-r1" in w or "new.bin" in w for w in preview.warnings), preview.warnings


def _schedule_bundle(targets: list[Any]) -> str:
    return yaml.safe_dump(
        {
            "flows": [{"name": "Upgrade", "definition": _definition([], [])}],
            "schedules": [
                {
                    "name": "nightly",
                    "flow": "Upgrade",
                    "schedule_type": "recurring",
                    "cron_expression": "0 2 * * *",
                    "related_targets": {"targets": targets},
                }
            ],
        }
    )


@pytest.mark.asyncio
async def test_schedule_targets_travel_by_inventory_and_name(db_session) -> None:
    objects = await _inventory(db_session)

    result = await import_single_yaml(
        ImportRequest(
            yaml_content=_schedule_bundle(
                [{"inventory": "netbox-prod", "name": "r1"}, {"inventory": "local", "name": "r1"}]
            )
        ),
        db_session,
    )
    assert result.success, result
    assert result.schedules.created == 1

    exported = yaml.safe_load(await export_single_yaml(db_session))
    (schedule,) = exported["schedules"]
    assert schedule["related_targets"] == {
        "targets": [
            {"inventory": "netbox-prod", "name": "r1"},
            {"name": "r1"},
        ]
    }
    from apps.api.models import Schedule

    stored = (await db_session.execute(select(Schedule))).scalar_one()
    assert stored.related_targets_json == {
        "targets": [str(objects["synced"].id), str(objects["local"].id)]
    }


@pytest.mark.asyncio
async def test_schedule_targets_not_found_are_warnings_in_preview_and_import(
    db_session,
) -> None:
    await _inventory(db_session)
    bundle = _schedule_bundle([{"inventory": "netbox-prod", "name": "gone"}, "r1"])

    preview = await import_single_yaml(ImportRequest(yaml_content=bundle, dry_run=True), db_session)
    result = await import_single_yaml(ImportRequest(yaml_content=bundle), db_session)

    for outcome in (preview, result):
        warning = next(w for w in outcome.warnings if "Schedule 'nightly'" in w)
        # The missing device, and the bare name two inventories share.
        assert "netbox-prod/gone" in warning
        assert "r1" in warning


@pytest.mark.asyncio
async def test_a_mapping_without_inventory_is_local_and_local_is_never_a_provider(
    db_session,
) -> None:
    """No inventory means the built-in local one; {inventory: local} still reads the same."""
    objects = await _inventory(db_session)
    refs = [
        parse_device_ref({"name": "r1"}),
        parse_device_ref({"inventory": "local", "name": "r1"}),
    ]
    assert refs[0] == refs[1] == DeviceRef("local", "r1")
    assert await device_ids_by_ref(db_session, [ref for ref in refs if ref]) == {
        DeviceRef("local", "r1"): str(objects["local"].id)
    }


@pytest.mark.asyncio
async def test_inventory_provider_names_are_checked_on_import(db_session) -> None:
    """The reserved name and a name another provider type has are refused, preview first."""
    db_session.add(
        InventoryProviderConfig(
            id="csv:taken",
            provider_type="csv",
            name="taken",
            enabled=True,
            config={},
            config_version=1,
        )
    )
    await db_session.flush()

    for name, expected in (("local", "reserved"), ("taken", "already used by the csv")):
        bundle = yaml.safe_dump(
            {
                "inventory_providers": [
                    {
                        "name": name,
                        "provider_type": "netbox",
                        "config": {
                            "url": "https://netbox.example",
                            "token_ref": "{{ env('NETBOX_TOKEN') }}",
                        },
                    }
                ]
            }
        )
        for dry_run in (True, False):
            outcome = await import_single_yaml(
                ImportRequest(yaml_content=bundle, dry_run=dry_run), db_session
            )
            assert outcome.success is False, (name, dry_run)
            assert any(expected in e for e in outcome.inventory_providers.errors), (
                name,
                dry_run,
                outcome.inventory_providers.errors,
            )


@pytest.mark.asyncio
async def test_shared_organization_files_neither_export_nor_confuse_an_import(
    db_session,
) -> None:
    """The shared org's same-named file is readable on flow pages, but is not this org's."""
    from apps.api.models import Organization
    from apps.api.tenancy import DEFAULT_ORG_ID
    from tests.tenancy_helpers import org_context_vars

    objects = await _inventory(db_session)
    shared = Organization(id=uuid4(), slug="shared", name="Shared", is_active=True, is_shared=True)
    db_session.add(shared)
    await db_session.flush()
    shared_repository = FileRepository(
        id=uuid4(),
        org_id=shared.id,
        name="firmware",
        endpoint_url="http://s3:9000",
        bucket="files",
    )
    db_session.add(shared_repository)
    await db_session.flush()
    shared_file = StoredFile(
        id=uuid4(),
        org_id=shared.id,
        file_repository_id=shared_repository.id,
        type="file",
        filename="c9300.bin",
        size_bytes=10,
        sha256=SHA_A,
        object_key=f"files/{uuid4().hex}/c9300.bin",
        source="upload",
        folder_path="ios",
    )
    db_session.add(shared_file)
    await db_session.flush()

    with org_context_vars(DEFAULT_ORG_ID, shared.id):
        definition = _definition([], [str(shared_file.id), str(objects["file"].id)])
        await file_refs_to_payloads(db_session, definition)
        # The shared file stays an id; this org's own file gets its name.
        assert _file_ids(definition) == [
            str(shared_file.id),
            {"repository": "firmware", "path": "ios/c9300.bin", "sha256": SHA_A},
        ]

        warnings = await file_refs_to_ids(db_session, definition, flow_name="Upgrade")
        assert warnings == []
        assert _file_ids(definition) == [str(shared_file.id), str(objects["file"].id)]


@pytest.mark.asyncio
async def test_a_mapping_with_a_blank_inventory_names_no_device(db_session) -> None:
    """Only a bare name falls back to the name alone; a mapping must name an inventory."""
    lone = Device(id=uuid4(), name="lone", mgmt_host="192.0.2.5")
    db_session.add(lone)
    await db_session.flush()
    ref = parse_device_ref({"inventory": " ", "name": "lone"})
    assert ref is not None
    assert await device_ids_by_ref(db_session, [ref]) == {}
    assert await device_ids_by_ref(db_session, [DeviceRef(None, "lone")]) == {
        DeviceRef(None, "lone"): str(lone.id)
    }


@pytest.mark.asyncio
async def test_device_ids_in_defaults_are_kept_where_they_stand(db_session) -> None:
    """A default may hold a device id (an edited text, a hand-written bundle)."""
    objects = await _inventory(db_session)
    definition = _definition([str(objects["synced"].id), {"inventory": "local", "name": "r1"}], [])
    warnings = await resolve_references_for_save(db_session, "Upgrade", definition)
    assert warnings == []
    assert _default(definition) == [str(objects["synced"].id), str(objects["local"].id)]


@pytest.mark.asyncio
async def test_reimporting_after_a_checksum_warning_changes_nothing(db_session) -> None:
    """The file found is the same target whatever checksum the bundle carries."""
    await _inventory(db_session)
    bundle = yaml.safe_dump(
        {
            "flows": [
                {
                    "name": "Pinned",
                    "definition": _definition(
                        [],
                        [{"repository": "firmware", "path": "ios/c9300.bin", "sha256": SHA_B}],
                    ),
                }
            ]
        }
    )
    first = await import_single_yaml(ImportRequest(yaml_content=bundle), db_session)
    assert first.flows.created == 1
    assert any("other contents" in w for w in first.warnings)

    # The bundle as an export writes it, still carrying the checksum it was
    # written with: importing it again is not a change.
    exported = yaml.safe_load(await export_single_yaml(db_session))
    flow = next(f for f in exported["flows"] if f["name"] == "Pinned")
    (ref,) = _file_ids(flow["definition"])
    assert ref["sha256"] == SHA_A
    ref["sha256"] = SHA_B
    again = await import_single_yaml(
        ImportRequest(yaml_content=yaml.safe_dump({"flows": [flow]})), db_session
    )
    assert again.flows.updated == 0
    assert again.flows.skipped == 1


@pytest.mark.asyncio
async def test_preview_and_import_agree_on_a_bundle_device_the_import_refuses(
    db_session,
) -> None:
    """A provider owns r1, so the bundle's local r1 is refused; a bare r1 is the provider's."""
    synced = Device(
        id=uuid4(),
        name="r1",
        mgmt_host="192.0.2.2",
        provider_id="netbox:netbox-prod",
        external_id="42",
    )
    db_session.add(synced)
    await db_session.flush()
    bundle = yaml.safe_dump(
        {
            "devices": [{"name": "r1", "mgmt_host": "192.0.2.1"}],
            "flows": [{"name": "Bare", "definition": _definition(["r1"], [])}],
        }
    )

    preview = await import_single_yaml(ImportRequest(yaml_content=bundle, dry_run=True), db_session)
    result = await import_single_yaml(ImportRequest(yaml_content=bundle), db_session)

    assert result.devices.errors
    for outcome in (preview, result):
        assert not any("Flow 'Bare'" in w for w in outcome.warnings), outcome.warnings
    flow = (
        await db_session.execute(select(FlowDefinition).where(FlowDefinition.name == "Bare"))
    ).scalar_one()
    assert _default(flow.definition_json) == [str(synced.id)]


@pytest.mark.asyncio
async def test_preview_checks_what_the_bundle_adds(db_session) -> None:
    """A bundle file with other contents, and a device whose site is missing, are reported."""
    repository = FileRepository(
        id=uuid4(), name="firmware", endpoint_url="http://s3:9000", bucket="files"
    )
    db_session.add(repository)
    await db_session.flush()
    live = yaml.safe_load(await export_single_yaml(db_session))
    bundle = {
        "devices": [{"name": "homeless", "mgmt_host": "192.0.2.9", "site": "nowhere"}],
        "file_repositories": [
            {
                **next(r for r in live["file_repositories"] if r["name"] == "firmware"),
                "files": [
                    {
                        "filename": "new.bin",
                        "folder_path": "ios",
                        "object_key": "files/ios/new.bin",
                        "sha256": SHA_A,
                        "size_bytes": 1,
                    }
                ],
            }
        ],
        "flows": [
            {
                "name": "Expects other",
                "definition": _definition(
                    [{"inventory": "local", "name": "homeless"}],
                    [{"repository": "firmware", "path": "ios/new.bin", "sha256": SHA_B}],
                ),
            }
        ],
    }

    preview = await import_single_yaml(
        ImportRequest(yaml_content=yaml.safe_dump(bundle), dry_run=True), db_session
    )

    assert any("homeless" in w and "Expects other" in w for w in preview.warnings), preview.warnings
    assert any("firmware:ios/new.bin" in w and "other contents" in w for w in preview.warnings)
