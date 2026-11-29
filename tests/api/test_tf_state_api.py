# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The managed-state HTTP backend as the tools use it, through the real middleware.

OpenTofu and Terraform send HTTP Basic credentials, so the two backend paths
accept a PAT or a run step's token as the password, and nothing else does.
A run token reaches only its own state, and dies with its run.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.engine import Engine

from apps.api.auth import permissions as permissions_module
from apps.api.models import AuditLog, PersonalAccessToken, Run, RunAccessToken, TfState
from apps.api.services import api_tokens as pat_svc
from packages.core import get_settings
from packages.core.enums import RunStatus
from tests.service_tokens import use_service_tokens

INTERNAL_TOKEN = "internal-test-token"


@pytest.fixture(autouse=True)
def _auth_and_key(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "auth_disabled", False)
    use_service_tokens(monkeypatch, worker=INTERNAL_TOKEN)
    monkeypatch.setattr(
        settings, "tf_state_encryption_key", base64.b64encode(os.urandom(32)).decode()
    )
    monkeypatch.setattr(settings, "tf_state_key_backend", "")
    monkeypatch.setattr(settings, "run_token_end_grace_seconds", 600)


async def _pat(db, *, scopes: list[str], org_id: UUID, user: str = "alice") -> str:
    plaintext, token_hash, display = pat_svc.generate_token()
    db.add(
        PersonalAccessToken(
            id=uuid4(),
            org_id=org_id,
            user_username=user,
            name="laptop",
            token_hash=token_hash,
            display_prefix=display,
            scopes=scopes,
            issued_by_username="admin",
        )
    )
    await db.commit()
    return plaintext


def _basic(password: str, username: str = "tofu") -> dict[str, str]:
    raw = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _state(serial: int, marker: str = "") -> bytes:
    return json.dumps(
        {
            "version": 4,
            "serial": serial,
            "lineage": "lin-1",
            "outputs": {"m": {"value": marker, "type": "string"}},
            "resources": [],
        }
    ).encode()


def _lock_info(lock_id: str) -> dict:
    return {
        "ID": lock_id,
        "Operation": "OperationTypeApply",
        "Info": "",
        "Who": "tofu@laptop",
        "Version": "1.12.6",
        "Created": "2026-09-27T10:00:00Z",
        "Path": "",
    }


async def _run(db, org_id: UUID, status: RunStatus = RunStatus.RUNNING) -> Run:
    run_id = uuid4()
    run = Run(
        id=run_id,
        org_id=org_id,
        name="nightly",
        flow_version=1,
        flow_name="IaC",
        workflow_id=f"run-{run_id}",
        status=status,
    )
    db.add(run)
    await db.commit()
    return run


async def _mint(api_client, run: Run, name: str = "core"):
    return await api_client.post(
        f"/internal/runs/{run.id}/tf-state-access",
        json={"step_id": "plan", "state_name": name, "ttl_seconds": 600},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )


@pytest.mark.asyncio
async def test_a_laptop_plans_and_applies_with_a_pat(api_client, db_session, default_org):
    token = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    auth = _basic(token)

    response = await api_client.get("/tf-states/core/state", headers=auth)

    assert response.status_code == 204
    response = await api_client.post("/tf-states/core/lock", json=_lock_info("L1"), headers=auth)
    assert response.status_code == 200
    stored = await api_client.post(
        "/tf-states/core/state?ID=L1", content=_state(1, "a"), headers=auth
    )
    assert stored.status_code == 200, stored.text
    got = await api_client.get("/tf-states/core/state", headers=auth)
    assert got.status_code == 200 and got.content == _state(1, "a")
    unlocked = await api_client.request(
        "DELETE", "/tf-states/core/lock", content=json.dumps(_lock_info("L1")), headers=auth
    )
    assert unlocked.status_code == 200, unlocked.text

    listed = await api_client.get("/tf-states", headers=_bearer(token))
    assert listed.status_code == 200, listed.text
    [row] = listed.json()
    assert row["name"] == "core" and row["latest_version"] == 1 and row["lock"] is None
    versions = (await api_client.get("/tf-states/core/versions", headers=_bearer(token))).json()
    assert [(v["version"], v["serial"], v["source"]) for v in versions] == [(1, 1, "user")]

    audit = (
        (await db_session.execute(select(AuditLog).where(AuditLog.resource_type == "tf_state")))
        .scalars()
        .all()
    )
    # The lock taken, the version written and the lock released, in that order.
    assert [entry.action for entry in audit] == ["lock", "update", "unlock"]
    assert {entry.actor_auth_method for entry in audit} == {"pat"}
    assert audit[2].details_json["force"] is False


@pytest.mark.asyncio
async def test_a_second_locker_gets_the_holder_back(api_client, db_session, default_org):
    token = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    bob = await _pat(db_session, scopes=["editor"], org_id=default_org.id, user="bob")
    await api_client.post("/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(token))
    conflict = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("L2"), headers=_basic(token)
    )
    assert conflict.status_code == 423
    assert conflict.json()["ID"] == "L1"
    assert conflict.json()["Info"].startswith("Locked in Hegemony by alice since ")
    locked_write = await api_client.post(
        "/tf-states/core/state", content=_state(1), headers=_basic(bob)
    )
    assert locked_write.status_code == 423
    # The holder may save without the lock ID (a save outside the locked operation).
    own_write = await api_client.post(
        "/tf-states/core/state", content=_state(1), headers=_basic(token)
    )
    assert own_write.status_code == 200, own_write.text


