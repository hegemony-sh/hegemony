# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Registry credentials: per-organization logins for external container registries.

The REST surface stores a host, a username and a secret *reference*; the
password value never reaches the API. Rows are strictly organization-scoped
for every mutation and the login test, while list/get admit the shared
organization's rows in redacted form.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

import apps.api.routers.registry_credentials as rc_router
from apps.api.models import AuditLog, Organization, RegistryCredential
from apps.api.routers.internal import get_run_registry_credentials_internal
from apps.api.routers.registry_credentials import (
    delete_registry_credential,
    get_registry_credential,
    list_registry_credentials,
    test_registry_credential as probe_credential_endpoint,
    update_registry_credential,
)
from apps.api.schemas import RegistryCredentialUpdate
from apps.api.schemas_config_exchange import RegistryCredentialBundle
from apps.api.services.registry_credentials import RegistryProbeOutcome
from apps.api.services.sync.platform.errors import PlatformSyncError
from apps.api.services.sync.serialization.adapters.registry_credential import (
    RegistryCredentialAdapter,
)
from packages.core.enums import AuditResourceType
from tests.tenancy_helpers import DEFAULT_ORG_CTX, org_context_vars

REF = "{{ secret('vault://orgs/default/registry/ghcr') }}"
OTHER_REF = "{{ secret('vault://orgs/default/registry/hub') }}"


def _row(org_id, *, host: str, username: str = "robot", password_ref: str = REF):
    return RegistryCredential(
        id=uuid4(),
        org_id=org_id,
        host=host,
        username=username,
        password_ref=password_ref,
        created_at=datetime.now(UTC),
    )


@pytest_asyncio.fixture
async def shared_org(db_session):
    org = Organization(
        id=uuid4(), slug="shared", name="Shared Standards", is_active=True, is_shared=True
    )
    db_session.add(org)
    await db_session.commit()
    await db_session.refresh(org)
    return org


