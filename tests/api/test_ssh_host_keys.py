# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""SSH host keys an organization trusts: what steps learn and check, and the admin routes.

The internal routes run in the real app (internal token, shared test session).
The admin routes are called directly, as the other settings tests do.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import HTTPException
from sqlalchemy import select

from apps.api.auth import Principal
from apps.api.models import AuditLog, Organization, Run, SshHostKey, StepRun
from apps.api.routers import ssh_host_keys as router
from apps.api.services import ssh_host_keys as service
from apps.api.tenancy import DEFAULT_ORG_ID
from packages.core.enums import RunStatus, StepStatus
from tests.service_tokens import use_service_tokens
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_context_vars, org_ctx

INTERNAL_TOKEN = "internal-test-token"
HEADERS = {"Authorization": f"Bearer {INTERNAL_TOKEN}"}


@pytest.fixture(autouse=True)
def _internal_token(monkeypatch):
    use_service_tokens(monkeypatch, worker=INTERNAL_TOKEN)


def _ed25519() -> str:
    key = ed25519.Ed25519PrivateKey.generate().public_key()
    return key.public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()


def _ecdsa() -> str:
    key = ec.generate_private_key(ec.SECP256R1()).public_key()
    return key.public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()


async def _step(
    db,
    org_id: UUID,
    *,
    run_status: RunStatus = RunStatus.RUNNING,
    step_status: StepStatus = StepStatus.RUNNING,
) -> tuple[Run, StepRun]:
    run_id = uuid4()
    run = Run(
        id=run_id,
        org_id=org_id,
        name="backup",
        flow_version=1,
        flow_name="ops/backup",
        workflow_id=f"run-{run_id}",
        status=run_status,
    )
    step_run = StepRun(
        id=uuid4(),
        run_id=run_id,
        step_id="collect",
        name="Collect the config",
        handler="shell.run",
        sequence=1,
        status=step_status,
    )
    db.add_all([run, step_run])
    await db.commit()
    return run, step_run


async def _call(client, run: Run, step_run: StepRun, operation: str, **body: Any):
    return await client.post(
        f"/internal/runs/{run.id}/ssh-host-keys/{operation}",
        json={"step_run_id": str(step_run.id), **body},
        headers=HEADERS,
    )


async def _audits(db, event_type: str) -> list[AuditLog]:
    rows = await db.execute(select(AuditLog).where(AuditLog.event_type == event_type))
    return list(rows.scalars())


async def _keys(db) -> list[SshHostKey]:
    return list((await db.execute(select(SshHostKey))).scalars())


async def _set_mode(db, org: Organization, mode: str) -> None:
    service.store_policy(org, service.build_policy(mode))
    await db.commit()


def _admin() -> Principal:
    return Principal(
        sub="admin-1",
        username="admin",
        email=None,
        realm_roles=["admin"],
        client_roles=[],
        groups=[],
        is_service_account=False,
    )


# --- what a step checks and learns -------------------------------------------------------


@pytest.mark.asyncio
async def test_a_new_host_has_no_trusted_key_and_learns_on_first_contact(
    api_client, db_session, default_org
):
    run, step_run = await _step(db_session, default_org.id)
    key = _ed25519()

    trust = await _call(api_client, run, step_run, "trust", host="R1.Example.NET.", port=22)
    assert trust.status_code == 200, trust.text
    assert trust.json() == {
        "mode": "accept_new",
        "host": "r1.example.net",
        "port": 22,
        "keys": [],
        "exempt": False,
    }

    learned = await _call(
        api_client, run, step_run, "learn", host="r1.example.net", port=22, public_key=key
    )
    assert learned.status_code == 200, learned.text
    assert learned.json()["status"] == "learned"

    [row] = await _keys(db_session)
    assert (row.org_id, row.host, row.port, row.source) == (
        default_org.id,
        "r1.example.net",
        22,
        "learned",
    )
    assert row.public_key == key and row.key_type == "ssh-ed25519"
    assert row.fingerprint == learned.json()["fingerprint"]
    assert row.fingerprint.startswith("SHA256:")
    assert row.learned_run_id == run.id
    [audit] = await _audits(db_session, "entity.created")
    assert audit.resource_type == "ssh_host_key"
    assert audit.actor_sub == f"run:{run.id}"
    assert audit.actor_username == f"run:{run.id}/collect"

    trust = await _call(api_client, run, step_run, "trust", host="r1.example.net", port=22)
    assert trust.json()["keys"] == [
        {"key_type": "ssh-ed25519", "public_key": key, "fingerprint": row.fingerprint}
    ]


