# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Secrets steps read, write and delete through the internal API, and the org's policy.

The internal routes run in the real app (internal token, shared test session);
the secrets backend is a fake recording each call. The policy routes are
called directly, as the other secrets tests do.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.auth import Principal
from apps.api.models import AuditLog, Organization, Run, Secret, SecretBackend, StepRun
from apps.api.routers import step_secrets as router
from apps.api.services import step_secrets as service
from apps.api.services.secret_clients import lock_backend_path
from apps.api.tenancy import DEFAULT_ORG_ID
from packages.core.enums import RunStatus, StepStatus
from tests.service_tokens import use_service_tokens
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_context_vars

INTERNAL_TOKEN = "internal-test-token"
HEADERS = {"Authorization": f"Bearer {INTERNAL_TOKEN}"}
WRITER = "secret.write"
VALUE = "-----BEGIN PRIVATE KEY-----MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"


@pytest.fixture(autouse=True)
def _internal_token(monkeypatch):
    use_service_tokens(monkeypatch, worker=INTERNAL_TOKEN)


@pytest.fixture(autouse=True)
def _writers(monkeypatch):
    """Only ``secret.write`` declares writes_secrets (its wheel is opt-in here)."""
    monkeypatch.setattr(service, "writes_secrets", lambda handler: handler == WRITER)


class FakeStore:
    """A secrets backend in memory that records every call (and keeps no history)."""

    def __init__(self) -> None:
        self.data: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_writes = 0

    def read(self, path: str):
        self.calls.append(("read", path))
        return dict(self.data[path]) if path in self.data else None

    def write(self, path: str, values: dict[str, Any]) -> None:
        self.calls.append(("write", path))
        if self.fail_writes:
            self.fail_writes -= 1
            raise RuntimeError("backend timed out")
        self.data[path] = dict(values)

    def delete(self, path: str) -> None:
        self.calls.append(("delete", path))
        self.data.pop(path, None)


class PruningStore(FakeStore):
    """A store that can destroy a secret's earlier versions after a write."""

    def destroy_earlier_versions(self, path: str) -> None:
        self.calls.append(("destroy", path))


@pytest.fixture
def store(monkeypatch) -> FakeStore:
    fake = FakeStore()

    async def _client(_db, _backend):
        return fake

    monkeypatch.setattr(service, "get_backend_client_for", _client)
    return fake


@pytest.fixture
async def backend(db_session) -> SecretBackend:
    row = SecretBackend(
        id=uuid4(),
        tag="vault_local",
        scheme="vault",
        name="Vault",
        type="vault_kv2",
        is_default=True,
        enabled=True,
        config={},
    )
    db_session.add(row)
    await db_session.commit()
    return row


async def _allow(db, org: Organization, *prefixes: str, enabled: bool = True) -> None:
    service.store_policy(org, service.build_policy(enabled, list(prefixes)))
    await db.commit()


async def _step(
    db,
    org_id: UUID,
    *,
    handler: str = WRITER,
    run_status: RunStatus = RunStatus.RUNNING,
    step_status: StepStatus = StepStatus.RUNNING,
) -> tuple[Run, StepRun]:
    run_id = uuid4()
    run = Run(
        id=run_id,
        org_id=org_id,
        name="rotate",
        flow_version=1,
        flow_name="tls/renew",
        workflow_id=f"run-{run_id}",
        status=run_status,
    )
    step_run = StepRun(
        id=uuid4(),
        run_id=run_id,
        step_id="store",
        name="Store the key",
        handler=handler,
        sequence=1,
        status=step_status,
    )
    db.add_all([run, step_run])
    await db.commit()
    return run, step_run


async def _call(client, run: Run, step_run: StepRun, operation: str, **body: Any):
    return await client.post(
        f"/internal/runs/{run.id}/secrets/{operation}",
        json={"step_run_id": str(step_run.id), **body},
        headers=HEADERS,
    )


async def _audits(db, event_type: str) -> list[AuditLog]:
    rows = await db.execute(select(AuditLog).where(AuditLog.event_type == event_type))
    return list(rows.scalars())