class TestCrud:
    @pytest.mark.asyncio
    async def test_create_normalizes_the_host_and_keeps_only_the_reference(
        self, api_client, db_session
    ):
        resp = await api_client.post(
            "/registry-credentials",
            json={
                "host": "Index.Docker.IO",
                "username": "robot",
                "password_ref": REF,
                "description": "Docker Hub",
            },
        )
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["host"] == "docker.io"
        assert body["password_ref"] == REF
        assert body["password_ref_set"] is True
        assert body["shared"] is False
        assert body["last_connected_at"] is None

        stored = (await db_session.execute(select(RegistryCredential))).scalar_one()
        assert stored.host == "docker.io"
        assert stored.password_ref == REF

        audit = (
            await db_session.execute(
                select(AuditLog).where(
                    AuditLog.resource_type == AuditResourceType.REGISTRY_CREDENTIAL.value
                )
            )
        ).scalar_one()
        assert audit.event_type == "entity.created"
        assert audit.resource_name == "docker.io"
        assert REF in json.dumps(audit.details_json)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            {"host": "ghcr.io", "username": "robot", "password_ref": "plaintext-token"},
            {"host": "ghcr.io", "username": "robot", "password_ref": "{{ env('TOKEN') }}"},
            {"host": "https://ghcr.io", "username": "robot", "password_ref": REF},
            {"host": "ghcr.io/owner", "username": "robot", "password_ref": REF},
            {"host": "ghcr.io", "username": "", "password_ref": REF},
        ],
        ids=["plaintext", "env-helper", "scheme", "path", "empty-username"],
    )
    async def test_invalid_payloads_are_refused(self, api_client, payload):
        resp = await api_client.post("/registry-credentials", json=payload)
        assert resp.status_code == 422, resp.text

    @pytest.mark.asyncio
    async def test_one_credential_per_host_per_organization(self, api_client):
        first = await api_client.post(
            "/registry-credentials",
            json={"host": "ghcr.io", "username": "a", "password_ref": REF},
        )
        assert first.status_code == 201, first.text
        second = await api_client.post(
            "/registry-credentials",
            json={"host": "GHCR.IO", "username": "b", "password_ref": OTHER_REF},
        )
        assert second.status_code == 409
        assert second.json()["detail"] == "A credential for ghcr.io already exists"

        other = await api_client.post(
            "/registry-credentials",
            json={"host": "quay.io", "username": "c", "password_ref": REF},
        )
        assert other.status_code == 201
        moved = await api_client.patch(
            f"/registry-credentials/{other.json()['id']}", json={"host": "ghcr.io"}
        )
        assert moved.status_code == 409

    @pytest.mark.asyncio
    async def test_update_resets_the_tested_marker_and_null_fields_are_refused(
        self, api_client, db_session
    ):
        created = await api_client.post(
            "/registry-credentials",
            json={"host": "ghcr.io", "username": "robot", "password_ref": REF},
        )
        credential_id = created.json()["id"]
        row = await db_session.get(RegistryCredential, UUID(credential_id))
        assert row is not None
        row.last_connected_at = datetime.now(UTC)
        await db_session.commit()

        note = await api_client.patch(
            f"/registry-credentials/{credential_id}", json={"description": "CI robot"}
        )
        assert note.status_code == 200, note.text
        assert note.json()["description"] == "CI robot"
        assert note.json()["last_connected_at"] is not None

        login = await api_client.patch(
            f"/registry-credentials/{credential_id}", json={"username": "other-robot"}
        )
        assert login.status_code == 200, login.text
        assert login.json()["username"] == "other-robot"
        assert login.json()["last_connected_at"] is None

        nulled = await api_client.patch(
            f"/registry-credentials/{credential_id}", json={"password_ref": None}
        )
        assert nulled.status_code == 400

        events = (
            await db_session.execute(
                select(AuditLog.event_type)
                .where(AuditLog.resource_type == AuditResourceType.REGISTRY_CREDENTIAL.value)
                .order_by(AuditLog.ts.asc())
            )
        ).scalars()
        assert list(events) == ["entity.created", "entity.updated", "entity.updated"]

    @pytest.mark.asyncio
    async def test_delete_removes_the_row_and_is_audited(self, api_client, db_session):
        created = await api_client.post(
            "/registry-credentials",
            json={"host": "ghcr.io", "username": "robot", "password_ref": REF},
        )
        credential_id = created.json()["id"]
        resp = await api_client.delete(f"/registry-credentials/{credential_id}")
        assert resp.status_code == 204
        fetched = await api_client.get(f"/registry-credentials/{credential_id}")
        assert fetched.status_code == 404
        second_delete = await api_client.delete(f"/registry-credentials/{credential_id}")
        assert second_delete.status_code == 404
        deleted = (
            await db_session.execute(
                select(AuditLog).where(
                    AuditLog.resource_type == AuditResourceType.REGISTRY_CREDENTIAL.value,
                    AuditLog.event_type == "entity.deleted",
                )
            )
        ).scalar_one()
        assert deleted.resource_id == credential_id

    @pytest.mark.asyncio
    async def test_other_organizations_rows_are_invisible(self, api_client, db_session, second_org):
        foreign = _row(second_org.id, host="ghcr.io")
        db_session.add(foreign)
        await db_session.commit()

        listed = await api_client.get("/registry-credentials")
        assert listed.status_code == 200
        assert listed.json() == []
        fetched = await api_client.get(f"/registry-credentials/{foreign.id}")
        patched = await api_client.patch(
            f"/registry-credentials/{foreign.id}", json={"username": "x"}
        )
        deleted = await api_client.delete(f"/registry-credentials/{foreign.id}")
        probed = await api_client.post(f"/registry-credentials/{foreign.id}/test")
        assert [r.status_code for r in (fetched, patched, deleted, probed)] == [404, 404, 404, 404]

        # The other organization can use the same host for its own login.
        mine = await api_client.post(
            "/registry-credentials",
            json={"host": "ghcr.io", "username": "robot", "password_ref": REF},
        )
        assert mine.status_code == 201, mine.text