@pytest.mark.asyncio
async def test_learning_the_trusted_key_again_changes_nothing(api_client, db_session, default_org):
    run, step_run = await _step(db_session, default_org.id)
    key = _ed25519()
    first = await _call(api_client, run, step_run, "learn", host="r1", port=22, public_key=key)
    # The comment of a .pub line is dropped: the key is the same.
    again = await _call(
        api_client, run, step_run, "learn", host="R1", port=22, public_key=f"{key} root@r1"
    )

    assert first.json()["status"] == "learned"
    assert again.status_code == 200 and again.json()["status"] == "known"
    assert len(await _keys(db_session)) == 1
    assert len(await _audits(db_session, "entity.created")) == 1


@pytest.mark.asyncio
async def test_a_host_that_presents_another_key_is_refused_and_audited(
    api_client, db_session, default_org
):
    run, step_run = await _step(db_session, default_org.id)
    trusted, presented = _ed25519(), _ed25519()
    await _call(api_client, run, step_run, "learn", host="r1", port=22, public_key=trusted)

    response = await _call(
        api_client, run, step_run, "learn", host="r1", port=22, public_key=presented
    )

    assert response.status_code == 409
    [row] = await _keys(db_session)
    assert row.public_key == trusted
    assert row.fingerprint in response.json()["detail"]
    [audit] = await _audits(db_session, "run.host_key_rejected")
    assert (audit.action, audit.outcome, audit.resource_name) == ("access", "denied", "r1:22")
    assert audit.details_json["trusted_fingerprints"] == [row.fingerprint]
    assert (
        audit.details_json["presented_fingerprint"]
        == service.parse_public_key(presented).fingerprint
    )


@pytest.mark.asyncio
async def test_a_mismatch_the_worker_reports_is_audited_with_the_presented_key(
    api_client, db_session, default_org
):
    run, step_run = await _step(db_session, default_org.id)
    trusted, presented = _ed25519(), _ecdsa()
    await _call(api_client, run, step_run, "learn", host="r1", port=2222, public_key=trusted)

    response = await _call(
        api_client, run, step_run, "mismatch", host="r1", port=2222, presented_key=presented
    )

    assert response.status_code == 200, response.text
    detail = response.json()["detail"]
    fingerprint = service.parse_public_key(presented).fingerprint
    assert "r1:2222" in detail and fingerprint in detail and "forgets the old key" in detail
    [audit] = await _audits(db_session, "run.host_key_rejected")
    assert audit.details_json["presented_key_type"] == "ecdsa-sha2-nistp256"
    assert audit.details_json["presented_fingerprint"] == fingerprint
    assert audit.org_id == default_org.id


@pytest.mark.asyncio
async def test_a_mismatch_is_audited_even_without_a_usable_presented_key(
    api_client, db_session, default_org
):
    run, step_run = await _step(db_session, default_org.id)

    response = await _call(
        api_client, run, step_run, "mismatch", host="r1", port=22, presented_key="garbage"
    )

    assert response.status_code == 200, response.text
    [audit] = await _audits(db_session, "run.host_key_rejected")
    assert audit.details_json["presented_fingerprint"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["strict", "off"])
async def test_only_accept_new_learns_keys(api_client, db_session, default_org, mode):
    await _set_mode(db_session, default_org, mode)
    run, step_run = await _step(db_session, default_org.id)

    trust = await _call(api_client, run, step_run, "trust", host="r1", port=22)
    learned = await _call(
        api_client, run, step_run, "learn", host="r1", port=22, public_key=_ed25519()
    )

    assert trust.json()["mode"] == mode
    assert learned.status_code == 409
    assert await _keys(db_session) == []