@pytest.mark.asyncio
async def test_basic_auth_is_refused_outside_the_backend(api_client, db_session, default_org):
    token = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    response = await api_client.get("/tf-states", headers=_basic(token))
    assert response.status_code == 401
    response = await api_client.get("/variables", headers=_basic(token))
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_viewers_see_metadata_but_not_state(api_client, db_session, default_org):
    viewer = await _pat(db_session, scopes=["viewer"], org_id=default_org.id)
    response = await api_client.get("/tf-states", headers=_bearer(viewer))
    assert response.status_code == 200
    response = await api_client.get("/tf-states/core/state", headers=_basic(viewer))
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_operators_run_flows_but_neither_read_nor_write_state(
    api_client, db_session, default_org
):
    """State is flow building: tf_state:read and tf_state:write default to editor."""
    editor = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    operator = await _pat(db_session, scopes=["operator"], org_id=default_org.id, user="bob")
    response = await api_client.post(
        "/tf-states/core/state", content=_state(1), headers=_basic(editor)
    )
    assert response.status_code == 200, response.text

    response = await api_client.get("/tf-states", headers=_bearer(operator))
    assert response.status_code == 200
    response = await api_client.get("/tf-states/core/state", headers=_basic(operator))
    assert response.status_code == 403
    response = await api_client.post(
        "/tf-states/core/state", content=_state(2), headers=_basic(operator)
    )
    assert response.status_code == 403
    response = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(operator)
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_force_unlock_needs_admin_and_is_audited(api_client, db_session, default_org):
    editor = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    await api_client.post("/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(editor))

    forced = await api_client.request(
        "DELETE", "/tf-states/core/lock", content=json.dumps({"ID": "L1"}), headers=_basic(editor)
    )
    assert forced.status_code == 403
    forced = await api_client.request("DELETE", "/tf-states/core/lock", headers=_basic(admin))
    assert forced.status_code == 200, forced.text

    unlocks = (
        (
            await db_session.execute(
                select(AuditLog).where(AuditLog.action == "unlock").order_by(AuditLog.ts)
            )
        )
        .scalars()
        .all()
    )
    # The editor's refused attempt is on record too, as a denial.
    assert [(e.outcome, e.details_json.get("force")) for e in unlocks] == [
        ("denied", None),
        ("success", True),
    ]
    assert unlocks[0].details_json["status_code"] == 403
    assert all(entry.resource_name == "core" for entry in unlocks)


@pytest.mark.asyncio
async def test_only_the_holder_unlocks_without_admin(api_client, db_session, default_org):
    """Knowing a lock's ID (the state list and every conflict show it) is not enough."""
    bob = await _pat(db_session, scopes=["editor"], org_id=default_org.id, user="bob")
    alice = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    unlock_body = json.dumps(_lock_info("L1"))
    await api_client.post("/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(bob))

    response = await api_client.request(
        "DELETE", "/tf-states/core/lock", content=unlock_body, headers=_basic(alice)
    )
    assert response.status_code == 403
    response = await api_client.request(
        "DELETE", "/tf-states/core/lock", content=unlock_body, headers=_basic(bob)
    )
    assert response.status_code == 200, response.text
    audited = (
        (
            await db_session.execute(
                select(AuditLog).where(AuditLog.action == "unlock").order_by(AuditLog.ts)
            )
        )
        .scalars()
        .all()
    )
    # Alice's refusal and Bob's own release: not a force unlock.
    assert [(e.outcome, e.details_json.get("force")) for e in audited] == [
        ("denied", None),
        ("success", False),
    ]

    await api_client.post("/tf-states/core/lock", json=_lock_info("L2"), headers=_basic(bob))
    response = await api_client.request(
        "DELETE",
        "/tf-states/core/lock",
        content=json.dumps(_lock_info("L2")),
        headers=_basic(admin),
    )
    assert response.status_code == 200, response.text
    entry = (
        (
            await db_session.execute(
                select(AuditLog).where(AuditLog.action == "unlock").order_by(AuditLog.ts.desc())
            )
        )
        .scalars()
        .first()
    )
    assert entry is not None and entry.details_json["force"] is True


@pytest.mark.asyncio
async def test_only_the_holder_writes_or_retakes_a_lock(api_client, db_session, default_org):
    """A lock ID from a conflict or the state list lets no other writer in."""
    alice = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    bob = await _pat(db_session, scopes=["editor"], org_id=default_org.id, user="bob")
    locked = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(alice)
    )
    assert locked.status_code == 200
    wrote = await api_client.post(
        "/tf-states/core/state?ID=L1", content=_state(1), headers=_basic(alice)
    )
    assert wrote.status_code == 200, wrote.text

    conflict = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("B1"), headers=_basic(bob)
    )
    assert conflict.status_code == 423
    assert conflict.json()["ID"] == "L1"
    retaken = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(bob)
    )
    assert retaken.status_code == 423
    stolen = await api_client.post(
        "/tf-states/core/state?ID=L1", content=_state(2, "bob"), headers=_basic(bob)
    )
    assert stolen.status_code == 423

    # The holder's own retries still work.
    retried = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(alice)
    )
    assert retried.status_code == 200
    wrote = await api_client.post(
        "/tf-states/core/state?ID=L1", content=_state(2, "alice"), headers=_basic(alice)
    )
    assert wrote.status_code == 200, wrote.text
    current = await api_client.get("/tf-states/core/state", headers=_basic(alice))
    assert current.content == _state(2, "alice")


