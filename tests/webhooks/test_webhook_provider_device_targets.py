# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A webhook may name a device the way the system that owns it names it.

`related_targets` used to accept only Hegemony device UUIDs. NetBox firing an
event rule knows its own object id and has no way to learn the UUID this
platform minted, so a NetBox-triggered flow could not target the device the
event was about. A provider-scoped reference closes that.

The endpoint is public and its body is attacker-controlled once the secret
leaks, and unlike a UUID a provider reference is guessable -- `netbox:demo` plus
a small integer. So most of what is pinned here is what the resolution must
refuse to do.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.models import Device
from apps.api.services.inventory.registry import derive_provider_id
from apps.api.services.webhooks import (
    MAX_PROVIDER_DEVICE_REFS,
    _parse_related_targets,
)

PROVIDER = "netbox:demo"


async def _device(
    db: AsyncSession,
    org_id: UUID,
    *,
    external_id: str,
    name: str = "dev",
    provider_id: str = PROVIDER,
) -> Device:
    """Persist a provider-sourced device in the given organization."""
    device = Device(
        id=uuid4(),
        org_id=org_id,
        name=name,
        hostname=name,
        mgmt_host="192.0.2.10",
        platform="ios-xe",
        provider_id=provider_id,
        external_id=external_id,
    )
    db.add(device)
    await db.flush()
    return device


def _ref(external_id: str, provider_id: str = PROVIDER) -> dict[str, str]:
    """Build the provider-scoped reference form a webhook payload would send."""
    return {"provider_id": provider_id, "external_id": external_id}


async def _rejection(raw_value: dict, *, db: AsyncSession, org_id: UUID) -> str:
    """Parse and return the 400 detail, failing if the payload was accepted."""
    with pytest.raises(HTTPException) as excinfo:
        await _parse_related_targets(raw_value, db=db, org_id=org_id)
    assert excinfo.value.status_code == 400
    return str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_a_provider_reference_resolves_to_the_device_id(
    db_session: AsyncSession, default_org
) -> None:
    """Happy path: the pair the inventory sync keys on names the device."""
    device = await _device(db_session, default_org.id, external_id="101")

    parsed = await _parse_related_targets(
        {"targets": [_ref("101")]}, db=db_session, org_id=default_org.id
    )

    assert parsed == {"targets": [device.id]}


@pytest.mark.asyncio
async def test_uuids_and_provider_references_mix_in_one_role(
    db_session: AsyncSession, default_org
) -> None:
    """The UUID spelling keeps working, including alongside the new one."""
    by_ref = await _device(db_session, default_org.id, external_id="101", name="a")
    by_uuid = await _device(db_session, default_org.id, external_id="102", name="b")

    parsed = await _parse_related_targets(
        {"targets": [str(by_uuid.id), _ref("101")]},
        db=db_session,
        org_id=default_org.id,
    )

    assert parsed["targets"] == [by_uuid.id, by_ref.id]


@pytest.mark.asyncio
async def test_a_device_in_another_organization_is_never_resolved(
    db_session: AsyncSession, default_org, second_org
) -> None:
    """The tenant boundary. A guessable reference must not cross it.

    The device exists and the pair matches it exactly; only the organization
    differs. It must come back as something that resolves to nothing rather
    than as that device's id.
    """
    foreign = await _device(db_session, second_org.id, external_id="101", name="foreign")

    detail = await _rejection({"targets": [_ref("101")]}, db=db_session, org_id=default_org.id)

    assert str(foreign.id) not in detail
    assert "external_id='101'" in detail


@pytest.mark.asyncio
async def test_a_soft_deleted_device_is_not_resolved(db_session: AsyncSession, default_org) -> None:
    """Failure path: a deleted device is not a target."""
    from datetime import UTC, datetime

    device = await _device(db_session, default_org.id, external_id="101")
    device.deleted_at = datetime.now(UTC)
    await db_session.flush()

    detail = await _rejection({"targets": [_ref("101")]}, db=db_session, org_id=default_org.id)

    assert str(device.id) not in detail
    assert "external_id='101'" in detail