FOLDER = "orgs/default/secrets/certs/web"


# --- writes ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_write_stores_the_values_records_the_secret_and_audits_it(
    api_client, db_session, default_org, backend, store
):
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)

    response = await _call(
        api_client, run, step_run, "write", path="certs/web", values={"key_b64": VALUE}
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "path": "certs/web",
        "reference": f"vault://{FOLDER}",
        "keys": ["key_b64"],
        "created": True,
    }
    assert store.data[FOLDER] == {"key_b64": VALUE}
    row = (await db_session.execute(select(Secret).where(Secret.folder == FOLDER))).scalar_one()
    assert (row.org_id, row.name, row.backend_id) == (default_org.id, "certs/web", backend.id)
    assert row.created_by == f"run:{run.id}" and row.claimed is False
    [audit] = await _audits(db_session, "entity.created")
    assert audit.actor_sub == f"run:{run.id}"
    assert audit.actor_username == f"run:{run.id}/store"
    assert audit.org_id == default_org.id
    assert audit.details_json["path"] == "certs/web"
    assert audit.details_json["keys"] == ["key_b64"]
    assert VALUE not in str(audit.details_json)


@pytest.mark.asyncio
async def test_a_replacing_write_leaves_no_earlier_version_behind(
    api_client, db_session, default_org, backend, store
):
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)
    store.data[FOLDER] = {"key_b64": "old-key-material-0001", "chain": "old-chain-0000001"}

    response = await _call(
        api_client, run, step_run, "write", path="certs/web", values={"key_b64": VALUE}
    )

    assert response.status_code == 200, response.text
    assert response.json()["created"] is False
    # Exactly the new keys, and the path was deleted (every version) before the write.
    assert store.data[FOLDER] == {"key_b64": VALUE}
    assert store.calls == [("read", FOLDER), ("delete", FOLDER), ("write", FOLDER)]
    assert len(await _audits(db_session, "entity.updated")) == 1


@pytest.mark.asyncio
async def test_a_store_that_prunes_versions_is_written_in_place(
    api_client, db_session, default_org, backend, monkeypatch
):
    pruning = PruningStore()

    async def _client(_db, _backend):
        return pruning

    monkeypatch.setattr(service, "get_backend_client_for", _client)
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)
    pruning.data[FOLDER] = {"key_b64": "old-key-material-0001"}

    response = await _call(
        api_client, run, step_run, "write", path="certs/web", values={"key_b64": VALUE}
    )

    assert response.status_code == 200, response.text
    assert pruning.calls == [("read", FOLDER), ("write", FOLDER), ("destroy", FOLDER)]


@pytest.mark.asyncio
async def test_a_merging_write_keeps_the_other_keys(
    api_client, db_session, default_org, backend, store
):
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)
    store.data[FOLDER] = {"chain": "chain-material-000001"}

    response = await _call(
        api_client,
        run,
        step_run,
        "write",
        path="certs/web",
        values={"key_b64": VALUE},
        merge=True,
    )

    assert response.status_code == 200, response.text
    assert response.json()["keys"] == ["chain", "key_b64"]
    assert store.data[FOLDER] == {"chain": "chain-material-000001", "key_b64": VALUE}


@pytest.mark.asyncio
async def test_a_merging_write_is_held_to_the_limits_with_the_keys_already_there(
    api_client, db_session, default_org, backend, store
):
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)
    # Four values of the largest size: exactly the limit together.
    stored = {f"part{n}": "x" * service.MAX_VALUE_BYTES for n in range(4)}
    store.data[FOLDER] = dict(stored)

    response = await _call(
        api_client, run, step_run, "write", path="certs/web", values={"extra": "y"}, merge=True
    )

    assert response.status_code == 413, response.text
    assert "With the keys stored there" in response.json()["detail"]
    # Refused before anything but the read reached the store.
    assert store.data[FOLDER] == stored
    assert store.calls == [("read", FOLDER)]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["read", "write", "delete"])
