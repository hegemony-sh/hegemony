# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A changed SSH host key: a member accepts it from the run, or an admin exempts the host.

The internal routes run in the real app (internal token, shared test session).
The organization's routes are called directly, as in ``test_ssh_host_keys``.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select

from apps.api.auth import Principal
from apps.api.models import Organization, SshHostKeyExemption, SshHostKeyRefusal
from apps.api.routers import ssh_host_keys as router
from apps.api.services import ssh_host_keys as service
from apps.api.tenancy import DEFAULT_ORG_ID, DEFAULT_ORG_NAME, DEFAULT_ORG_SLUG, OrgContext
from tests.api.test_ssh_host_keys import (
    INTERNAL_TOKEN,
    _admin,
    _audits,
    _call,
    _ed25519,
    _keys,
    _set_mode,
    _step,
)
from tests.service_tokens import use_service_tokens
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_context_vars


@pytest.fixture(autouse=True)
def _internal_token(monkeypatch):
    use_service_tokens(monkeypatch, worker=INTERNAL_TOKEN)


OPERATOR_CTX = OrgContext(
    org_id=DEFAULT_ORG_ID,
    org_slug=DEFAULT_ORG_SLUG,
    org_name=DEFAULT_ORG_NAME,
    role="operator",
    is_platform_admin=False,
)