async def _grant(api_client, run_id, step_id: str = "apply") -> dict:
    minted = await api_client.post(
        f"/internal/runs/{run_id}/tf-state-access",
        json={"step_id": step_id, "state_name": "core", "ttl_seconds": 600},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert minted.status_code == 200, minted.text
    return minted.json()


async def _close(api_client, run_id, grant: dict) -> None:
    closed = await api_client.delete(
        f"/internal/runs/{run_id}/tf-state-access/{grant['token_id']}",
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert closed.status_code == 204


@pytest.mark.asyncio
async def test_an_earlier_attempts_cleanup_keeps_a_later_attempts_lock(
    api_client, db_session, default_org, caplog
):
    """Locks belong to the token that took them, not to the step."""
    caplog.set_level(logging.INFO, logger="apps.api")
    run_id = (await _run(db_session, default_org.id)).id
    first = await _grant(api_client, run_id)
    second = await _grant(api_client, run_id)  # a retried attempt of the same step
    first_auth = _basic(first["token"], first["username"])
    second_auth = _basic(second["token"], second["username"])
    locked = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("new-attempt"), headers=second_auth
    )
    assert locked.status_code == 200

    # The overlapping earlier attempt cannot write under the later one's lock.
    stolen = await api_client.post(
        "/tf-states/core/state?ID=new-attempt", content=_state(1), headers=first_auth
    )
    assert stolen.status_code == 423
    # Its cleanup, late and repeated, leaves that lock alone.
    await _close(api_client, run_id, first)
    await _close(api_client, run_id, first)
    state = (await db_session.execute(select(TfState))).scalar_one()
    await db_session.refresh(state)
    assert state.lock_id == "new-attempt"
    wrote = await api_client.post(
        "/tf-states/core/state?ID=new-attempt", content=_state(1), headers=second_auth
    )
    assert wrote.status_code == 200, wrote.text

    await _close(api_client, run_id, second)
    await db_session.refresh(state)
    assert state.lock_id is None
    # The grant and the release name the token, the step and the state.
    issued = [r for r in caplog.records if "issued" in r.getMessage()]
    assert [r.token_id for r in issued] == [first["token_id"], second["token_id"]]
    [released] = [r for r in caplog.records if "Released the lock" in r.getMessage()]
    assert (released.token_id, released.step_id, released.tf_states) == (
        second["token_id"],
        "apply",
        ["core"],
    )


@pytest.mark.asyncio
async def test_a_force_unlock_must_name_the_current_lock(api_client, db_session, default_org):
    """An unlock meant for a stale lock never frees the lock that replaced it."""
    bob = await _pat(db_session, scopes=["editor"], org_id=default_org.id, user="bob")
    admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    await api_client.post("/tf-states/core/lock", json=_lock_info("new-lock"), headers=_basic(bob))

    stale = await api_client.request(
        "DELETE",
        "/tf-states/core/lock",
        content=json.dumps({"ID": "old-lock"}),
        headers=_basic(admin),
    )
    assert stale.status_code == 409
    assert stale.json()["ID"] == "new-lock"
    # Naming the current lock releases it, holder or not.
    named = await api_client.request(
        "DELETE",
        "/tf-states/core/lock",
        content=json.dumps({"ID": "new-lock"}),
        headers=_basic(admin),
    )
    assert named.status_code == 200
    state = (await db_session.execute(select(TfState))).scalar_one()
    await db_session.refresh(state)
    assert state.lock_id is None

    relocked = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("newer"), headers=_basic(bob)
    )
    assert relocked.status_code == 200
    # No body at all is the deliberate "whatever is held" force unlock.
    forced = await api_client.request("DELETE", "/tf-states/core/lock", headers=_basic(admin))
    assert forced.status_code == 200
    state = (await db_session.execute(select(TfState))).scalar_one()
    await db_session.refresh(state)
    assert state.lock_id is None


@pytest.mark.asyncio
async def test_states_are_invisible_to_other_orgs(api_client, db_session, default_org, second_org):
    mine = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    theirs = await _pat(db_session, scopes=["admin"], org_id=second_org.id)
    await api_client.post("/tf-states/core/state", content=_state(1), headers=_basic(mine))

    response = await api_client.get("/tf-states/core", headers=_bearer(theirs))

    assert response.status_code == 404
    response = await api_client.get("/tf-states/core/state", headers=_basic(theirs))
    assert response.status_code == 204