@pytest.mark.asyncio
async def test_an_unresolvable_reference_is_rejected_naming_it(
    db_session: AsyncSession, default_org
) -> None:
    """A miss is a 400 that repeats the reference and the role it was under.

    Run creation already rejects an unknown UUID loudly, so the provider
    spelling fails the same way rather than being dropped -- and the text
    names what the caller sent, because it is copied into the delivery journal
    and the audit entry, where a NetBox that fired before the sync caught up
    has to be diagnosable from.
    """
    detail = await _rejection(
        {"targets": [_ref("does-not-exist")]}, db=db_session, org_id=default_org.id
    )

    assert detail.startswith("related_targets names devices not in this organization's inventory")
    assert "targets: provider_id='netbox:demo' external_id='does-not-exist'" in detail


@pytest.mark.asyncio
async def test_a_partially_resolvable_payload_is_rejected_as_a_whole(
    db_session: AsyncSession, default_org
) -> None:
    """One miss rejects the request; nothing is silently narrowed."""
    await _device(db_session, default_org.id, external_id="101")

    detail = await _rejection(
        {"targets": [_ref("101"), _ref("missing")]}, db=db_session, org_id=default_org.id
    )

    assert "external_id='missing'" in detail
    assert "external_id='101'" not in detail


@pytest.mark.asyncio
async def test_the_rejection_lists_at_most_ten_references(
    db_session: AsyncSession, default_org
) -> None:
    """The detail is journaled, so the tail is counted rather than spelled out."""
    detail = await _rejection(
        {"targets": [_ref(f"missing-{n}") for n in range(12)]},
        db=db_session,
        org_id=default_org.id,
    )

    assert detail.count("external_id=") == 10
    assert detail.endswith("(and 2 more)")


@pytest.mark.asyncio
async def test_a_non_default_organization_uses_its_own_provider_id_form(
    db_session: AsyncSession, second_org
) -> None:
    """Outside the default org the provider id embeds the org: that is the id to send.

    ``{type}:{name}`` is only the default organization's form; a caller in any
    other org has to send the id as it appears on the device, and the default
    form must not resolve there.
    """
    scoped_provider = derive_provider_id("netbox", "demo", second_org.id)
    assert scoped_provider == f"netbox:demo:{second_org.id}"
    device = await _device(db_session, second_org.id, external_id="7", provider_id=scoped_provider)

    parsed = await _parse_related_targets(
        {"targets": [_ref("7", provider_id=scoped_provider)]},
        db=db_session,
        org_id=second_org.id,
    )
    assert parsed["targets"] == [device.id]

    detail = await _rejection({"targets": [_ref("7")]}, db=db_session, org_id=second_org.id)
    assert "provider_id='netbox:demo' external_id='7'" in detail


@pytest.mark.asyncio
async def test_too_many_provider_references_are_rejected(
    db_session: AsyncSession, default_org
) -> None:
    """Failure path: the reference count is bounded before any query runs.

    Each reference costs two bind parameters and the driver refuses more than
    32767 in one statement. Without this cap a body inside the request size
    limit could reach that, and the driver's error is not an HTTPException, so
    it would escape the handler and destroy the delivery journal row.
    """
    refs = [_ref(str(n)) for n in range(MAX_PROVIDER_DEVICE_REFS + 1)]

    with pytest.raises(HTTPException) as excinfo:
        await _parse_related_targets({"targets": refs}, db=db_session, org_id=default_org.id)

    assert excinfo.value.status_code == 422
    assert "provider device references" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_the_cap_counts_across_roles(db_session: AsyncSession, default_org) -> None:
    """Splitting the references over several roles must not defeat the cap."""
    half = MAX_PROVIDER_DEVICE_REFS // 2 + 1
    payload = {
        "a": [_ref(f"a{n}") for n in range(half)],
        "b": [_ref(f"b{n}") for n in range(half)],
    }

    with pytest.raises(HTTPException) as excinfo:
        await _parse_related_targets(payload, db=db_session, org_id=default_org.id)

    assert excinfo.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_ref",
    [
        {"provider_id": PROVIDER},
        {"external_id": "101"},
        {"provider_id": PROVIDER, "external_id": ""},
        {"provider_id": "", "external_id": "101"},
        {"provider_id": PROVIDER, "external_id": 101},
        {"provider_id": PROVIDER, "external_id": "101", "org_id": "sneaky"},
    ],
    ids=[
        "no-external",
        "no-provider",
        "empty-external",
        "empty-provider",
        "int-external",
        "extra-key",
    ],
)
async def test_a_malformed_reference_is_rejected(
    db_session: AsyncSession, default_org, bad_ref: dict
) -> None:
    """Failure path: shape errors are caller mistakes, safe to report.

    The extra-key case matters most: silently ignoring an unknown key would let
    a caller believe it had scoped the reference somehow.
    """
    with pytest.raises(HTTPException) as excinfo:
        await _parse_related_targets({"targets": [bad_ref]}, db=db_session, org_id=default_org.id)

    assert excinfo.value.status_code == 422