class TestSharedOrganizationReadThrough:
    @pytest.mark.asyncio
    async def test_shared_rows_are_listed_redacted(self, db_session, default_org, shared_org):
        own = _row(default_org.id, host="ghcr.io")
        shared = _row(shared_org.id, host="quay.io", password_ref=OTHER_REF)
        db_session.add_all([own, shared])
        await db_session.commit()

        with org_context_vars(default_org.id, shared_org.id):
            listed = await list_registry_credentials(org=DEFAULT_ORG_CTX, db=db_session)
            fetched = await get_registry_credential(
                credential_id=shared.id, org=DEFAULT_ORG_CTX, db=db_session
            )

        by_host = {item.host: item for item in listed}
        assert set(by_host) == {"ghcr.io", "quay.io"}
        assert by_host["ghcr.io"].shared is False
        assert by_host["ghcr.io"].password_ref == REF
        assert by_host["quay.io"].shared is True
        assert by_host["quay.io"].password_ref is None
        assert by_host["quay.io"].password_ref_set is True
        assert fetched.shared is True and fetched.password_ref is None

        with org_context_vars(default_org.id):
            alone = await list_registry_credentials(org=DEFAULT_ORG_CTX, db=db_session)
        assert [item.host for item in alone] == ["ghcr.io"]

    @pytest.mark.asyncio
    async def test_shared_rows_cannot_be_changed_or_probed(
        self, db_session, default_org, shared_org
    ):
        shared = _row(shared_org.id, host="quay.io", password_ref=OTHER_REF)
        db_session.add(shared)
        await db_session.commit()

        with org_context_vars(default_org.id, shared_org.id):
            with pytest.raises(HTTPException) as updated:
                await update_registry_credential(
                    credential_id=shared.id,
                    request=RegistryCredentialUpdate(username="x"),
                    org=DEFAULT_ORG_CTX,
                    principal=None,
                    db=db_session,
                )
            with pytest.raises(HTTPException) as deleted:
                await delete_registry_credential(
                    credential_id=shared.id, org=DEFAULT_ORG_CTX, principal=None, db=db_session
                )
            with pytest.raises(HTTPException) as probed:
                await probe_credential_endpoint(
                    credential_id=shared.id, org=DEFAULT_ORG_CTX, db=db_session
                )
        assert (updated.value.status_code, deleted.value.status_code, probed.value.status_code) == (
            404,
            404,
            404,
        )


class _FakeResolver:
    def __init__(self, value):
        self._value = value

    def resolve_string(self, template: str) -> str:
        if isinstance(self._value, Exception):
            raise self._value
        return self._value


class TestLoginProbeEndpoint:
    @pytest.mark.asyncio
    async def test_private_hosts_are_refused_before_any_request(self, api_client, monkeypatch):
        async def _resolver(_db, _org_id, _refs):
            return _FakeResolver("the-password")

        def _unexpected(*_args, **_kwargs):  # pragma: no cover - guard
            raise AssertionError("the registry must not be contacted")

        # The real probe with the real guard: the private literal is refused
        # before any connection is opened.
        monkeypatch.setattr(rc_router, "build_org_scoped_resolver", _resolver)
        monkeypatch.setattr(httpx.AsyncClient, "get", _unexpected)
        created = await api_client.post(
            "/registry-credentials",
            json={"host": "10.0.0.5:5000", "username": "robot", "password_ref": REF},
        )
        assert created.status_code == 201, created.text
        resp = await api_client.post(f"/registry-credentials/{created.json()['id']}/test")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is False
        assert body["error_kind"] == "endpoint_invalid"
        assert body["host"] == "10.0.0.5:5000"
        assert "private" in body["message"]

    @pytest.mark.asyncio
    async def test_a_verified_login_stamps_last_connected_at(self, api_client, monkeypatch):
        seen: list[tuple[str, str, str]] = []

        async def _resolver(_db, _org_id, _refs):
            return _FakeResolver("the-password")

        async def _probe(host, username, password, **kwargs):
            assert kwargs["url_guard"] is not None
            seen.append((host, username, password))
            return RegistryProbeOutcome(ok=True, message="Login verified")

        monkeypatch.setattr(rc_router, "validate_url_for_ssrf", lambda _url: None)
        monkeypatch.setattr(rc_router, "build_org_scoped_resolver", _resolver)
        monkeypatch.setattr(rc_router, "probe_registry_login", _probe)

        created = await api_client.post(
            "/registry-credentials",
            json={"host": "ghcr.io", "username": "robot", "password_ref": REF},
        )
        credential_id = created.json()["id"]
        resp = await api_client.post(f"/registry-credentials/{credential_id}/test")
        assert resp.status_code == 200, resp.text
        assert resp.json() == {
            "ok": True,
            "host": "ghcr.io",
            "message": "Login verified",
            "error_kind": None,
        }
        assert seen == [("ghcr.io", "robot", "the-password")]

        fetched = await api_client.get(f"/registry-credentials/{credential_id}")
        assert fetched.json()["last_connected_at"] is not None

    @pytest.mark.asyncio
    async def test_an_unresolvable_reference_reports_the_class_name_only(
        self, api_client, monkeypatch
    ):
        async def _resolver(_db, _org_id, _refs):
            return _FakeResolver(KeyError("vault://orgs/default/registry/ghcr"))

        monkeypatch.setattr(rc_router, "validate_url_for_ssrf", lambda _url: None)
        monkeypatch.setattr(rc_router, "build_org_scoped_resolver", _resolver)

        created = await api_client.post(
            "/registry-credentials",
            json={"host": "ghcr.io", "username": "robot", "password_ref": REF},
        )
        resp = await api_client.post(f"/registry-credentials/{created.json()['id']}/test")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is False
        assert body["error_kind"] == "auth"
        assert "KeyError" in body["message"]
        assert "vault://" not in body["message"]


