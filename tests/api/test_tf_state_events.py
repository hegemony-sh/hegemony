# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A managed state's lock activity: every lock taken, released or refused leaves
an entry on the state's page, a line in the run's events, and an audit entry.

Refusals are throttled: a tool retrying a refused lock every few seconds gets
one entry per window, and the lock it finally takes says how many were counted.
"""

from __future__ import annotations

import base64
import json
import os
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import select

from apps.api.models import AuditLog, RunAccessToken, RunEvent, TfStateEvent
from apps.api.services.tf_state import events
from packages.core import get_settings
from tests.api.test_tf_state_api import (
    INTERNAL_TOKEN,
    _basic,
    _bearer,
    _close,
    _grant,
    _hold,
    _lock_info,
    _pat,
    _run,
    _state,
)
from tests.service_tokens import use_service_tokens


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


async def _activity(api_client, token: str, name: str = "core", **params) -> list[dict]:
    response = await api_client.get(
        f"/tf-states/{name}/events", headers=_bearer(token), params=params
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _run_messages(db, run_id: UUID) -> list[str]:
    rows = await db.execute(
        select(RunEvent).where(RunEvent.run_id == run_id).order_by(RunEvent.seq)
    )
    return [row.message for row in rows.scalars()]


async def _audit(db, action: str) -> list[AuditLog]:
    rows = await db.execute(
        select(AuditLog)
        .where(AuditLog.resource_type == "tf_state", AuditLog.action == action)
        .order_by(AuditLog.ts)
    )
    return list(rows.scalars())


def _step_auth(grant: dict) -> dict[str, str]:
    return _basic(grant["token"], grant["username"])


@pytest.mark.asyncio
async def test_a_lock_and_its_release_leave_entries_everywhere(api_client, db_session, default_org):
    viewer = await _pat(db_session, scopes=["viewer"], org_id=default_org.id, user="vera")
    run = await _run(db_session, default_org.id)
    run_id = run.id
    grant = await _grant(api_client, run_id, step_id="apply")
    auth = _step_auth(grant)

    locked = await api_client.post("/tf-states/core/lock", json=_lock_info("L1"), headers=auth)
    assert locked.status_code == 200, locked.text
    stored = await api_client.post("/tf-states/core/state?ID=L1", content=_state(1), headers=auth)
    assert stored.status_code == 200, stored.text
    unlocked = await api_client.request(
        "DELETE", "/tf-states/core/lock", content=json.dumps(_lock_info("L1")), headers=auth
    )
    assert unlocked.status_code == 200, unlocked.text

    activity = await _activity(api_client, viewer)
    assert [(e["kind"], e["operation"]) for e in activity] == [
        ("unlocked", "lock"),
        ("locked", "lock"),
    ]
    taken, released = activity[1], activity[0]
    assert taken["actor"] == f"run:{run_id}/apply"
    assert taken["run_id"] == str(run_id) and taken["step_id"] == "apply"
    assert taken["lock_id"] == "L1" and taken["tool_operation"] == "OperationTypeApply"
    assert taken["forced"] is False and taken["suppressed_count"] == 0
    assert released["lock_id"] == "L1" and released["forced"] is False

    assert await _run_messages(db_session, run_id) == [
        "Locked state 'core' (Apply)",
        "Released the lock on state 'core' (Apply)",
    ]
    run_events = (
        (await db_session.execute(select(RunEvent).where(RunEvent.run_id == run_id)))
        .scalars()
        .all()
    )
    assert {e.step_id for e in run_events} == {"apply"}
    assert run_events[0].attrs["tf_state"] == "core"

    (lock_entry,) = await _audit(db_session, "lock")
    assert lock_entry.outcome == "success" and lock_entry.actor_auth_method == "run_token"
    assert lock_entry.details_json["lock_id"] == "L1"
    assert lock_entry.details_json["operation"] == "Apply"
    assert lock_entry.details_json["hold_taken"] is False
    (unlock_entry,) = await _audit(db_session, "unlock")
    assert unlock_entry.details_json["force"] is False


@pytest.mark.asyncio
async def test_a_refused_lock_is_recorded_once_and_the_lock_taken_counts_the_rest(
    api_client, db_session, default_org
):
    alice = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    run = await _run(db_session, default_org.id)
    run_id = run.id
    grant = await _grant(api_client, run_id, step_id="apply")
    auth = _step_auth(grant)
    held = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(alice)
    )
    assert held.status_code == 200

    for _ in range(3):
        refused = await api_client.post("/tf-states/core/lock", json=_lock_info("L2"), headers=auth)
        assert refused.status_code == 423
        assert refused.json()["ID"] == "L1"  # the holder's document, as before

    activity = await _activity(api_client, alice)
    assert [e["kind"] for e in activity] == ["refused", "locked"]
    refusal = activity[0]
    assert refusal["operation"] == "lock" and refusal["status_code"] == 423
    assert refusal["reason"] == "The state is locked"
    assert refusal["holder"].startswith("Locked in Hegemony by alice since ")
    assert refusal["actor"] == f"run:{run_id}/apply" and refusal["lock_id"] == "L2"
    assert refusal["suppressed_count"] == 0
    messages = await _run_messages(db_session, run_id)
    assert len(messages) == 1
    assert messages[0].startswith(
        "Lock of state 'core' refused (423): The state is locked; held by"
    )
    conflicts = await _audit(db_session, "lock")
    assert [(e.outcome, e.actor_auth_method) for e in conflicts] == [
        ("success", "pat"),
        ("conflict", "run_token"),
    ]
    assert conflicts[1].details_json["status_code"] == 423
    assert conflicts[1].details_json["holder_lock_id"] == "L1"
    assert "suppressed_count" not in conflicts[1].details_json

    released = await api_client.request(
        "DELETE",
        "/tf-states/core/lock",
        content=json.dumps(_lock_info("L1")),
        headers=_basic(alice),
    )
    assert released.status_code == 200
    taken = await api_client.post("/tf-states/core/lock", json=_lock_info("L2"), headers=auth)
    assert taken.status_code == 200, taken.text

    newest = (await _activity(api_client, alice))[0]
    assert newest["kind"] == "locked" and newest["details"]["refused_before"] == 2
    assert (await _run_messages(db_session, run_id))[-1] == (
        "Locked state 'core' (Apply), after 2 refused attempts"
    )
    assert (await _audit(db_session, "lock"))[-1].details_json["refused_before"] == 2


def test_the_refusal_window_counts_repeats_and_hands_the_count_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "tf_state_refusal_window_seconds", 300)
    events.reset_refusal_windows_for_tests()
    key = events.refusal_key(UUID(int=1), "core", "run:x/apply", events.LOCK)
    assert events.admit_refusal(key, now=1000.0) == 0
    assert events.admit_refusal(key, now=1010.0) is None
    assert events.admit_refusal(key, now=1020.0) is None
    # Another caller, or another operation, is counted on its own.
    other = events.refusal_key(UUID(int=1), "core", "alice", events.LOCK)
    assert events.admit_refusal(other, now=1021.0) == 0
    assert events.admit_refusal(key, now=1301.0) == 2
    assert events.admit_refusal(key, now=1302.0) is None
    # Success ends the series and returns what was counted since the last entry.
    assert events.take_refusals(key) == 1
    assert events.take_refusals(key) == 0
    assert events.admit_refusal(key, now=1303.0) == 0


@pytest.mark.asyncio
async def test_a_wrong_lock_id_unlock_is_a_recorded_conflict(api_client, db_session, default_org):
    alice = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    await api_client.post("/tf-states/core/lock", json=_lock_info("L1"), headers=_basic(alice))

    stale = await api_client.request(
        "DELETE",
        "/tf-states/core/lock",
        content=json.dumps(_lock_info("L0")),
        headers=_basic(alice),
    )
    assert stale.status_code == 409

    refusal = (await _activity(api_client, alice))[0]
    assert refusal["kind"] == "refused" and refusal["operation"] == "unlock"
    assert refusal["status_code"] == 409 and refusal["lock_id"] == "L0"
    assert refusal["run_id"] is None and refusal["actor"] == "alice"
    (entry,) = [e for e in await _audit(db_session, "unlock") if e.outcome == "conflict"]
    assert entry.details_json["reason"] == "The lock ID does not match the current lock"


@pytest.mark.asyncio
async def test_a_force_unlock_is_told_to_the_holders_run(api_client, db_session, default_org):
    admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id, user="root")
    run = await _run(db_session, default_org.id)
    run_id = run.id
    grant = await _grant(api_client, run_id, step_id="apply")
    await api_client.post("/tf-states/core/lock", json=_lock_info("L1"), headers=_step_auth(grant))

    forced = await api_client.post("/tf-states/core/force-unlock", headers=_bearer(admin))
    assert forced.status_code == 200, forced.text

    entry = (await _activity(api_client, admin))[0]
    assert entry["kind"] == "unlocked" and entry["forced"] is True
    assert entry["actor"] == "root" and entry["run_id"] is None
    assert entry["holder"] == f"run:{run_id}/apply" and entry["holder_run_id"] == str(run_id)
    assert (await _run_messages(db_session, run_id))[-1] == (
        "Lock on state 'core' (Apply) force-unlocked by root"
    )


@pytest.mark.asyncio
async def test_the_steps_end_releases_its_lock_with_an_entry(api_client, db_session, default_org):
    viewer = await _pat(db_session, scopes=["viewer"], org_id=default_org.id)
    run = await _run(db_session, default_org.id)
    run_id = run.id
    grant = await _grant(api_client, run_id, step_id="apply")
    await api_client.post("/tf-states/core/lock", json=_lock_info("L1"), headers=_step_auth(grant))

    await _close(api_client, run_id, grant)

    entry = (await _activity(api_client, viewer))[0]
    assert entry["kind"] == "released" and entry["operation"] == "lock"
    assert entry["reason"] == "the step's container is gone"
    assert entry["holder"] == f"run:{run_id}/apply" and entry["lock_id"] == "L1"
    assert entry["actor"] is None and entry["run_id"] == str(run_id)
    assert (await _run_messages(db_session, run_id))[-1] == (
        "Lock on state 'core' (Apply) released: the step's container is gone"
    )
    # The platform's own releases are the state's history, not an audit entry.
    assert await _audit(db_session, "unlock") == []


@pytest.mark.asyncio
async def test_a_runs_end_releases_its_hold_with_an_entry(api_client, db_session, default_org):
    viewer = await _pat(db_session, scopes=["viewer"], org_id=default_org.id)
    run = await _run(db_session, default_org.id)
    run_id = run.id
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
    plan = _step_auth(minted.json())
    plan_lock = {**_lock_info("P1"), "Operation": "OperationTypePlan"}
    assert (
        await api_client.post("/tf-states/core/lock", json=plan_lock, headers=plan)
    ).status_code == 200
    assert (
        await api_client.request(
            "DELETE", "/tf-states/core/lock", content=json.dumps(plan_lock), headers=plan
        )
    ).status_code == 200
    taken = [e for e in await _activity(api_client, viewer) if e["kind"] == "locked"]
    assert taken[0]["details"]["hold_taken"] is True
    # The plan's unlock ends its lock, not the hold, and says so.
    assert (await _run_messages(db_session, run_id))[:2] == [
        "Locked state 'core' (Plan) and held it for this run until it applies",
        "Released the lock on state 'core' (Plan); the state stays held for this run "
        + "until it applies",
    ]

    ended = await api_client.patch(
        f"/internal/runs/{run_id}",
        json={"status": "CANCELLED"},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert ended.status_code == 200, ended.text

    entry = (await _activity(api_client, viewer))[0]
    assert entry["kind"] == "released" and entry["operation"] == "hold"
    assert entry["reason"] == "the run ended" and entry["lock_id"] == f"hold-{run_id}"
    # The run's own finished line first, then what its end released.
    assert (await _run_messages(db_session, run_id))[-2:] == [
        "Run cancelled",
        "Hold on state 'core' released: the run ended",
    ]


@pytest.mark.asyncio
async def test_the_apply_says_it_ended_the_hold_the_plan_kept(api_client, db_session, default_org):
    run = await _run(db_session, default_org.id)
    run_id = run.id
    await _hold(api_client, run_id)
    apply = _step_auth(await _grant(api_client, run_id, step_id="apply"))
    apply_lock = {**_lock_info("A1"), "Operation": "OperationTypeApply"}
    assert (
        await api_client.post("/tf-states/core/lock", json=apply_lock, headers=apply)
    ).status_code == 200
    assert (
        await api_client.request(
            "DELETE", "/tf-states/core/lock", content=json.dumps(apply_lock), headers=apply
        )
    ).status_code == 200

    assert await _run_messages(db_session, run_id) == [
        "Locked state 'core' (Plan) and held it for this run until it applies",
        "Released the lock on state 'core' (Plan); the state stays held for this run "
        + "until it applies",
        "Locked state 'core' (Apply)",
        "Released the lock on state 'core' (Apply) and ended this run's hold on it",
    ]


@pytest.mark.asyncio
async def test_a_hold_ended_for_nothing_to_apply_leaves_an_entry(
    api_client, db_session, default_org
):
    viewer = await _pat(db_session, scopes=["viewer"], org_id=default_org.id)
    run = await _run(db_session, default_org.id)
    run_id = run.id
    await _hold(api_client, run_id)

    released = await api_client.post(
        f"/internal/runs/{run_id}/tf-state-hold/release",
        json={"step_id": "apply", "state_name": "core"},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert released.json() == {"released": True}

    entry = (await _activity(api_client, viewer))[0]
    assert (entry["kind"], entry["operation"], entry["forced"]) == ("unlocked", "hold", False)
    assert entry["actor"] == f"run:{run_id}/apply"
    assert (entry["run_id"], entry["step_id"]) == (str(run_id), "apply")
    assert entry["lock_id"] == f"hold-{run_id}" and entry["reason"] == "nothing to apply"
    assert (await _run_messages(db_session, run_id))[-1] == (
        "Released the hold on state 'core': nothing to apply"
    )
    # Like the run's end, the state's activity is the record, not the audit log:
    # its only unlock entry is the plan's own, which ended no hold.
    unlocks = await _audit(db_session, "unlock")
    assert [e.details_json["released_hold"] for e in unlocks] == [None]


@pytest.mark.asyncio
async def test_a_dead_steps_lock_is_taken_over_with_entries_for_both(
    api_client, db_session, default_org
):
    alice = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    run = await _run(db_session, default_org.id)
    run_id = run.id
    grant = await _grant(api_client, run_id, step_id="apply")
    await api_client.post("/tf-states/core/lock", json=_lock_info("L1"), headers=_step_auth(grant))
    token = (
        await db_session.execute(
            select(RunAccessToken).where(RunAccessToken.id == UUID(grant["token_id"]))
        )
    ).scalar_one()
    token.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()

    taken = await api_client.post(
        "/tf-states/core/lock", json=_lock_info("L2"), headers=_basic(alice)
    )
    assert taken.status_code == 200, taken.text

    activity = await _activity(api_client, alice)
    assert [(e["kind"], e["lock_id"]) for e in activity] == [
        ("locked", "L2"),
        ("released", "L1"),
        ("locked", "L1"),
    ]
    assert activity[1]["reason"] == "its step's token is no longer live"
    assert activity[1]["holder"] == f"run:{run_id}/apply"
    assert (await _run_messages(db_session, run_id))[-1] == (
        "Lock on state 'core' (Apply) released: its step's token is no longer live"
    )


@pytest.mark.asyncio
async def test_the_activity_is_the_viewers_to_see_and_stays_in_its_organization(
    api_client, db_session, default_org, second_org
):
    alice = await _pat(db_session, scopes=["editor"], org_id=default_org.id)
    viewer = await _pat(db_session, scopes=["viewer"], org_id=default_org.id, user="vera")
    stranger = await _pat(db_session, scopes=["admin"], org_id=second_org.id, user="sam")
    for lock_id in ("L1", "L2", "L3"):
        await api_client.post(
            "/tf-states/core/lock", json=_lock_info(lock_id), headers=_basic(alice)
        )
        await api_client.request(
            "DELETE",
            "/tf-states/core/lock",
            content=json.dumps(_lock_info(lock_id)),
            headers=_basic(alice),
        )

    everything = await _activity(api_client, viewer)
    assert [e["lock_id"] for e in everything] == ["L3", "L3", "L2", "L2", "L1", "L1"]
    page = await _activity(api_client, viewer, limit=2)
    assert [e["lock_id"] for e in page] == ["L3", "L3"]
    older = await _activity(api_client, viewer, before=page[-1]["ts"])
    assert [e["lock_id"] for e in older] == ["L2", "L2", "L1", "L1"]

    response = await api_client.get("/tf-states/core/events", headers=_bearer(stranger))
    assert response.status_code == 404
    listed = await api_client.get("/tf-states/core", headers=_bearer(viewer))
    assert listed.json()["id"], "the state's id is exposed for its audit history"


@pytest.mark.asyncio
async def test_only_the_newest_entries_are_kept_and_they_go_with_the_state(
    api_client, db_session, default_org, monkeypatch
):
    monkeypatch.setattr(get_settings(), "tf_state_keep_events", 3)
    alice = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    for lock_id in ("L1", "L2", "L3"):
        await api_client.post(
            "/tf-states/core/lock", json=_lock_info(lock_id), headers=_basic(alice)
        )
        await api_client.request(
            "DELETE",
            "/tf-states/core/lock",
            content=json.dumps(_lock_info(lock_id)),
            headers=_basic(alice),
        )
    kept = await _activity(api_client, alice)
    assert [(e["kind"], e["lock_id"]) for e in kept] == [
        ("unlocked", "L3"),
        ("locked", "L3"),
        ("unlocked", "L2"),
    ]

    deleted = await api_client.delete("/tf-states/core", headers=_bearer(alice))
    assert deleted.status_code == 204
    rows = (await db_session.execute(select(TfStateEvent))).scalars().all()
    assert rows == []