def _operator() -> Principal:
    return Principal(
        sub="operator-1",
        username="alice",
        email=None,
        realm_roles=[],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


async def _refused(api_client, db_session, org, *, host: str = "r1", port: int = 22):
    """A host that learned one key and was then refused for another: (old, new, run)."""
    old, new = _ed25519(), _ed25519()
    run, step_run = await _step(db_session, org.id)
    learned = await _call(api_client, run, step_run, "learn", host=host, port=port, public_key=old)
    assert learned.status_code == 200, learned.text
    mismatch = await _call(
        api_client, run, step_run, "mismatch", host=host, port=port, presented_key=new
    )
    assert mismatch.status_code == 200, mismatch.text
    return old, new, run


async def _refusals(db) -> list[SshHostKeyRefusal]:
    return list((await db.execute(select(SshHostKeyRefusal))).scalars())


def _accept(host: str, fingerprint: str) -> router.SshHostKeyAccept:
    return router.SshHostKeyAccept(host=host, port=22, fingerprint=fingerprint)


# --- the key a host was refused for ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_refused_host_keeps_the_last_key_it_presented(api_client, db_session, default_org):
    _old, new, run = await _refused(api_client, db_session, default_org)
    newer = _ed25519()
    run2, step_run2 = await _step(db_session, default_org.id)
    await _call(api_client, run2, step_run2, "mismatch", host="R1", port=22, presented_key=newer)

    with org_context_vars(DEFAULT_ORG_ID):
        [listed] = await router.list_refused_ssh_host_keys(DEFAULT_ORG_CTX, None, db_session)

    # One row per host and port: the latest key replaces the one before.
    assert (listed.host, listed.public_key, listed.run_id) == ("r1", newer, run2.id)
    assert listed.step_id == "collect"
    assert listed.fingerprint == service.parse_public_key(newer).fingerprint
    assert new != newer and run != run2


@pytest.mark.asyncio
async def test_a_mismatch_without_a_presented_key_keeps_nothing(
    api_client, db_session, default_org
):
    run, step_run = await _step(db_session, default_org.id)
    await _call(api_client, run, step_run, "learn", host="r1", port=22, public_key=_ed25519())

    await _call(api_client, run, step_run, "mismatch", host="r1", port=22, presented_key=None)

    assert await _refusals(db_session) == []


@pytest.mark.asyncio
async def test_an_operator_accepts_the_key_a_host_was_refused_for(
    api_client, db_session, default_org
):
    old, new, run = await _refused(api_client, db_session, default_org)
    fingerprint = service.parse_public_key(new).fingerprint

    with org_context_vars(DEFAULT_ORG_ID):
        accepted = await router.accept_ssh_host_key(
            _accept("R1", fingerprint), OPERATOR_CTX, _operator(), db_session
        )

    assert (accepted.host, accepted.public_key, accepted.source) == ("r1", new, "accepted")
    assert (accepted.created_by, accepted.learned_run_id) == ("alice", run.id)
    assert [key.public_key for key in await _keys(db_session)] == [new]
    assert await _refusals(db_session) == []
    [audit] = await _audits(db_session, "entity.updated")
    assert audit.resource_type == "ssh_host_key"
    assert audit.actor_username == "alice"
    assert [key["fingerprint"] for key in audit.details_json["before"]["keys"]] == [
        service.parse_public_key(old).fingerprint
    ]
    assert audit.details_json["after"]["fingerprint"] == fingerprint

    # The next connection is checked against the accepted key.
    run2, step_run2 = await _step(db_session, default_org.id)
    trust = await _call(api_client, run2, step_run2, "trust", host="r1", port=22)
    assert [entry["public_key"] for entry in trust.json()["keys"]] == [new]


@pytest.mark.asyncio
async def test_nothing_is_accepted_when_the_host_presented_another_key_since(
    api_client, db_session, default_org
):
    old, _new, _run = await _refused(api_client, db_session, default_org)

    with org_context_vars(DEFAULT_ORG_ID), pytest.raises(HTTPException) as exc:
        await router.accept_ssh_host_key(
            _accept("r1", "SHA256:not-the-refused-key"), OPERATOR_CTX, _operator(), db_session
        )

    assert exc.value.status_code == 409
    assert [key.public_key for key in await _keys(db_session)] == [old]
    assert len(await _refusals(db_session)) == 1


@pytest.mark.asyncio
async def test_in_strict_mode_only_a_member_who_may_pin_accepts(
    api_client, db_session, default_org
):
    _old, new, _run = await _refused(api_client, db_session, default_org)
    await _set_mode(db_session, default_org, "strict")
    fingerprint = service.parse_public_key(new).fingerprint

    with org_context_vars(DEFAULT_ORG_ID):
        with pytest.raises(HTTPException) as exc:
            await router.accept_ssh_host_key(
                _accept("r1", fingerprint), OPERATOR_CTX, _operator(), db_session
            )
        accepted = await router.accept_ssh_host_key(
            _accept("r1", fingerprint), DEFAULT_ORG_CTX, _admin(), db_session
        )

    assert exc.value.status_code == 403
    assert accepted.public_key == new


@pytest.mark.asyncio
async def test_pinning_the_refused_key_settles_the_refusal(api_client, db_session, default_org):
    _old, new, _run = await _refused(api_client, db_session, default_org)

    with org_context_vars(DEFAULT_ORG_ID):
        await router.pin_ssh_host_key(
            router.SshHostKeyPin(host="r1", public_key=new), DEFAULT_ORG_CTX, _admin(), db_session
        )

    assert await _refusals(db_session) == []


# --- exempt hosts ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_exempt_host_may_change_its_key_and_the_change_is_audited(
    api_client, db_session, default_org
):
    old, new, _run = await _refused(api_client, db_session, default_org)

    with org_context_vars(DEFAULT_ORG_ID):
        exemption = await router.exempt_ssh_host(
            router.SshHostKeyExemptionCreate(host="R1.", comment="lab, rebuilt daily"),
            DEFAULT_ORG_CTX,
            _admin(),
            db_session,
        )
        listed = await router.list_ssh_host_key_exemptions(DEFAULT_ORG_CTX, None, db_session)

    assert (exemption.host, exemption.port, exemption.created_by) == ("r1", 22, "admin")
    assert [row.id for row in listed] == [exemption.id]
    # Nothing is left to accept: the next connection stores the key the host presents.
    assert await _refusals(db_session) == []
    [created] = [
        audit
        for audit in await _audits(db_session, "entity.created")
        if audit.resource_type == "ssh_host_key_exemption"
    ]
    assert created.details_json["after"]["comment"] == "lab, rebuilt daily"

    run, step_run = await _step(db_session, default_org.id)
    trust = await _call(api_client, run, step_run, "trust", host="r1", port=22)
    assert trust.json()["exempt"] is True
    learned = await _call(api_client, run, step_run, "learn", host="r1", port=22, public_key=new)

    assert learned.status_code == 200, learned.text
    assert learned.json() == {
        "status": "changed",
        "fingerprint": service.parse_public_key(new).fingerprint,
        "replaced": [service.parse_public_key(old).fingerprint],
    }
    [stored] = await _keys(db_session)
    assert (stored.public_key, stored.source, stored.learned_run_id) == (new, "learned", run.id)
    [replaced] = await _audits(db_session, "run.host_key_replaced")
    assert replaced.resource_type == "ssh_host_key"
    assert replaced.details_json["exempt"] is True

    again = await _call(api_client, run, step_run, "learn", host="r1", port=22, public_key=new)
    assert again.json()["status"] == "known"


@pytest.mark.asyncio
async def test_strict_lets_an_exempt_host_store_its_first_key(api_client, db_session, default_org):
    await _set_mode(db_session, default_org, "strict")
    with org_context_vars(DEFAULT_ORG_ID):
        await router.exempt_ssh_host(
            router.SshHostKeyExemptionCreate(host="lab-1"), DEFAULT_ORG_CTX, _admin(), db_session
        )
    run, step_run = await _step(db_session, default_org.id)

    learned = await _call(
        api_client, run, step_run, "learn", host="lab-1", port=22, public_key=_ed25519()
    )

    assert learned.json()["status"] == "learned"