class TestInternalRoute:
    @pytest.mark.asyncio
    async def test_returns_the_run_organizations_references_only(
        self, db_session, default_org, second_org, sample_run
    ):
        db_session.add_all(
            [
                _row(default_org.id, host="quay.io", username="q", password_ref=OTHER_REF),
                _row(default_org.id, host="ghcr.io"),
                _row(second_org.id, host="ghcr.io", username="other"),
            ]
        )
        await db_session.commit()

        rows = await get_run_registry_credentials_internal(run_id=sample_run.id, db=db_session)
        assert [(r.host, r.username, r.password_ref) for r in rows] == [
            ("ghcr.io", "robot", REF),
            ("quay.io", "q", OTHER_REF),
        ]

    @pytest.mark.asyncio
    async def test_unknown_run_is_404(self, db_session):
        with pytest.raises(HTTPException) as exc:
            await get_run_registry_credentials_internal(run_id=uuid4(), db=db_session)
        assert exc.value.status_code == 404


class TestSyncAdapter:
    def test_bundle_schema_normalizes_the_host_and_refuses_plaintext(self):
        bundle = RegistryCredentialBundle(
            host="Index.Docker.IO", username="robot", password_ref=f" {REF} "
        )
        assert (bundle.host, bundle.password_ref) == ("docker.io", REF)
        with pytest.raises(ValidationError):
            RegistryCredentialBundle(host="https://ghcr.io", username="robot", password_ref=REF)
        with pytest.raises(ValidationError):
            RegistryCredentialBundle(host="ghcr.io", username="robot", password_ref="plaintext")

    @pytest.mark.asyncio
    async def test_import_normalizes_the_host_and_exports_the_reference_verbatim(
        self, db_session, default_org
    ):
        adapter = RegistryCredentialAdapter()
        with org_context_vars(default_org.id):
            await adapter.apply_upsert(
                db_session,
                "GHCR.IO",
                {"host": "GHCR.IO", "username": "robot", "password_ref": f" {REF} "},
            )
            await db_session.commit()
            items = await adapter.export_items(db_session)
        assert [(i.natural_key, i.relative_path) for i in items] == [
            ("ghcr.io", "registry_credentials/ghcr.io.yaml")
        ]
        assert items[0].payload["password_ref"] == REF

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            {"host": "ghcr.io", "username": "robot", "password_ref": "plaintext"},
            {"host": "ghcr.io", "username": "robot", "password_ref": "{{ file('/run/x') }}"},
            {"host": "https://ghcr.io", "username": "robot", "password_ref": REF},
            {"host": "ghcr.io", "username": "", "password_ref": REF},
        ],
        ids=["plaintext", "file-helper", "scheme", "empty-username"],
    )
    async def test_import_refuses_what_the_api_refuses(self, db_session, default_org, payload):
        with org_context_vars(default_org.id):
            with pytest.raises(PlatformSyncError) as exc:
                await RegistryCredentialAdapter().apply_upsert(db_session, "ghcr.io", payload)
        assert exc.value.code == "BUNDLE_INVALID"
