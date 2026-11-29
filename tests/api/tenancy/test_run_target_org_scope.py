# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Server-derived run creation must confine device targets to the run's org.

Webhook-, schedule-, and nested-triggered runs execute with the ORM tenancy
net INERT: they run with ``current_org_id`` UNSCOPED and pass ``run_org_id``
explicitly. The public webhook endpoint additionally takes ``related_targets``
straight from the (attacker-controlled) request body. So the device lookup in
``_prepare_run_request_payload`` must scope itself to ``run_org_id`` — otherwise
a device id from another org is loaded into the run (persisted as RunTarget
rows and streamed into the workflow input). This guards that regression.
"""

from uuid import uuid4

import pytest
from fastapi import HTTPException

from apps.api.models import Device
from apps.api.services.runs import _prepare_run_request_payload


def _make_device(org_id, name):
    return Device(
        id=uuid4(),
        name=name,
        hostname=name,
        mgmt_host="10.0.0.10",
        mgmt_ips=["10.0.0.10"],
        platform="ios-xe",
        org_id=org_id,
    )


async def _resolve(db_session, run_org_id, related_targets):
    # No current_org_id / shared_org_id set — exactly the server-derived path
    # (webhook/schedule/nested) where the SELECT net does nothing and
    # run_org_id is the only tenant boundary on the device lookup.
    return await _prepare_run_request_payload(
        db_session,
        contract=None,
        related_targets=related_targets,
        params={},
        created_by="webhook",
        user_subject=None,
        user_roles=None,
        run_id=uuid4(),
        flow_id=uuid4(),
        run_org_id=run_org_id,
    )


@pytest.mark.asyncio
async def test_server_derived_run_rejects_cross_org_device_target(
    db_session, default_org, second_org
):
    """A foreign-org device id is never loaded: it drops out of the scoped
    lookup and trips the existing unknown-device guard as a clean 400 —
    instead of being silently targeted across the tenant boundary."""
    own = _make_device(default_org.id, "own-dev")
    foreign = _make_device(second_org.id, "foreign-dev")
    db_session.add_all([own, foreign])
    await db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        await _resolve(db_session, default_org.id, {"targets": [own.id, foreign.id]})
    assert exc_info.value.status_code == 400
    assert "unknown device" in str(exc_info.value.detail).lower()
    assert str(foreign.id) in str(exc_info.value.detail)
    assert str(own.id) not in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_server_derived_run_keeps_own_org_device_target(db_session, default_org, second_org):
    """The scoping does not over-reject: the run's own-org device resolves
    normally on the same server-derived path."""
    own = _make_device(default_org.id, "own-dev")
    db_session.add(own)
    await db_session.commit()

    (_targets, _params, related_devices_map, *_rest) = await _resolve(
        db_session, default_org.id, {"targets": [own.id]}
    )
    assert own.id in related_devices_map


@pytest.mark.asyncio
async def test_server_derived_run_admits_shared_org_device_target(db_session, default_org):
    """A designated shared org's device is targetable from a consumer org even
    on the server-derived path, where the shared_org_id ContextVar is unset —
    resolution goes through resolve_shared_org_id, not the read fallback."""
    from apps.api.models import Organization

    shared = Organization(id=uuid4(), slug="shared", name="Shared", is_active=True, is_shared=True)
    db_session.add(shared)
    await db_session.flush()
    own = _make_device(default_org.id, "own-dev")
    shared_dev = _make_device(shared.id, "shared-dev")
    db_session.add_all([own, shared_dev])
    await db_session.commit()

    (_targets, _params, related_devices_map, *_rest) = await _resolve(
        db_session, default_org.id, {"targets": [own.id, shared_dev.id]}
    )
    assert own.id in related_devices_map
    assert shared_dev.id in related_devices_map