@pytest.mark.asyncio
async def test_off_hands_out_no_keys(api_client, db_session, default_org):
    run, step_run = await _step(db_session, default_org.id)
    await _call(api_client, run, step_run, "learn", host="r1", port=22, public_key=_ed25519())
    await _set_mode(db_session, default_org, "off")

    trust = await _call(api_client, run, step_run, "trust", host="r1", port=22)

    assert trust.json() == {"mode": "off", "host": "r1", "port": 22, "keys": [], "exempt": False}


@pytest.mark.asyncio
async def test_keys_belong_to_the_organization_that_learned_them(
    api_client, db_session, default_org
):
    other = Organization(id=uuid4(), name="Other", slug="other", is_active=True)
    db_session.add(other)
    await db_session.commit()
    run, step_run = await _step(db_session, default_org.id)
    other_run, other_step = await _step(db_session, other.id)
    await _call(api_client, run, step_run, "learn", host="r1", port=22, public_key=_ed25519())

    trust = await _call(api_client, other_run, other_step, "trust", host="r1", port=22)
    learned = await _call(
        api_client, other_run, other_step, "learn", host="r1", port=22, public_key=_ed25519()
    )

    assert trust.json()["keys"] == []
    assert learned.json()["status"] == "learned"
    assert sorted(row.org_id for row in await _keys(db_session)) == sorted(
        [default_org.id, other.id]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_status", "step_status", "expected"),
    [
        (RunStatus.SUCCESS, StepStatus.SUCCESS, 409),
        (RunStatus.RUNNING, StepStatus.SUCCESS, 409),
    ],
)
async def test_only_a_running_step_may_call(
    api_client, db_session, default_org, run_status, step_status, expected
):
    run, step_run = await _step(
        db_session, default_org.id, run_status=run_status, step_status=step_status
    )

    response = await _call(
        api_client, run, step_run, "learn", host="r1", port=22, public_key=_ed25519()
    )

    assert response.status_code == expected
    assert await _keys(db_session) == []


@pytest.mark.asyncio
async def test_an_unknown_run_is_refused(api_client, db_session, default_org):
    _run, step_run = await _step(db_session, default_org.id)
    body = {"step_run_id": str(step_run.id), "host": "r1", "port": 22}

    unknown = await api_client.post(
        f"/internal/runs/{uuid4()}/ssh-host-keys/trust", json=body, headers=HEADERS
    )

    assert unknown.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "public_key"),
    [
        ("r1", "ssh-dss AAAAB3NzaC1kc3MAAACBAP"),
        ("r1", "ssh-ed25519 not-base64!"),
        ("r1", "ssh-ed25519"),
        ("r1 r2", None),
        ("../etc", None),
    ],
)
async def test_a_malformed_host_or_key_is_refused(
    api_client, db_session, default_org, host, public_key
):
    run, step_run = await _step(db_session, default_org.id)

    response = await _call(
        api_client, run, step_run, "learn", host=host, port=22, public_key=public_key or _ed25519()
    )

    assert response.status_code == 422
    assert await _keys(db_session) == []


def test_a_key_whose_data_names_another_type_is_refused():
    blob = _ed25519().split()[1]

    with pytest.raises(service.HostKeyError) as exc:
        service.parse_public_key(f"ssh-rsa {blob}")

    assert exc.value.status_code == 422


def test_fingerprints_match_what_ssh_tools_print():
    # A key generated for this test, and the fingerprint asyncssh (and ssh-keygen -lf)
    # computes for it.
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKb3qEEQlqntZlOQ0DG5XkrfAIgmYK56zBjnkTzV7b9V"

    parsed = service.parse_public_key(key)

    assert parsed.key_type == "ssh-ed25519"
    assert parsed.fingerprint == "SHA256:CaIx9FpBVeIVn36tfytRQ5xfnztShr4LMuF166irhzU"


def test_hosts_are_normalized_to_one_spelling():
    assert service.normalize_host(" Router1.Example.COM. ") == "router1.example.com"
    assert service.normalize_host("[2001:DB8::0001]") == "2001:db8::1"
    assert service.normalize_host("10.0.0.1") == "10.0.0.1"


