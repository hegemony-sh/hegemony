# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.models import FlowAttachment, FlowDefinition, GitRepository
from apps.api.services.sync.platform.errors import PlatformSyncError
from apps.api.services.sync.serialization.adapters.flow import (
    DeviceRef,
    FlowAdapter,
    UnresolvedDefaultTargets,
    resolve_late_default_targets,
)
from packages.core.enums import PlatformSyncChangeKind, SyncMode


@pytest.mark.asyncio
async def test_flow_adapter_export_includes_definitions_and_attachments(db_session) -> None:
    repo = GitRepository(
        id=uuid4(),
        name="repo-main",
        url="git@github.com:example/platform-sync.git",
        branch="main",
    )
    db_session.add(repo)
    await db_session.flush()

    flow = FlowDefinition(
        id=uuid4(),
        name="My Flow",
        version=1,
        description="desc",
        definition_json={},
        git_repo_id=repo.id,
        git_path="flows/my-flow.yaml",
        git_branch="main",
        sync_mode=SyncMode.SYNCED,
    )
    db_session.add(flow)
    await db_session.flush()

    attachment = FlowAttachment(
        id=uuid4(),
        flow_id=flow.id,
        filename="scripts/startup.txt",
        content="echo hi",
        content_hash=hashlib.sha256(b"echo hi").hexdigest(),
        size_bytes=len(b"echo hi"),
    )
    db_session.add(attachment)
    await db_session.commit()

    adapter = FlowAdapter()
    exports = await adapter.export_items(db_session)
    by_key = {item.natural_key: item for item in exports}

    flow_item = by_key.get("My Flow")
    assert flow_item is not None
    assert flow_item.payload.get("git_repository") == "repo-main"
    assert "git_repository_id" not in flow_item.payload

    attachment_key = "My Flow/attachments/scripts/startup.txt"
    attachment_item = by_key.get(attachment_key)
    assert attachment_item is not None
    assert attachment_item.relative_path.startswith("flows/attachments/my-flow/")
    assert attachment_item.payload == {
        "kind": "attachment",
        "flow": "My Flow",
        "filename": "scripts/startup.txt",
        "content": "echo hi",
        "content_hash": hashlib.sha256(b"echo hi").hexdigest(),
        "size_bytes": len(b"echo hi"),
        "git_repository": None,
        "git_file_path": None,
    }


@pytest.mark.asyncio
async def test_flow_adapter_export_uses_latest_non_deleted_flow_by_name(db_session) -> None:
    older = FlowDefinition(
        id=uuid4(),
        name="Versioned Flow",
        version=1,
        description="old",
        definition_json={"version": 1},
    )
    newer = FlowDefinition(
        id=uuid4(),
        name="Versioned Flow",
        version=2,
        description="new",
        definition_json={"version": 2},
    )
    db_session.add_all([older, newer])
    await db_session.commit()

    exports = await FlowAdapter().export_items(db_session)
    flow_exports = [item for item in exports if item.natural_key == "Versioned Flow"]

    assert len(flow_exports) == 1
    assert flow_exports[0].payload["description"] == "new"