@pytest.mark.asyncio
async def test_a_run_token_reaches_only_its_state_and_dies_with_its_run(
    api_client, db_session, default_org
):
    run = await _run(db_session, default_org.id)
    grant_run_id = run.id
    minted = await _mint(api_client, run)
    assert minted.status_code == 200, minted.text
    grant = minted.json()
    assert grant["state_path"] == "/tf-states/core/state"
    assert grant["lock_path"] == "/tf-states/core/lock"
    auth = _basic(grant["token"], grant["username"])

    response = await api_client.get("/tf-states/core/state", headers=auth)

    assert response.status_code == 204
    response = await api_client.get("/tf-states/edge/state", headers=auth)
    assert response.status_code == 403
    response = await api_client.get("/tf-states", headers=auth)
    assert response.status_code == 401
    response = await api_client.get("/tf-states", headers=_bearer(grant["token"]))
    assert response.status_code == 401
    locked = await api_client.post("/tf-states/core/lock", json=_lock_info("L1"), headers=auth)
    assert locked.status_code == 200
    stored = await api_client.post("/tf-states/core/state?ID=L1", content=_state(1), headers=auth)
    assert stored.status_code == 200, stored.text
    audit = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.resource_type == "tf_state", AuditLog.action == "update"
            )
        )
    ).scalar_one()
    assert audit.actor_auth_method == "run_token"
    assert str(run.id) in json.dumps(audit.details_json)

    ended = await api_client.patch(
        f"/internal/runs/{run.id}",
        json={"status": "CANCELLED"},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert ended.status_code == 200, ended.text
    # The run is over, but its step may still be stopping: it keeps its lock
    # and can still save its state, and nobody else can take the lock.
    stored = await api_client.post("/tf-states/core/state?ID=L1", content=_state(2), headers=auth)
    assert stored.status_code == 200, stored.text
    pat = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    taken = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("L2"), headers=_basic(pat)
    )
    assert taken.status_code == 423
    token = (await db_session.execute(select(RunAccessToken))).scalar_one()
    await db_session.refresh(token)
    assert token.expires_at.replace(tzinfo=UTC) <= datetime.now(UTC) + timedelta(seconds=600)

    # The worker reports the step's container gone: the lock and the token go.
    closed = await api_client.delete(
        f"/internal/runs/{grant_run_id}/tf-state-access/{grant['token_id']}",
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert closed.status_code == 204
    state = (await db_session.execute(select(TfState))).scalar_one()
    await db_session.refresh(state)
    assert state.lock_id is None
    response = await api_client.get("/tf-states/core/state", headers=auth)
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_without_a_grace_period_a_run_token_dies_with_its_run(
    api_client, db_session, default_org, monkeypatch
):
    monkeypatch.setattr(get_settings(), "run_token_end_grace_seconds", 0)
    run = await _run(db_session, default_org.id)
    run_id = run.id
    grant = (await _mint(api_client, run)).json()
    auth = _basic(grant["token"], grant["username"])
    locked = await api_client.post("/tf-states/core/lock", json=_lock_info("L1"), headers=auth)
    assert locked.status_code == 200

    ended = await api_client.patch(
        f"/internal/runs/{run_id}",
        json={"status": "FAILED", "finished_at": datetime.now(UTC).isoformat()},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )

    assert ended.status_code == 200, ended.text
    response = await api_client.get("/tf-states/core/state", headers=auth)
    assert response.status_code == 401
    # The refusal names the run step, as a revoked PAT's names its owner.
    denied = (
        await db_session.execute(select(AuditLog).where(AuditLog.event_type == "auth.failed"))
    ).scalar_one()
    assert denied.actor_sub == f"run:{run_id}"
    assert denied.actor_username == f"run:{run_id}/plan"
    assert denied.actor_auth_method == "run_token"
    assert denied.details_json["reason"] == "run_token_expired"
    # An unknown token names nobody: log-only.
    unknown = await api_client.get("/tf-states/core/state", headers=_basic("hgm_run_unknown"))
    assert unknown.status_code == 401
    audited = await db_session.execute(select(AuditLog).where(AuditLog.event_type == "auth.failed"))
    assert len(audited.all()) == 1
    pat = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    taken = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("L2"), headers=_basic(pat)
    )
    assert taken.status_code == 200, taken.text


@pytest.mark.asyncio
async def test_no_token_for_an_ended_run(api_client, db_session, default_org):
    run = await _run(db_session, default_org.id, RunStatus.SUCCESS)
    response = await _mint(api_client, run)
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_no_token_without_a_key(api_client, db_session, default_org, monkeypatch):
    monkeypatch.setattr(get_settings(), "tf_state_encryption_key", "")
    run = await _run(db_session, default_org.id)
    refused = await _mint(api_client, run)
    assert refused.status_code == 503
    assert "HEGEMONY_TF_STATE_ENCRYPTION_KEY" in refused.json()["detail"]


@pytest.mark.asyncio
async def test_rollback_and_download(api_client, db_session, default_org):
    token = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    await api_client.post("/tf-states/core/state", content=_state(1, "good"), headers=_basic(token))
    await api_client.post("/tf-states/core/state", content=_state(2, "bad"), headers=_basic(token))

    rolled = await api_client.post(
        "/tf-states/core/rollback", json={"version": 1}, headers=_bearer(token)
    )
    assert rolled.status_code == 200, rolled.text
    assert rolled.json()["version"] == 3 and rolled.json()["source"] == "rollback"
    download = await api_client.get("/tf-states/core/versions/3/content", headers=_bearer(token))
    assert download.status_code == 200 and download.content == _state(1, "good")
    assert "attachment" in download.headers["content-disposition"]
    # The document can hold secrets: who downloaded which version is recorded.
    exported = (
        await db_session.execute(select(AuditLog).where(AuditLog.action == "export"))
    ).scalar_one()
    assert exported.resource_name == "core" and exported.actor_username == "alice"
    assert exported.details_json["version"] == 3
    assert exported.details_json["sha256"] == rolled.json()["sha256"]