@pytest.mark.asyncio
async def test_an_over_long_identifier_is_rejected(db_session: AsyncSession, default_org) -> None:
    """Longer than its column cannot match a row, so never send it to the database."""
    with pytest.raises(HTTPException) as excinfo:
        await _parse_related_targets(
            {"targets": [_ref("x" * 1025)]}, db=db_session, org_id=default_org.id
        )

    assert excinfo.value.status_code == 422
    assert "longer than" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_an_invalid_uuid_still_fails_the_way_it_always_did(
    db_session: AsyncSession, default_org
) -> None:
    """The existing error is unchanged: a string that is not a UUID is a 422."""
    with pytest.raises(HTTPException) as excinfo:
        await _parse_related_targets(
            {"targets": ["not-a-uuid"]}, db=db_session, org_id=default_org.id
        )

    assert excinfo.value.status_code == 422
    assert "invalid UUID" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_an_absent_related_targets_key_stays_empty(
    db_session: AsyncSession, default_org
) -> None:
    """A payload with no related_targets resolves to no targets, not an error."""
    parsed = await _parse_related_targets(None, db=db_session, org_id=default_org.id)
    assert parsed == {}


@pytest.mark.asyncio
async def test_references_resolve_in_a_single_query(
    db_session: AsyncSession, default_org, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One batched lookup, not one per reference.

    A per-reference query would make the cost of a webhook body linear in what
    the caller chose to send.
    """
    for n in range(5):
        await _device(db_session, default_org.id, external_id=str(n), name=f"d{n}")

    calls = 0
    original = AsyncSession.execute

    async def counting_execute(self, *args, **kwargs):
        """Count each SELECT the resolver issues, then run it unchanged."""
        nonlocal calls
        calls += 1
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", counting_execute)

    parsed = await _parse_related_targets(
        {"targets": [_ref(str(n)) for n in range(5)]},
        db=db_session,
        org_id=default_org.id,
    )

    assert len(parsed["targets"]) == 5
    assert calls == 1


@pytest.mark.asyncio
async def test_the_total_number_of_targets_is_capped_before_any_query(
    db_session: AsyncSession, default_org, monkeypatch: pytest.MonkeyPatch
) -> None:
    """UUIDs count too: every target is one bind parameter in the run's lookup.

    A run may not have more targets than inventory_max_run_targets anyway, and
    past the driver's parameter limit the failure would not be an
    HTTPException, so it would escape the handler and take the delivery
    journal row with it.
    """
    from packages.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "inventory_max_run_targets", 3)

    with pytest.raises(HTTPException) as excinfo:
        await _parse_related_targets(
            {"targets": [str(uuid4()) for _ in range(4)]}, db=db_session, org_id=default_org.id
        )

    assert excinfo.value.status_code == 422
    assert "more than 3 targets" in str(excinfo.value.detail)

    parsed = await _parse_related_targets(
        {"a": [str(uuid4()), str(uuid4())], "b": [str(uuid4())]},
        db=db_session,
        org_id=default_org.id,
    )
    assert sum(len(v) for v in parsed.values()) == 3