@pytest.mark.asyncio
async def test_flow_adapter_apply_definition_resolves_git_repository_name_and_legacy_id(
    db_session,
) -> None:
    repo_by_name = GitRepository(
        id=uuid4(),
        name="repo-by-name",
        url="git@github.com:example/repo-by-name.git",
        branch="main",
    )
    repo_by_id = GitRepository(
        id=uuid4(),
        name="repo-by-id",
        url="git@github.com:example/repo-by-id.git",
        branch="main",
    )
    db_session.add_all([repo_by_name, repo_by_id])
    await db_session.commit()

    adapter = FlowAdapter()

    await adapter.apply_upsert(
        db_session,
        natural_key="Flow Git Linked",
        payload={
            "name": "Flow Git Linked",
            "description": "first",
            "definition": {},
            "git_repository": "repo-by-name",
            "git_path": "flows/flow-git-linked.yaml",
            "git_branch": "develop",
            "sync_mode": "not-a-real-sync-mode",
        },
    )
    await db_session.commit()

    created = (
        await db_session.execute(
            select(FlowDefinition).where(
                FlowDefinition.name == "Flow Git Linked",
                FlowDefinition.deleted_at.is_(None),
            )
        )
    ).scalar_one()
    assert created.git_repo_id == repo_by_name.id
    assert created.git_path == "flows/flow-git-linked.yaml"
    assert created.git_branch == "develop"
    # Invalid sync_mode values are intentionally coerced to None by the adapter's
    # _coerce_sync_mode helper (caught by the adapter's exception handler in
    # core.py around the FlowDefinition deserialization path) so unknown sync
    # strategies don't break import/sync — they degrade gracefully to None.
    assert created.sync_mode is None

    await adapter.apply_upsert(
        db_session,
        natural_key="Flow Git Linked",
        payload={
            "name": "Flow Git Linked",
            "description": "second",
            "definition": {},
            "git_repository_id": str(repo_by_id.id),
            "git_path": "flows/flow-git-linked-v2.yaml",
            "git_branch": "main",
            "sync_mode": SyncMode.READONLY.value,
        },
    )
    await db_session.commit()

    updated = (
        await db_session.execute(
            select(FlowDefinition).where(
                FlowDefinition.name == "Flow Git Linked",
                FlowDefinition.deleted_at.is_(None),
            )
        )
    ).scalar_one()
    assert updated.git_repo_id == repo_by_id.id
    assert updated.git_path == "flows/flow-git-linked-v2.yaml"
    assert updated.git_branch == "main"
    assert updated.sync_mode == SyncMode.READONLY


@pytest.mark.asyncio
async def test_flow_adapter_apply_definition_missing_git_repository_raises_operator_action(
    db_session,
) -> None:
    adapter = FlowAdapter()

    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="Flow Missing Repo",
            payload={
                "name": "Flow Missing Repo",
                "definition": {},
                "git_repository": "does-not-exist",
            },
        )

    assert excinfo.value.code == "OPERATOR_ACTION_REQUIRED"


@pytest.mark.asyncio
async def test_flow_adapter_apply_attachment_create_update_delete_and_missing_flow(
    db_session,
) -> None:
    adapter = FlowAdapter()

    with pytest.raises(PlatformSyncError) as excinfo:
        await adapter.apply_upsert(
            db_session,
            natural_key="Missing Flow/attachments/scripts/run.sh",
            payload={
                "kind": "attachment",
                "flow": "Missing Flow",
                "filename": "scripts/run.sh",
                "content": "echo hello",
            },
        )
    assert excinfo.value.code == "OPERATOR_ACTION_REQUIRED"

    flow = FlowDefinition(
        id=uuid4(),
        name="Attachment Flow",
        version=1,
        description=None,
        definition_json={},
    )
    db_session.add(flow)
    await db_session.commit()

    natural_key = "Attachment Flow/attachments/scripts/run.sh"
    await adapter.apply_upsert(
        db_session,
        natural_key=natural_key,
        payload={
            "kind": "attachment",
            "flow": "Attachment Flow",
            "filename": "scripts/run.sh",
            "content": "echo one",
        },
    )
    await db_session.commit()

    created = (
        await db_session.execute(
            select(FlowAttachment).where(
                FlowAttachment.flow_id == flow.id,
                FlowAttachment.filename == "scripts/run.sh",
            )
        )
    ).scalar_one()
    assert created.content_hash == hashlib.sha256(b"echo one").hexdigest()
    assert created.size_bytes == len(b"echo one")

    await adapter.apply_upsert(
        db_session,
        natural_key=natural_key,
        payload={
            "kind": "attachment",
            "flow": "Attachment Flow",
            "content": "echo two",
        },
    )
    await db_session.commit()

    updated = (
        await db_session.execute(
            select(FlowAttachment).where(
                FlowAttachment.flow_id == flow.id,
                FlowAttachment.filename == "scripts/run.sh",
            )
        )
    ).scalar_one()
    assert updated.content == "echo two"
    assert updated.content_hash == hashlib.sha256(b"echo two").hexdigest()
    assert updated.size_bytes == len(b"echo two")

    await adapter.apply_delete(db_session, natural_key)
    await db_session.commit()

    deleted = (
        await db_session.execute(
            select(FlowAttachment).where(
                FlowAttachment.flow_id == flow.id,
                FlowAttachment.filename == "scripts/run.sh",
            )
        )
    ).scalar_one_or_none()
    assert deleted is None