@pytest.mark.asyncio
async def test_delete_needs_admin_and_an_unlocked_state(api_client, db_session, default_org):
    editor = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    await api_client.post("/tf-states/core/state", content=_state(1), headers=_basic(editor))

    response = await api_client.delete("/tf-states/core", headers=_bearer(editor))

    assert response.status_code == 403
    await api_client.post("/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(admin))
    response = await api_client.delete("/tf-states/core", headers=_bearer(admin))
    assert response.status_code == 423
    await api_client.post("/tf-states/core/force-unlock", headers=_bearer(admin))
    response = await api_client.delete("/tf-states/core", headers=_bearer(admin))
    assert response.status_code == 204
    response = await api_client.get("/tf-states", headers=_bearer(admin))
    assert response.json() == []


@pytest.mark.asyncio
async def test_backend_refusals_are_logged_with_their_reason(
    api_client, db_session, default_org, caplog
):
    """The tools show only `HTTP error: 409`; the reason must reach the API log."""
    run_id = (await _run(db_session, default_org.id)).id
    grant = await _grant(api_client, run_id)
    auth = _basic(grant["token"], grant["username"])
    await api_client.post("/tf-states/core/state", content=_state(2), headers=auth)
    caplog.set_level(logging.WARNING, logger="apps.api.routers.tf_states")

    stale = await api_client.post("/tf-states/core/state?ID=L9", content=_state(1), headers=auth)
    elsewhere = await api_client.get("/tf-states/edge/state", headers=auth)

    assert stale.status_code == 409 and elsewhere.status_code == 403
    first, second = [r for r in caplog.records if "refused" in r.getMessage()]
    assert first.status_code == 409 and "not locked" in first.detail
    assert first.tf_state == "core" and first.method == "POST" and first.lock_id == "L9"
    assert first.actor == f"run:{run_id}/apply"
    assert (first.run_id, first.step_id, first.token_id) == (
        str(run_id),
        "apply",
        grant["token_id"],
    )
    assert second.status_code == 403 and second.tf_state == "edge"
    assert "limited to another state" in second.getMessage()


@pytest.mark.asyncio
async def test_a_malformed_lock_is_refused_and_never_breaks_the_list(
    api_client, db_session, default_org
):
    token = await _pat(db_session, scopes=["editor"], org_id=default_org.id)

    refused = await api_client.post(
        "/tf-states/core/lock", json={"ID": "x", "Created": 1}, headers=_basic(token)
    )
    oversized = await api_client.post(
        "/tf-states/core/lock",
        json={"ID": "x", "Info": "a" * 20000},
        headers=_basic(token),
    )

    assert refused.status_code == 400 and oversized.status_code == 413
    locked = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(token)
    )
    assert locked.status_code == 200
    # A document stored before its fields were checked still lists.
    state = (await db_session.execute(select(TfState))).scalar_one()
    state.lock_info = {"ID": "L1", "Operation": {"a": [1]}, "Who": 123}
    await db_session.commit()
    listed = await api_client.get("/tf-states", headers=_bearer(token))
    assert listed.status_code == 200, listed.text
    lock = listed.json()[0]["lock"]
    assert lock["id"] == "L1" and lock["operation"] is None and lock["who"] is None


@pytest.mark.asyncio
async def test_a_dead_run_steps_lock_shows_as_released_and_is_not_forced(
    api_client, db_session, default_org
):
    """A worker died mid-apply: its token expired, and nothing reported the step's end."""
    admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    run_id = (await _run(db_session, default_org.id)).id
    grant = await _grant(api_client, run_id)
    auth = _basic(grant["token"], grant["username"])
    assert (
        await api_client.post("/tf-states/core/lock", json=_lock_info("L1"), headers=auth)
    ).status_code == 200
    listed = (await api_client.get("/tf-states", headers=_bearer(admin))).json()
    assert listed[0]["lock"]["locked_by"] == f"run:{run_id}/apply"

    token = (await db_session.execute(select(RunAccessToken))).scalar_one()
    token.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()

    listed = (await api_client.get("/tf-states", headers=_bearer(admin))).json()
    detail = (await api_client.get("/tf-states/core", headers=_bearer(admin))).json()
    assert listed[0]["lock"] is None and detail["lock"] is None
    state = (await db_session.execute(select(TfState))).scalar_one()
    await db_session.refresh(state)
    assert state.lock_id == "L1"  # reading changes nothing

    forced = await api_client.post("/tf-states/core/force-unlock", headers=_bearer(admin))
    assert forced.status_code == 200 and forced.json()["lock"] is None
    unlocked = await api_client.request(
        "DELETE", "/tf-states/core/lock", content=json.dumps({"ID": "L1"}), headers=_basic(admin)
    )
    assert unlocked.status_code == 200
    audited = await db_session.execute(select(AuditLog).where(AuditLog.action == "unlock"))
    assert audited.first() is None


def _allocate(monkeypatch, action: str, policy: str) -> None:
    """An administrator's allocation of ``action`` to ``policy`` (Settings, Permissions)."""
    monkeypatch.setattr(
        permissions_module,
        "_overrides_snapshot",
        permissions_module.PermissionOverridesSnapshot(
            loaded_at_monotonic=0.0,
            expires_at_monotonic=float("inf"),
            overrides={},
            orphaned_count=0,
            action_overrides={action: policy},
        ),
    )