@pytest.mark.asyncio
async def test_off_says_no_host_is_exempt(api_client, db_session, default_org):
    with org_context_vars(DEFAULT_ORG_ID):
        await router.exempt_ssh_host(
            router.SshHostKeyExemptionCreate(host="r1"), DEFAULT_ORG_CTX, _admin(), db_session
        )
    await _set_mode(db_session, default_org, "off")
    run, step_run = await _step(db_session, default_org.id)

    trust = await _call(api_client, run, step_run, "trust", host="r1", port=22)

    assert trust.json()["exempt"] is False


@pytest.mark.asyncio
async def test_removing_the_exemption_checks_the_key_stored_last(
    api_client, db_session, default_org
):
    with org_context_vars(DEFAULT_ORG_ID):
        exemption = await router.exempt_ssh_host(
            router.SshHostKeyExemptionCreate(host="r1"), DEFAULT_ORG_CTX, _admin(), db_session
        )
        with pytest.raises(HTTPException) as twice:
            await router.exempt_ssh_host(
                router.SshHostKeyExemptionCreate(host="r1"), DEFAULT_ORG_CTX, _admin(), db_session
            )
    run, step_run = await _step(db_session, default_org.id)
    await _call(api_client, run, step_run, "learn", host="r1", port=22, public_key=_ed25519())

    with org_context_vars(DEFAULT_ORG_ID):
        await router.unexempt_ssh_host(exemption.id, DEFAULT_ORG_CTX, _admin(), db_session)
    refused = await _call(
        api_client, run, step_run, "learn", host="r1", port=22, public_key=_ed25519()
    )

    assert twice.value.status_code == 409
    assert refused.status_code == 409
    [deleted] = await _audits(db_session, "entity.deleted")
    assert deleted.resource_type == "ssh_host_key_exemption"
    rows = (await db_session.execute(select(SshHostKeyExemption))).scalars().all()
    assert list(rows) == []


@pytest.mark.asyncio
async def test_an_exemption_belongs_to_one_organization(api_client, db_session, default_org):
    other = Organization(id=uuid4(), name="Other", slug="other", is_active=True)
    db_session.add(other)
    await db_session.commit()
    with org_context_vars(DEFAULT_ORG_ID):
        exemption = await router.exempt_ssh_host(
            router.SshHostKeyExemptionCreate(host="r1"), DEFAULT_ORG_CTX, _admin(), db_session
        )
    run, step_run = await _step(db_session, other.id)

    trust = await _call(api_client, run, step_run, "trust", host="r1", port=22)

    assert trust.json()["exempt"] is False
    with org_context_vars(other.id), pytest.raises(HTTPException) as exc:
        from tests.tenancy_helpers import org_ctx

        await router.unexempt_ssh_host(exemption.id, org_ctx(other), _admin(), db_session)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_an_exemption_removed_while_a_step_waits_for_the_host_is_not_used(
    api_client, db_session, default_org, monkeypatch
):
    old = _ed25519()
    run, step_run = await _step(db_session, default_org.id)
    await _call(api_client, run, step_run, "learn", host="r1", port=22, public_key=old)
    with org_context_vars(DEFAULT_ORG_ID):
        await router.exempt_ssh_host(
            router.SshHostKeyExemptionCreate(host="r1"), DEFAULT_ORG_CTX, _admin(), db_session
        )
    hold_host = service._lock_host

    async def removed_while_waiting(db, org_id, host, port):
        # An admin removes the exemption while the step waits for the host's lock.
        await db.execute(delete(SshHostKeyExemption))
        await hold_host(db, org_id, host, port)

    monkeypatch.setattr(service, "_lock_host", removed_while_waiting)

    refused = await _call(
        api_client, run, step_run, "learn", host="r1", port=22, public_key=_ed25519()
    )

    assert refused.status_code == 409
    assert [key.public_key for key in await _keys(db_session)] == [old]


@pytest.mark.asyncio
async def test_a_key_refused_by_a_first_contact_race_can_be_accepted(
    api_client, db_session, default_org
):
    first, second = _ed25519(), _ed25519()
    run, step_run = await _step(db_session, default_org.id)
    await _call(api_client, run, step_run, "learn", host="r1", port=22, public_key=first)

    # Another step met the host at the same moment and was handed another key.
    raced = await _call(api_client, run, step_run, "learn", host="r1", port=22, public_key=second)
    fingerprint = service.parse_public_key(second).fingerprint
    with org_context_vars(DEFAULT_ORG_ID):
        accepted = await router.accept_ssh_host_key(
            _accept("r1", fingerprint), OPERATOR_CTX, _operator(), db_session
        )

    assert raced.status_code == 409
    assert accepted.public_key == second