async def test_each_call_holds_the_path_before_it_touches_the_store(
    api_client, db_session, default_org, backend, store, monkeypatch, operation
):
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)
    store.data[FOLDER] = {"key_b64": "old-key-material-0001"}
    backend_id = backend.id
    held: list[tuple[UUID, str, int]] = []

    async def _lock(_db, locked_backend_id, folder):
        held.append((locked_backend_id, folder, len(store.calls)))

    monkeypatch.setattr(service, "lock_backend_path", _lock)
    body: dict[str, Any] = {"values": {"key_b64": VALUE}} if operation == "write" else {}

    response = await _call(api_client, run, step_run, operation, path="certs/web", **body)

    assert response.status_code == 200, response.text
    # Once, before the first backend call: no other write lands between them.
    assert held == [(backend_id, FOLDER, 0)]


@pytest.mark.asyncio
async def test_the_path_lock_is_a_transaction_lock_per_backend_and_path():
    executed: list[tuple[str, dict[str, Any]]] = []

    class _Db:
        def __init__(self, dialect: str) -> None:
            self.dialect = dialect

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name=self.dialect))

        async def execute(self, statement, params):
            executed.append((str(statement), params))

    backend_id = uuid4()
    await lock_backend_path(cast(AsyncSession, _Db("sqlite")), backend_id, FOLDER)
    assert executed == []

    await lock_backend_path(cast(AsyncSession, _Db("postgresql")), backend_id, FOLDER)
    # Released when the transaction ends, so a failed request never leaves it held.
    assert executed == [
        (
            "SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))",
            {"key": f"secret-path:{backend_id}:{FOLDER}"},
        )
    ]


@pytest.mark.asyncio
async def test_a_write_that_fails_after_the_delete_puts_the_old_values_back(
    api_client, db_session, default_org, backend, store
):
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)
    store.data[FOLDER] = {"key_b64": "old-key-material-0001"}
    store.fail_writes = 1

    response = await _call(
        api_client, run, step_run, "write", path="certs/web", values={"key_b64": VALUE}
    )

    assert response.status_code == 503
    assert "previous values were put back" in response.json()["detail"]
    assert store.data[FOLDER] == {"key_b64": "old-key-material-0001"}
    assert VALUE not in response.text


@pytest.mark.asyncio
async def test_a_written_secret_takes_a_free_name(
    api_client, db_session, default_org, backend, store
):
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=default_org.id,
            name="certs/web",
            backend_id=backend.id,
            folder="orgs/default/secrets/certs-web",
        )
    )
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)

    response = await _call(
        api_client, run, step_run, "write", path="certs/web", values={"key_b64": VALUE}
    )

    assert response.status_code == 200, response.text
    row = (await db_session.execute(select(Secret).where(Secret.folder == FOLDER))).scalar_one()
    assert row.name == "certs/web (2)"


@pytest.mark.asyncio
async def test_a_claimed_secret_a_step_rewrites_is_hegemonys_from_then_on(
    api_client, db_session, default_org, backend, store
):
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=default_org.id,
            name="web key",
            backend_id=backend.id,
            folder=FOLDER,
            claimed=True,
        )
    )
    store.data[FOLDER] = {"key_b64": "old-key-material-0001"}
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)

    response = await _call(
        api_client, run, step_run, "write", path="certs/web", values={"key_b64": VALUE}
    )

    assert response.status_code == 200, response.text
    row = (await db_session.execute(select(Secret).where(Secret.folder == FOLDER))).scalar_one()
    await db_session.refresh(row)
    assert (row.name, row.claimed, row.updated_by) == ("web key", False, f"run:{run.id}")