@pytest.mark.asyncio
async def test_force_unlock_through_the_backend_follows_the_manage_permission(
    api_client, db_session, default_org, monkeypatch
):
    """`tofu force-unlock` and the Force unlock action answer to one permission."""
    run_id = (await _run(db_session, default_org.id)).id
    bob = await _pat(db_session, scopes=["editor"], org_id=default_org.id, user="bob")
    editor = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    await api_client.post("/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(bob))

    _allocate(monkeypatch, "tf_state:manage", "disabled")
    refused = await api_client.request(
        "DELETE", "/tf-states/core/lock", content=json.dumps({"ID": "L1"}), headers=_basic(admin)
    )
    assert refused.status_code == 403

    _allocate(monkeypatch, "tf_state:manage", "editor")
    # A run step's token has the editor role, but never forces.
    grant = await _grant(api_client, run_id)
    step = await api_client.request(
        "DELETE", "/tf-states/core/lock", headers=_basic(grant["token"], grant["username"])
    )
    assert step.status_code == 403
    forced = await api_client.request(
        "DELETE", "/tf-states/core/lock", content=json.dumps({"ID": "L1"}), headers=_basic(editor)
    )
    assert forced.status_code == 200, forced.text
    entry = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.action == "unlock", AuditLog.outcome == "success")
        )
    ).scalar_one()
    assert entry.details_json["force"] is True


async def test_a_token_asked_for_longer_than_a_day_is_capped_not_refused(
    api_client, db_session, default_org
):
    """A tf step with a day-long timeout asks for more than 24 h; it gets 24 h."""
    run = await _run(db_session, default_org.id)
    before = datetime.now(UTC)
    minted = await api_client.post(
        f"/internal/runs/{run.id}/tf-state-access",
        json={"step_id": "apply", "state_name": "core", "ttl_seconds": 100_000},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert minted.status_code == 200, minted.text
    expires_at = datetime.fromisoformat(minted.json()["expires_at"])
    assert before + timedelta(hours=24) <= expires_at <= datetime.now(UTC) + timedelta(hours=24)
    row = await db_session.get(RunAccessToken, UUID(minted.json()["token_id"]))
    assert row is not None
    assert row.expires_at.replace(tzinfo=UTC) == expires_at


@pytest.mark.asyncio
async def test_an_oversized_chunked_upload_is_refused_as_it_arrives(
    api_client, db_session, default_org, monkeypatch
):
    """Without a Content-Length the body is not buffered whole before the 413."""
    monkeypatch.setattr(get_settings(), "tf_state_max_bytes", 100)
    token = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    sent: list[int] = []

    async def chunks():
        for index in range(10):
            sent.append(index)
            yield b" " * 64

    response = await api_client.post(
        "/tf-states/core/state", content=chunks(), headers=_basic(token)
    )
    assert response.status_code == 413
    assert response.json()["detail"] == "The state is larger than the 100-byte limit"
    assert len(sent) < 10
    assert await db_session.scalar(select(TfState.id)) is None


@pytest.mark.asyncio
async def test_listings_never_load_the_stored_blobs(api_client, db_session, default_org):
    token = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    for serial in (1, 2, 3):
        body = _state(serial, "x" * serial)
        stored = await api_client.post("/tf-states/core/state", content=body, headers=_basic(token))
        assert stored.status_code == 200, stored.text
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_rest):
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        listed = await api_client.get("/tf-states", headers=_bearer(token))
        versions = await api_client.get("/tf-states/core/versions", headers=_bearer(token))
    finally:
        event.remove(Engine, "before_cursor_execute", record)

    assert listed.status_code == 200 and versions.status_code == 200
    [row] = listed.json()
    assert row["size_bytes"] == len(_state(3, "xxx"))
    assert [v["size_bytes"] for v in versions.json()] == [
        len(_state(serial, "x" * serial)) for serial in (3, 2, 1)
    ]
    version_reads = [s for s in statements if "tf_state_versions" in s]
    assert version_reads
    assert not [s for s in version_reads if "content" in s or "wrapped_key" in s]


@pytest.mark.asyncio
async def test_a_plan_holds_the_state_until_its_run_applies(api_client, db_session, default_org):
    """Between a run's plan and its apply (its approval, say) nobody else locks or writes."""
    admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    editor = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    run_id = (await _run(db_session, default_org.id)).id
    minted = await api_client.post(
        f"/internal/runs/{run_id}/tf-state-access",
        json={
            "step_id": "plan",
            "state_name": "core",
            "ttl_seconds": 600,
            "hold_until_apply": True,
        },
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert minted.status_code == 200, minted.text
    plan = _basic(minted.json()["token"], "hegemony-run")
    apply = _basic((await _grant(api_client, run_id, "apply"))["token"], "hegemony-run")
    plan_lock = {**_lock_info("P1"), "Operation": "OperationTypePlan"}

    planned = await api_client.post("/tf-states/core/lock", json=plan_lock, headers=plan)
    assert planned.is_success, planned.text
    unlocked = await api_client.request(
        "DELETE", "/tf-states/core/lock", content=json.dumps(plan_lock), headers=plan
    )
    assert unlocked.status_code == 200, unlocked.text

    shown = (await api_client.get("/tf-states/core", headers=_bearer(admin))).json()
    assert shown["lock"] is None
    assert shown["hold"]["id"] == f"hold-{run_id}"
    assert (shown["hold"]["run_id"], shown["hold"]["step_id"]) == (str(run_id), "plan")
    refused = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(editor)
    )
    assert refused.status_code == 423
    assert refused.json()["ID"] == f"hold-{run_id}"
    assert refused.json()["Operation"] == "HegemonyHold"
    written = await api_client.post(
        "/tf-states/core/state", content=_state(1), headers=_basic(editor)
    )
    assert written.status_code == 423
    deleted = await api_client.delete("/tf-states/core", headers=_bearer(admin))
    assert deleted.status_code == 423

    locked = await api_client.post("/tf-states/core/lock", json=_lock_info("A1"), headers=apply)
    assert locked.is_success, locked.text
    applied = await api_client.post("/tf-states/core/state?ID=A1", content=_state(1), headers=apply)
    assert applied.is_success, applied.text
    unlocked = await api_client.request(
        "DELETE", "/tf-states/core/lock", content=json.dumps(_lock_info("A1")), headers=apply
    )
    assert unlocked.status_code == 200
    shown = (await api_client.get("/tf-states/core", headers=_bearer(admin))).json()
    assert shown["hold"] is None
    relocked = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(editor)
    )
    assert relocked.is_success, relocked.text