def _device_target_definition(default_value: list) -> dict:
    """A minimal flow definition with one inventory.device field carrying
    preselected default targets."""
    return {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                {"id": "done", "type": "terminal", "name": "Done", "terminal_status": "success"},
            ],
            "edges": [{"id": "e", "source": "start:start", "target": "done"}],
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
                        "default_value": default_value,
                    },
                }
            ],
            "edges": [],
        },
    }


def _device_field_default(definition: dict):
    node = definition["form"]["nodes"][0]
    return node["data"]["default_value"]


@pytest.mark.asyncio
async def test_flow_export_translates_device_default_targets_to_names(db_session) -> None:
    """Export must rewrite device-target default_value UUIDs to portable
    device names so preselected targets survive onto another instance."""
    from apps.api.models import Device

    dev_a = Device(id=uuid4(), name="rtr-01", mgmt_host="10.0.0.1")
    dev_b = Device(id=uuid4(), name="rtr-02", mgmt_host="10.0.0.2")
    db_session.add_all([dev_a, dev_b])
    await db_session.flush()

    flow = FlowDefinition(
        id=uuid4(),
        name="Targeted Flow",
        version=1,
        definition_json=_device_target_definition([str(dev_a.id), str(dev_b.id)]),
    )
    db_session.add(flow)
    await db_session.flush()

    items = await FlowAdapter().export_items(db_session)
    payload = next(i.payload for i in items if i.payload.get("name") == "Targeted Flow")
    # Named by inventory and name: a device name is unique only within one.
    assert sorted(_device_field_default(payload["definition"]), key=lambda ref: ref["name"]) == [
        {"name": "rtr-01"},
        {"name": "rtr-02"},
    ]


@pytest.mark.asyncio
async def test_flow_import_resolves_device_default_target_names_to_ids(db_session) -> None:
    """Import must resolve portable device names in default_value back to this
    org's device UUIDs; unknown names drop out."""
    from apps.api.models import Device

    dev = Device(id=uuid4(), name="rtr-01", mgmt_host="10.0.0.1")
    db_session.add(dev)
    await db_session.flush()

    unresolved: list[UnresolvedDefaultTargets] = []
    await FlowAdapter().apply_upsert(
        db_session,
        "Imported Flow",
        {
            "kind": "definition",
            "name": "Imported Flow",
            "definition": _device_target_definition(["rtr-01", "does-not-exist"]),
        },
        unresolved_default_targets=unresolved,
    )
    await db_session.flush()

    row = (
        await db_session.execute(
            select(FlowDefinition).where(FlowDefinition.name == "Imported Flow")
        )
    ).scalar_one()
    # Known name resolved to the device id; the unknown name dropped out.
    assert _device_field_default(row.definition_json) == [str(dev.id)]
    # ...but not silently: the field and the name it lost are reported.
    assert unresolved == [
        UnresolvedDefaultTargets(
            field_id="targets",
            requested=(DeviceRef(None, "rtr-01"), DeviceRef(None, "does-not-exist")),
            missing=("does-not-exist",),
            stored=(str(dev.id),),
        )
    ]
    assert unresolved[0].describe("Imported Flow") == (
        "Flow 'Imported Flow': default targets of field 'targets' name devices that do "
        "not exist, or that match more than one device: does-not-exist; the field was "
        "imported without them."
    )


@pytest.mark.asyncio
async def test_flow_import_reports_nothing_when_every_default_target_resolves(
    db_session,
) -> None:
    from apps.api.models import Device

    db_session.add(Device(id=uuid4(), name="rtr-01", mgmt_host="10.0.0.1"))
    await db_session.flush()

    unresolved: list[UnresolvedDefaultTargets] = []
    await FlowAdapter().apply_upsert(
        db_session,
        "Resolved Flow",
        {
            "kind": "definition",
            "name": "Resolved Flow",
            "definition": _device_target_definition(["rtr-01"]),
        },
        unresolved_default_targets=unresolved,
    )

    assert unresolved == []