@pytest.mark.asyncio
async def test_a_write_racing_another_for_a_new_path_records_on_its_row(
    api_client, db_session, default_org, backend, store, monkeypatch
):
    """Two steps create the same new path: the second commit conflicts and is retried once."""
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)
    real_record = service._record_write
    calls = 0
    # Plain ids: the retry's rollback expires the rows this session loaded.
    org_id, backend_id, run_id = default_org.id, backend.id, run.id

    async def _racing_record(db, record):
        nonlocal calls
        calls += 1
        if calls == 1:
            # The other step's row arrives between this write's read and its commit.
            row_id = await real_record(db, record)
            db.add(
                Secret(
                    id=uuid4(),
                    org_id=org_id,
                    name="other step",
                    backend_id=backend_id,
                    folder=FOLDER,
                )
            )
            return row_id
        db.add(
            Secret(
                id=uuid4(),
                org_id=org_id,
                name="other step",
                backend_id=backend_id,
                folder=FOLDER,
            )
        )
        await db.commit()
        return await real_record(db, record)

    monkeypatch.setattr(service, "_record_write", _racing_record)

    response = await _call(
        api_client, run, step_run, "write", path="certs/web", values={"key_b64": VALUE}
    )

    assert response.status_code == 200, response.text
    assert calls == 2
    [row] = (await db_session.execute(select(Secret).where(Secret.folder == FOLDER))).scalars()
    await db_session.refresh(row)
    assert (row.name, row.updated_by) == ("other step", f"run:{run_id}")
    [audit] = await _audits(db_session, "entity.created")
    assert audit.resource_id == str(row.id)


@pytest.mark.asyncio
async def test_a_write_that_cannot_be_recorded_says_it_was_written(
    api_client, db_session, default_org, backend, store, monkeypatch
):
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)

    async def _db_down(db, record):
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    monkeypatch.setattr(service, "_record_write", _db_down)

    response = await _call(
        api_client, run, step_run, "write", path="certs/web", values={"key_b64": VALUE}
    )

    assert response.status_code == 503
    assert "written, but its record and audit entry could not be saved" in response.json()["detail"]
    assert store.data[FOLDER] == {"key_b64": VALUE}
    assert VALUE not in response.text


@pytest.mark.asyncio
async def test_a_path_another_organization_holds_is_refused(
    api_client, db_session, default_org, second_org, backend, store
):
    db_session.add(
        Secret(
            id=uuid4(),
            org_id=second_org.id,
            name="legacy",
            backend_id=backend.id,
            folder=FOLDER,
        )
    )
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)

    response = await _call(
        api_client, run, step_run, "write", path="certs/web", values={"key_b64": VALUE}
    )

    assert response.status_code == 409
    assert "Another organization" in response.json()["detail"]
    assert ("write", FOLDER) not in store.calls


# --- refusals ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_writes_are_off_until_the_organization_turns_them_on(
    api_client, db_session, default_org, backend, store
):
    run, step_run = await _step(db_session, default_org.id)

    response = await _call(
        api_client, run, step_run, "write", path="certs/web", values={"key_b64": VALUE}
    )

    assert response.status_code == 403
    assert "has not enabled secret writes by steps" in response.json()["detail"]
    assert store.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["certsx/web", "cert", "other/certs/web"])
async def test_a_path_outside_the_prefixes_is_refused(
    api_client, db_session, default_org, backend, store, path
):
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)

    response = await _call(api_client, run, step_run, "read", path=path)

    assert response.status_code == 403
    assert "allowed prefixes: certs" in response.json()["detail"]
    assert store.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    ["", "/certs/web", "certs/web/", "certs//web", "certs/../web", "certs/.hidden", "a/b/c/d"]
    + ["vault://orgs/x/secrets/a", "certs/w eb", "x" * 201],
)
async def test_a_malformed_path_is_refused(
    api_client, db_session, default_org, backend, store, path
):
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)

    response = await _call(api_client, run, step_run, "write", path=path, values={"k": VALUE})

    assert response.status_code == 422, response.text
    assert store.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("values", "status"),
    [
        ({}, 422),
        ({"1bad": VALUE}, 422),
        ({"has space": VALUE}, 422),
        ({"key": 12345678901234}, 422),
        ({"key": "x" * (service.MAX_VALUE_BYTES + 1)}, 413),
        ({f"k{i}": "v" for i in range(service.MAX_KEYS + 1)}, 413),
    ],
)
async def test_malformed_or_oversized_values_are_refused_without_echoing_them(
    api_client, db_session, default_org, backend, store, values, status
):
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)

    response = await _call(api_client, run, step_run, "write", path="certs/web", values=values)

    assert response.status_code == status, response.text
    assert "12345678901234" not in response.text
    assert store.calls == []