# --- the admin routes --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_admin_pins_lists_and_forgets_a_key(db_session, default_org):
    key = _ed25519()
    body = router.SshHostKeyPin(host="R1", port=22, public_key=f"{key} root@r1", comment="ticket 7")

    with org_context_vars(DEFAULT_ORG_ID):
        pinned = await router.pin_ssh_host_key(body, DEFAULT_ORG_CTX, _admin(), db_session)
        listed = await router.list_ssh_host_keys(DEFAULT_ORG_CTX, None, db_session)
        with pytest.raises(HTTPException) as duplicate:
            await router.pin_ssh_host_key(body, DEFAULT_ORG_CTX, _admin(), db_session)

    assert (pinned.host, pinned.source, pinned.public_key, pinned.comment) == (
        "r1",
        "pinned",
        key,
        "ticket 7",
    )
    assert pinned.created_by == "admin"
    assert [row.id for row in listed] == [pinned.id]
    assert duplicate.value.status_code == 409
    [created] = await _audits(db_session, "entity.created")
    assert created.details_json["after"]["fingerprint"] == pinned.fingerprint

    with org_context_vars(DEFAULT_ORG_ID):
        await router.forget_ssh_host_key(pinned.id, DEFAULT_ORG_CTX, _admin(), db_session)

    assert await _keys(db_session) == []
    [deleted] = await _audits(db_session, "entity.deleted")
    assert deleted.resource_type == "ssh_host_key"
    assert deleted.details_json["before"]["fingerprint"] == pinned.fingerprint


@pytest.mark.asyncio
async def test_a_step_connects_with_a_pinned_key_in_strict_mode(
    api_client, db_session, default_org
):
    await _set_mode(db_session, default_org, "strict")
    key = _ed25519()
    with org_context_vars(DEFAULT_ORG_ID):
        await router.pin_ssh_host_key(
            router.SshHostKeyPin(host="r1", public_key=key), DEFAULT_ORG_CTX, _admin(), db_session
        )
    run, step_run = await _step(db_session, default_org.id)

    trust = await _call(api_client, run, step_run, "trust", host="r1", port=22)

    assert trust.json()["mode"] == "strict"
    assert [entry["public_key"] for entry in trust.json()["keys"]] == [key]


@pytest.mark.asyncio
async def test_an_admin_cannot_forget_another_organizations_key(db_session, default_org):
    other = Organization(id=uuid4(), name="Other", slug="other", is_active=True)
    db_session.add(other)
    await db_session.commit()
    with org_context_vars(other.id):
        pinned = await router.pin_ssh_host_key(
            router.SshHostKeyPin(host="r1", public_key=_ed25519()),
            org_ctx(other),
            _admin(),
            db_session,
        )

    with org_context_vars(DEFAULT_ORG_ID), pytest.raises(HTTPException) as exc:
        await router.forget_ssh_host_key(pinned.id, DEFAULT_ORG_CTX, _admin(), db_session)

    assert exc.value.status_code == 404
    assert len(await _keys(db_session)) == 1


@pytest.mark.asyncio
async def test_the_mode_defaults_to_accept_new_and_a_change_is_audited(db_session, default_org):
    with org_context_vars(DEFAULT_ORG_ID):
        before = await router.get_ssh_host_key_policy(DEFAULT_ORG_CTX, db_session)
        after = await router.update_ssh_host_key_policy(
            router.SshHostKeyPolicyUpdate(mode="off"), _admin(), DEFAULT_ORG_CTX, db_session
        )

    assert (before.mode, after.mode) == ("accept_new", "off")
    await db_session.refresh(default_org)
    assert service.policy_of(default_org).mode == "off"
    [audit] = await _audits(db_session, "org.updated")
    assert audit.details_json["before"] == {"ssh_host_keys": {"mode": "accept_new"}}
    assert audit.details_json["after"] == {"ssh_host_keys": {"mode": "off"}}


def test_an_unknown_stored_mode_fails_closed():
    org = Organization(settings_json={"ssh_host_keys": {"mode": "trust-everything"}})

    assert service.policy_of(org).mode == "strict"
    assert service.policy_of(Organization(settings_json={})).mode == "accept_new"