async def _import_flow_naming(db_session, flow_name: str, names: list[str]):
    """Import ``flow_name`` with device defaults ``names``, committed as an import does."""
    from apps.api.services.flow_versioning import commit_flow_draft_snapshot

    unresolved: list[UnresolvedDefaultTargets] = []
    await FlowAdapter().apply_upsert(
        db_session,
        flow_name,
        {"kind": "definition", "name": flow_name, "definition": _device_target_definition(names)},
        unresolved_default_targets=unresolved,
    )
    await db_session.flush()
    flow = (
        await db_session.execute(select(FlowDefinition).where(FlowDefinition.name == flow_name))
    ).scalar_one()
    await commit_flow_draft_snapshot(db_session, flow, created_by="test")
    await db_session.flush()
    return flow, unresolved


@pytest.mark.asyncio
async def test_late_resolution_fills_defaults_once_the_devices_exist(db_session) -> None:
    """Devices a provider syncs after the import resolve on a later pass.

    The field is rebuilt in the bundle's order and committed as a new flow
    version, since runs read the committed definition; a name that still has
    no device stays out and is reported again.
    """
    from apps.api.models import Device, FlowDefinitionVersion

    flow, unresolved = await _import_flow_naming(
        db_session, "Late Flow", ["lab-r1", "lab-r2", "lab-r3"]
    )
    assert _device_field_default(flow.definition_json) == []
    assert flow.committed_version == 1

    lab_r1 = Device(id=uuid4(), name="lab-r1", mgmt_host="10.0.0.1")
    lab_r2 = Device(id=uuid4(), name="lab-r2", mgmt_host="10.0.0.2")
    db_session.add_all([lab_r2, lab_r1])
    await db_session.flush()

    checked = await resolve_late_default_targets(
        db_session, "Late Flow", unresolved, created_by="test"
    )
    await db_session.flush()

    assert [(gap.field_id, gap.missing) for gap in checked] == [("targets", ("lab-r3",))]
    assert _device_field_default(flow.definition_json) == [str(lab_r1.id), str(lab_r2.id)]
    assert flow.committed_version == 2
    committed = (
        await db_session.execute(
            select(FlowDefinitionVersion).where(
                FlowDefinitionVersion.flow_id == flow.id, FlowDefinitionVersion.version == 2
            )
        )
    ).scalar_one()
    assert _device_field_default(committed.definition_json) == [
        str(lab_r1.id),
        str(lab_r2.id),
    ]


@pytest.mark.asyncio
async def test_late_resolution_without_new_devices_writes_nothing(db_session) -> None:
    flow, unresolved = await _import_flow_naming(db_session, "Still Missing", ["lab-r1"])

    checked = await resolve_late_default_targets(db_session, "Still Missing", unresolved)

    assert [(gap.field_id, gap.missing) for gap in checked] == [("targets", ("lab-r1",))]
    assert _device_field_default(flow.definition_json) == []
    assert flow.committed_version == 1


@pytest.mark.asyncio
async def test_late_resolution_leaves_a_field_changed_since_import_alone(db_session) -> None:
    """Only a field still holding what the import stored is rewritten."""
    from apps.api.models import Device

    flow, unresolved = await _import_flow_naming(db_session, "Edited Flow", ["lab-r1"])
    other = Device(id=uuid4(), name="picked-by-hand", mgmt_host="10.0.0.9")
    db_session.add_all([other, Device(id=uuid4(), name="lab-r1", mgmt_host="10.0.0.1")])
    await db_session.flush()
    edited = _device_target_definition([str(other.id)])
    flow.definition_json = edited
    await db_session.flush()

    checked = await resolve_late_default_targets(db_session, "Edited Flow", unresolved)

    assert checked == []
    assert _device_field_default(flow.definition_json) == [str(other.id)]