@pytest.mark.asyncio
async def test_only_a_running_step_of_a_writing_handler_may_call(
    api_client, db_session, default_org, backend, store
):
    await _allow(db_session, default_org, "certs")
    ended_run, ended_run_step = await _step(
        db_session, default_org.id, run_status=RunStatus.SUCCESS
    )
    run, finished_step = await _step(db_session, default_org.id, step_status=StepStatus.SUCCESS)
    _, other_runs_step = await _step(db_session, default_org.id)
    _, plain_step = await _step(db_session, default_org.id, handler="container.run")
    plain_run = await db_session.get(Run, plain_step.run_id)

    cases = [
        (ended_run, ended_run_step, 409, "The run has ended"),
        (run, finished_step, 409, "The step is not running"),
        (run, other_runs_step, 404, "Step run not found"),
        (plain_run, plain_step, 403, "does not declare that it writes secrets"),
    ]
    for case_run, case_step, status, message in cases:
        response = await _call(api_client, case_run, case_step, "read", path="certs/web")
        assert response.status_code == status, (message, response.text)
        assert message in response.json()["detail"]
    assert store.calls == []


@pytest.mark.asyncio
async def test_a_read_only_backend_refuses_writes_and_deletes_but_serves_reads(
    api_client, db_session, default_org, backend, store
):
    backend.read_only = True
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)
    store.data[FOLDER] = {"key_b64": VALUE}

    write = await _call(api_client, run, step_run, "write", path="certs/web", values={"k": VALUE})
    delete = await _call(api_client, run, step_run, "delete", path="certs/web")
    read = await _call(api_client, run, step_run, "read", path="certs/web")

    assert (write.status_code, delete.status_code) == (403, 403)
    assert "read-only" in write.json()["detail"]
    assert read.status_code == 200 and read.json() == {"values": {"key_b64": VALUE}}


@pytest.mark.asyncio
async def test_the_shared_organization_never_lets_steps_write(
    api_client, db_session, second_org, backend, store
):
    second_org.is_shared = True
    await _allow(db_session, second_org, "certs")
    run, step_run = await _step(db_session, second_org.id)

    response = await _call(api_client, run, step_run, "read", path="certs/web")

    assert response.status_code == 403
    assert "shared organization" in response.json()["detail"]


@pytest.mark.asyncio
async def test_each_organization_writes_under_its_own_root(
    api_client, db_session, second_org, backend, store
):
    await _allow(db_session, second_org, "certs")
    run, step_run = await _step(db_session, second_org.id)

    response = await _call(
        api_client, run, step_run, "write", path="certs/web", values={"k": VALUE}
    )

    assert response.status_code == 200, response.text
    assert list(store.data) == ["orgs/org-b/secrets/certs/web"]


@pytest.mark.asyncio
async def test_without_a_default_backend_the_store_is_unavailable(
    api_client, db_session, default_org, store
):
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)

    response = await _call(api_client, run, step_run, "read", path="certs/web")

    assert response.status_code == 503
    assert "No default secrets backend" in response.json()["detail"]


# --- reads and deletes -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_read_returns_the_values_or_null_and_is_audited(
    api_client, db_session, default_org, backend, store
):
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)
    store.data[FOLDER] = {"key_b64": VALUE, "serial": 42}

    found = await _call(api_client, run, step_run, "read", path="certs/web")
    missing = await _call(api_client, run, step_run, "read", path="certs/none")

    assert found.json() == {"values": {"key_b64": VALUE, "serial": "42"}}
    assert missing.json() == {"values": None}
    reads = await _audits(db_session, "entity.read")
    assert [(a.details_json["path"], a.details_json["found"]) for a in reads] == [
        ("certs/web", True),
        ("certs/none", False),
    ]
    assert all(VALUE not in str(a.details_json) for a in reads)