@pytest.mark.asyncio
async def test_force_unlock_ends_a_hold_and_is_audited(api_client, db_session, default_org):
    admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    run_id = (await _run(db_session, default_org.id)).id
    minted = await api_client.post(
        f"/internal/runs/{run_id}/tf-state-access",
        json={
            "step_id": "plan",
            "state_name": "core",
            "ttl_seconds": 600,
            "hold_until_apply": True,
        },
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    plan = _basic(minted.json()["token"], "hegemony-run")
    plan_lock = {**_lock_info("P1"), "Operation": "OperationTypePlan"}
    await api_client.post("/tf-states/core/lock", json=plan_lock, headers=plan)
    await api_client.request(
        "DELETE", "/tf-states/core/lock", content=json.dumps(plan_lock), headers=plan
    )

    forced = await api_client.post("/tf-states/core/force-unlock", headers=_bearer(admin))

    assert forced.status_code == 200, forced.text
    assert forced.json()["hold"] is None
    entry = (
        (
            await db_session.execute(
                select(AuditLog).where(AuditLog.action == "unlock").order_by(AuditLog.ts.desc())
            )
        )
        .scalars()
        .first()
    )
    assert entry is not None and entry.details_json["force"] is True
    details = entry.details_json
    assert details["released_lock"] is None
    assert details["released_hold"]["ID"] == f"hold-{run_id}"


async def _hold(api_client, run_id) -> None:
    """The run's plan locks and unlocks the state, which holds it for the run."""
    minted = await api_client.post(
        f"/internal/runs/{run_id}/tf-state-access",
        json={
            "step_id": "plan",
            "state_name": "core",
            "ttl_seconds": 600,
            "hold_until_apply": True,
        },
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert minted.status_code == 200, minted.text
    plan = _basic(minted.json()["token"], "hegemony-run")
    plan_lock = {**_lock_info("P1"), "Operation": "OperationTypePlan"}
    locked = await api_client.post("/tf-states/core/lock", json=plan_lock, headers=plan)
    assert locked.is_success, locked.text
    unlocked = await api_client.request(
        "DELETE", "/tf-states/core/lock", content=json.dumps(plan_lock), headers=plan
    )
    assert unlocked.is_success, unlocked.text


async def _end_hold_early(
    api_client, run_id, *, name: str = "core", headers=None, taken_by: str | None = None
):
    payload = {"step_id": "apply", "state_name": name}
    if taken_by is not None:
        payload["taken_by"] = taken_by
    return await api_client.post(
        f"/internal/runs/{run_id}/tf-state-hold/release",
        json=payload,
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"} if headers is None else headers,
    )


@pytest.mark.asyncio
async def test_a_run_with_nothing_to_apply_ends_its_own_hold(api_client, db_session, default_org):
    """Only the holding run ends its hold this way; another run's call changes nothing."""
    admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    editor = await _pat(db_session, scopes=["editor"], org_id=default_org.id, user="bob")
    run_id = (await _run(db_session, default_org.id)).id
    other_id = (await _run(db_session, default_org.id)).id
    await _hold(api_client, run_id)

    elsewhere = await _end_hold_early(api_client, other_id)
    assert elsewhere.status_code == 200, elsewhere.text
    assert elsewhere.json() == {"released": False}
    shown = (await api_client.get("/tf-states/core", headers=_bearer(admin))).json()
    assert shown["hold"]["run_id"] == str(run_id)

    released = await _end_hold_early(api_client, run_id)
    assert released.status_code == 200, released.text
    assert released.json() == {"released": True}
    shown = (await api_client.get("/tf-states/core", headers=_bearer(admin))).json()
    assert shown["hold"] is None
    relocked = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(editor)
    )
    assert relocked.is_success, relocked.text
    again = await _end_hold_early(api_client, run_id)
    assert again.json() == {"released": False}
    # A state the run never held, or one that does not exist, is left alone too.
    assert (await _end_hold_early(api_client, run_id, name="edge")).json() == {"released": False}


@pytest.mark.asyncio
async def test_a_step_ends_only_a_hold_the_step_it_names_took(api_client, db_session, default_org):
    """A second plan of the run must not end the hold the first plan took for its apply."""
    admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    run_id = (await _run(db_session, default_org.id)).id
    await _hold(api_client, run_id)  # step "plan" takes the hold

    other = await _end_hold_early(api_client, run_id, taken_by="second-plan")
    assert other.status_code == 200, other.text
    assert other.json() == {"released": False}
    shown = (await api_client.get("/tf-states/core", headers=_bearer(admin))).json()
    assert shown["hold"]["run_id"] == str(run_id)
    assert shown["hold"]["step_id"] == "plan"

    own = await _end_hold_early(api_client, run_id, taken_by="plan")
    assert own.json() == {"released": True}
    shown = (await api_client.get("/tf-states/core", headers=_bearer(admin))).json()
    assert shown["hold"] is None


@pytest.mark.asyncio
async def test_ending_a_hold_early_is_authorized_like_the_other_internal_state_routes(
    api_client, db_session, default_org
):
    admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    run_id = (await _run(db_session, default_org.id)).id
    await _hold(api_client, run_id)
    release = permissions_module.lookup_permission(
        "POST", "/internal/runs/{run_id}/tf-state-hold/release"
    )
    grant = permissions_module.lookup_permission("POST", "/internal/runs/{run_id}/tf-state-access")
    assert release is not None and grant is not None
    assert release.policy == grant.policy == "service"

    for headers in ({}, {"Authorization": "Bearer not-the-token"}, _bearer(admin)):
        refused = await _end_hold_early(api_client, run_id, headers=headers)
        assert refused.status_code == 401, headers
    shown = (await api_client.get("/tf-states/core", headers=_bearer(admin))).json()
    assert shown["hold"]["run_id"] == str(run_id)

    unknown = await _end_hold_early(api_client, uuid4())
    assert unknown.status_code == 404
    malformed = await _end_hold_early(api_client, run_id, name="../core")
    assert malformed.status_code == 400
    empty_step = await _end_hold_early(api_client, run_id, taken_by="")
    assert empty_step.status_code == 422


@pytest.mark.asyncio
async def test_a_state_file_is_imported_as_a_new_state(api_client, db_session, default_org):
    """Moving a configuration in: its old state file becomes the state's first version."""
    token = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    old = _state(41, "from s3")

    imported = await api_client.post(
        "/tf-states/core/import",
        content=old,
        headers={**_bearer(token), "Content-Type": "application/json"},
    )

    assert imported.status_code == 201, imported.text
    body = imported.json()
    assert body["name"] == "core" and body["latest_version"] == 1
    assert body["serial"] == 41 and body["lineage"] == "lin-1"
    assert body["size_bytes"] == len(old) and body["lock"] is None
    [version] = (await api_client.get("/tf-states/core/versions", headers=_bearer(token))).json()
    assert version["source"] == "import" and version["created_by"] == "alice"
    entry = (
        await db_session.execute(select(AuditLog).where(AuditLog.action == "import"))
    ).scalar_one()
    assert entry.event_type == "entity.imported" and entry.resource_name == "core"
    assert entry.details_json["sha256"] == version["sha256"]
    # The tools carry on from the imported serial and lineage.
    got = await api_client.get("/tf-states/core/state", headers=_basic(token))
    assert got.status_code == 200 and got.content == old
    stale = await api_client.post(
        "/tf-states/core/state", content=_state(40), headers=_basic(token)
    )
    assert stale.status_code == 409
    newer = await api_client.post(
        "/tf-states/core/state", content=_state(42), headers=_basic(token)
    )
    assert newer.status_code == 200, newer.text


@pytest.mark.asyncio
async def test_an_import_never_changes_an_existing_state(api_client, db_session, default_org):
    token = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    await api_client.post("/tf-states/core/state", content=_state(1), headers=_basic(token))

    taken = await api_client.post(
        "/tf-states/core/import", content=_state(2), headers=_bearer(token)
    )

    assert taken.status_code == 409
    assert taken.json()["detail"] == "A state called 'core' already exists"
    versions = (await api_client.get("/tf-states/core/versions", headers=_bearer(token))).json()
    assert [v["version"] for v in versions] == [1]


@pytest.mark.asyncio
async def test_an_import_takes_only_a_state_file(api_client, db_session, default_org, monkeypatch):
    editor = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    viewer = await _pat(db_session, scopes=["viewer"], org_id=default_org.id)

    not_state = await api_client.post(
        "/tf-states/core/import", content=b'{"hello": "world"}', headers=_bearer(editor)
    )
    bad_name = await api_client.post(
        "/tf-states/-core/import", content=_state(1), headers=_bearer(editor)
    )
    by_viewer = await api_client.post(
        "/tf-states/core/import", content=_state(1), headers=_bearer(viewer)
    )
    # Basic credentials are for the tools' backend paths only.
    by_basic = await api_client.post(
        "/tf-states/core/import", content=_state(1), headers=_basic(editor)
    )
    monkeypatch.setattr(get_settings(), "tf_state_max_bytes", 100)
    too_large = await api_client.post(
        "/tf-states/core/import", content=_state(1, "x" * 100), headers=_bearer(editor)
    )

    assert not_state.status_code == 400
    assert not_state.json()["detail"] == "The body is not a Terraform/OpenTofu state document"
    assert bad_name.status_code == 400
    assert by_viewer.status_code == 403
    assert by_basic.status_code == 401
    assert too_large.status_code == 413
    assert await db_session.scalar(select(TfState.id)) is None