def test_flow_adapter_diff_compares_the_live_export_in_its_own_shape() -> None:
    """The live export carries ``kind: definition`` and only the keys the exporter writes.

    ``validate`` strips ``kind`` and a model dump materializes every optional
    field, so compared as they are the two could never be equal and a pull
    could never be a no-op. Both sides go through the same validate-and-dump.
    """
    live = {
        "kind": "definition",
        "name": "f",
        "description": None,
        "tags": None,
        "pinned": None,
        "definition": {"graph": {"nodes": [], "edges": []}},
        "git_repository": None,
        "git_path": None,
        "git_branch": None,
        "sync_mode": None,
        "auto_commit": None,
    }
    adapter = FlowAdapter()

    assert adapter.diff(adapter.validate(dict(live)), live) == PlatformSyncChangeKind.NOOP

    changed = {**live, "definition": {"graph": {"nodes": [{"id": "start"}], "edges": []}}}
    assert adapter.diff(adapter.validate(changed), live) == PlatformSyncChangeKind.UPDATE
    # A live payload the model refuses is not equal to anything.
    assert (
        adapter.diff(adapter.validate(dict(live)), {**live, "__drift__": 1})
        == PlatformSyncChangeKind.UPDATE
    )


def _flow_bundle(flow_name: str, names: list[str], *, devices: tuple[str, ...] = ()) -> str:
    import yaml

    document: dict = {
        "schema_version": 2,
        "flows": [{"name": flow_name, "definition": _device_target_definition(names)}],
    }
    if devices:
        document["devices"] = [
            {"name": name, "mgmt_host": f"192.0.2.{index + 1}"}
            for index, name in enumerate(devices)
        ]
    return yaml.safe_dump(document)


@pytest.mark.asyncio
async def test_single_yaml_import_warns_about_default_targets_naming_missing_devices(
    db_session,
) -> None:
    """The import still succeeds, but says which flow, field and devices lost out.

    With ``pending_default_targets`` the gap is also recorded for a later pass,
    and importing the flow again with its devices in place clears it.
    """
    from apps.api.models import Device
    from apps.api.schemas_config_exchange import ImportRequest
    from apps.api.services.sync.serialization.layouts.single_yaml import import_single_yaml
    from apps.api.tenancy import UNSCOPED

    flow_name = "Net: Wait for OSPF convergence"
    pending: dict = {}

    result = await import_single_yaml(
        ImportRequest(yaml_content=_flow_bundle(flow_name, ["lab-r1", "lab-r2"])),
        db_session,
        pending_default_targets=pending,
    )

    assert result.success, result
    assert result.flows.created == 1
    assert (
        "Flow 'Net: Wait for OSPF convergence': default targets of field 'targets' name "
        "devices that do not exist, or that match more than one device: lab-r1, lab-r2; "
        "the field was imported without them."
    ) in result.warnings
    assert [(gap.field_id, gap.missing) for gap in pending[(UNSCOPED, flow_name)]] == [
        ("targets", ("lab-r1", "lab-r2"))
    ]

    again = await import_single_yaml(
        ImportRequest(
            yaml_content=_flow_bundle(flow_name, ["lab-r1", "lab-r2"], devices=("lab-r1", "lab-r2"))
        ),
        db_session,
        pending_default_targets=pending,
    )

    assert again.success, again
    assert not [w for w in again.warnings if "default targets" in w]
    assert pending == {}
    row = (
        await db_session.execute(select(FlowDefinition).where(FlowDefinition.name == flow_name))
    ).scalar_one()
    ids_by_name = {
        device.name: str(device.id)
        for device in (await db_session.execute(select(Device))).scalars().all()
    }
    assert _device_field_default(row.definition_json) == [
        ids_by_name["lab-r1"],
        ids_by_name["lab-r2"],
    ]


# ── Container host-access options are admin-only to add ───────────────────


def _container_flow_definition(**params: object) -> dict:
    """A flow with one ``container.run`` step, ``Lab`` (node id ``s``)."""
    return {
        "graph": {
            "nodes": [
                {"id": "start", "type": "start", "name": "Start"},
                {
                    "id": "s",
                    "type": "step",
                    "name": "Lab",
                    "handler": "container.run",
                    "params": {"image": "docker:cli", **params},
                },
                {"id": "end", "type": "terminal", "name": "End", "terminal_status": "success"},
            ],
            "edges": [
                {"source": "start", "source_outcome": "start", "target": "s", "type": "execution"},
                {"source": "s", "source_outcome": "success", "target": "end", "type": "execution"},
            ],
        }
    }