@pytest.mark.asyncio
async def test_a_delete_removes_the_secret_and_its_record(
    api_client, db_session, default_org, backend, store
):
    await _allow(db_session, default_org, "certs")
    run, step_run = await _step(db_session, default_org.id)
    written = await _call(api_client, run, step_run, "write", path="certs/web", values={"k": VALUE})
    assert written.status_code == 200

    deleted = await _call(api_client, run, step_run, "delete", path="certs/web")
    again = await _call(api_client, run, step_run, "delete", path="certs/web")

    assert deleted.json() == {"deleted": True}
    assert again.json() == {"deleted": False}
    assert FOLDER not in store.data
    assert (await db_session.execute(select(Secret).where(Secret.folder == FOLDER))).first() is None
    deletes = await _audits(db_session, "entity.deleted")
    assert [a.details_json["existed"] for a in deletes] == [True, False]


# --- the organization's policy -----------------------------------------------------------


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


@pytest.mark.asyncio
async def test_the_policy_is_off_by_default_and_says_where_secrets_land(db_session, backend):
    with org_context_vars(DEFAULT_ORG_ID):
        policy = await router.get_step_write_policy(DEFAULT_ORG_CTX, db_session)

    assert policy.enabled is False and policy.prefixes == []
    assert policy.root == "orgs/default/secrets/"
    assert policy.reference_root == "vault://orgs/default/secrets/"
    assert policy.shared_organization is False


@pytest.mark.asyncio
async def test_an_admin_turns_writes_on_for_normalized_prefixes(db_session, default_org):
    body = router.StepSecretWritePolicyUpdate(
        enabled=True, prefixes=[" /tls/certs/ ", "tls/certs", "tls/acme"]
    )
    with org_context_vars(DEFAULT_ORG_ID):
        policy = await router.update_step_write_policy(body, _admin(), DEFAULT_ORG_CTX, db_session)

    assert policy.enabled is True
    assert policy.prefixes == ["tls/certs", "tls/acme"]
    assert policy.reference_root is None  # no default backend in this test
    await db_session.refresh(default_org)
    assert service.policy_of(default_org).allows("tls/certs/web-current")
    [audit] = await _audits(db_session, "org.updated")
    assert audit.details_json["after"] == {
        "step_secret_writes": {"enabled": True, "prefixes": ["tls/certs", "tls/acme"]}
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["../x", "a/b/c/d", "vault://x", ""])
async def test_a_malformed_prefix_is_refused(db_session, default_org, prefix):
    body = router.StepSecretWritePolicyUpdate(enabled=True, prefixes=[prefix])
    with org_context_vars(DEFAULT_ORG_ID), pytest.raises(HTTPException) as exc:
        await router.update_step_write_policy(body, _admin(), DEFAULT_ORG_CTX, db_session)

    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_the_shared_organization_cannot_turn_writes_on(db_session, default_org):
    default_org.is_shared = True
    await db_session.commit()
    body = router.StepSecretWritePolicyUpdate(enabled=True, prefixes=["certs"])

    with org_context_vars(DEFAULT_ORG_ID), pytest.raises(HTTPException) as exc:
        await router.update_step_write_policy(body, _admin(), DEFAULT_ORG_CTX, db_session)

    assert exc.value.status_code == 409


def test_a_prefix_allows_itself_and_what_is_below_it_only():
    policy = service.build_policy(True, ["tls/certs"])

    assert policy.allows("tls/certs")
    assert policy.allows("tls/certs/web")
    assert not policy.allows("tls/certs-old/web")
    assert not policy.allows("tls")
    assert not service.build_policy(False, ["tls/certs"]).allows("tls/certs/web")


def test_an_unreadable_stored_policy_allows_nothing():
    org = Organization(id=uuid4(), slug="o", name="O")
    org.settings_json = {"step_secret_writes": {"enabled": True, "prefixes": ["../etc", 7]}}

    assert service.policy_of(org) == service.StepSecretWritePolicy(enabled=True, prefixes=())
    org.settings_json = {"step_secret_writes": "on"}
    assert service.policy_of(org).enabled is False