async def _store_container_flow(db_session, **params: object) -> FlowDefinition:
    from apps.api.services.flow_serializer import deserialize_flow_definition

    flow = FlowDefinition(
        id=uuid4(),
        name="Lab Flow",
        version=1,
        definition_json=deserialize_flow_definition(_container_flow_definition(**params)),
    )
    db_session.add(flow)
    await db_session.commit()
    return flow


def _lab_params(definition_json: dict) -> dict:
    return next(node for node in definition_json["graph"]["nodes"] if node["id"] == "s")["params"]


def _definition_payload(**params: object) -> dict:
    return {
        "kind": "definition",
        "name": "Lab Flow",
        "definition": _container_flow_definition(**params),
    }


@pytest.mark.asyncio
async def test_flow_adapter_refuses_to_add_host_access_options_without_an_admin(
    db_session,
) -> None:
    """The choke point every sync and import funnels through, not only Git pull.

    Without an admin behind the write (a scheduled platform sync apply has no
    one at all), the open flow policy lets the egress clamp admit these
    options unchanged, so the adapter refuses them itself.
    """
    from apps.api.services.egress_admission import HostAccessImportError

    flow = await _store_container_flow(db_session)

    with pytest.raises(HostAccessImportError, match="restricted to admins") as raised:
        await FlowAdapter().apply_upsert(
            db_session,
            "Lab Flow",
            _definition_payload(privileged=True, attach_docker_socket=True),
        )

    assert "Lab: attach_docker_socket, privileged" in str(raised.value)
    await db_session.refresh(flow)
    assert "privileged" not in _lab_params(flow.definition_json)


@pytest.mark.asyncio
async def test_flow_adapter_refuses_host_access_options_on_a_new_flow_without_an_admin(
    db_session,
) -> None:
    from apps.api.services.egress_admission import HostAccessImportError

    with pytest.raises(HostAccessImportError, match="Lab: pid_mode"):
        await FlowAdapter().apply_upsert(
            db_session, "Lab Flow", _definition_payload(pid_mode="host")
        )

    assert (
        await db_session.execute(select(FlowDefinition).where(FlowDefinition.name == "Lab Flow"))
    ).scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_flow_adapter_keeps_host_access_options_the_flow_already_holds(
    db_session,
) -> None:
    """What an admin already stored on the step may come back with the step unchanged."""
    flow = await _store_container_flow(db_session, attach_docker_socket=True)
    payload = _definition_payload(attach_docker_socket=True)
    payload["definition"]["graph"]["nodes"][1]["name"] = "Lab housekeeping"

    await FlowAdapter().apply_upsert(db_session, "Lab Flow", payload)
    await db_session.commit()

    await db_session.refresh(flow)
    lab = next(n for n in flow.definition_json["graph"]["nodes"] if n["id"] == "s")
    assert lab["name"] == "Lab housekeeping"
    assert lab["params"]["attach_docker_socket"] is True


@pytest.mark.asyncio
async def test_flow_adapter_refuses_a_new_program_for_a_host_access_step(db_session) -> None:
    """A kept option does not let an import swap the image or command it runs with."""
    from apps.api.services.egress_admission import HostAccessImportError

    flow = await _store_container_flow(db_session, attach_docker_socket=True)

    with pytest.raises(HostAccessImportError, match="change what a step holding them runs"):
        await FlowAdapter().apply_upsert(
            db_session,
            "Lab Flow",
            _definition_payload(
                image="docker:27-cli", command=["docker ps"], attach_docker_socket=True
            ),
        )

    await db_session.rollback()
    await db_session.refresh(flow)
    assert _lab_params(flow.definition_json)["image"] == "docker:cli"


@pytest.mark.asyncio
async def test_flow_adapter_admits_host_access_options_for_an_admin(db_session) -> None:
    flow = await _store_container_flow(db_session)

    await FlowAdapter().apply_upsert(
        db_session,
        "Lab Flow",
        _definition_payload(privileged=True),
        allow_host_access=True,
    )
    await db_session.commit()

    await db_session.refresh(flow)
    assert _lab_params(flow.definition_json)["privileged"] is True
