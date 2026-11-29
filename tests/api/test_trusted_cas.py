# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Trusted CAs: the CA certificates an organization's steps trust beyond the system store.

The REST surface stores one checked certificate per entry, with its subject,
fingerprint and validity derived from it. Rows are strictly organization
scoped: another organization's entries are never listed, changed or applied,
and the bundle a run's steps get is the run organization's own, never the
shared organization's and never two lists combined.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi import HTTPException
from sqlalchemy import select

from apps.api.models import AuditLog, Organization, Run, TrustedCa
from apps.api.routers.trusted_cas import get_run_trusted_cas_internal
from apps.api.services.trusted_cas import parse_trusted_ca
from apps.api.utils.pem import certificate_bundle_problem
from packages.core.enums import AuditResourceType, RunStatus


def _ca(
    name: str = "Lab Root CA", *, key: ec.EllipticCurvePrivateKey | None = None
) -> tuple[str, x509.Certificate, ec.EllipticCurvePrivateKey]:
    key = key or ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Lab"),
            x509.NameAttribute(NameOID.COMMON_NAME, name),
        ]
    )
    now = datetime.now(UTC).replace(microsecond=0)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode("ascii"), cert, key


def _row(org_id, pem: str, name: str, *, created_at: datetime | None = None) -> TrustedCa:
    facts = parse_trusted_ca(pem)
    return TrustedCa(
        id=uuid4(),
        org_id=org_id,
        name=name,
        pem=facts.pem,
        subject=facts.subject,
        fingerprint_sha256=facts.fingerprint_sha256,
        not_before=facts.not_before,
        not_after=facts.not_after,
        created_at=created_at or datetime.now(UTC),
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


class TestParsing:
    def test_derives_the_subject_fingerprint_and_validity(self):
        pem, cert, _ = _ca()
        facts = parse_trusted_ca("Bag Attributes: friendly\n" + pem + "\ntrailing text\n")
        assert facts.pem == pem
        assert facts.subject == "CN=Lab Root CA,O=Lab"
        assert facts.fingerprint_sha256 == cert.fingerprint(hashes.SHA256()).hex()
        assert len(facts.fingerprint_sha256) == 64
        assert facts.not_before == cert.not_valid_before_utc
        assert facts.not_after == cert.not_valid_after_utc

    def test_a_private_key_is_refused_even_beside_the_certificate(self):
        pem, _, key = _ca()
        key_pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")
        with pytest.raises(ValueError, match="private key") as exc:
            parse_trusted_ca(pem + key_pem)
        # The reason never quotes what was pasted.
        assert "MI" not in str(exc.value)

    @pytest.mark.parametrize(
        ("text", "reason"),
        [
            ("", "non-empty"),
            ("just text", "valid PEM-encoded certificate"),
            ("-----BEGIN CERTIFICATE-----\nnot base64!\n-----END CERTIFICATE-----\n", "invalid"),
            (
                "-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----\n",
                "certificates only",
            ),
            ("-----BEGIN CERTIFICATE-----\n" + "A" * 70_000 + "\n", "exceeds"),
        ],
        ids=["empty", "no-pem", "bad-body", "public-key", "too-large"],
    )
    def test_what_is_not_one_readable_certificate_is_refused(self, text, reason):
        with pytest.raises(ValueError, match=reason):
            parse_trusted_ca(text)

    def test_one_certificate_per_entry(self):
        first, _, _ = _ca("One")
        second, _, _ = _ca("Two")
        with pytest.raises(ValueError, match="holds 2 certificates"):
            parse_trusted_ca(first + second)

    def test_the_webhook_bundle_rules_are_the_shared_ones(self):
        first, _, _ = _ca("One")
        second, _, _ = _ca("Two")
        # A webhook's bundle may hold several certificates.
        assert certificate_bundle_problem(first + second) is None
        assert certificate_bundle_problem("") == "must be a non-empty PEM string"
        assert certificate_bundle_problem("x" * 64_001) == "exceeds 64000 bytes"


class TestCrud:
    @pytest.mark.asyncio
    async def test_create_derives_the_fields_and_is_audited(self, api_client, db_session):
        pem, cert, _ = _ca()
        resp = await api_client.post("/trusted-cas", json={"name": " Lab PKI ", "pem": pem})
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["name"] == "Lab PKI"
        assert body["pem"] == pem
        assert body["subject"] == "CN=Lab Root CA,O=Lab"
        assert body["fingerprint_sha256"] == cert.fingerprint(hashes.SHA256()).hex()
        assert body["not_after"].startswith(cert.not_valid_after_utc.date().isoformat())

        audit = (
            await db_session.execute(
                select(AuditLog).where(
                    AuditLog.resource_type == AuditResourceType.TRUST_ANCHOR.value
                )
            )
        ).scalar_one()
        assert audit.event_type == "entity.created"
        assert audit.resource_name == "Lab PKI"
        assert body["fingerprint_sha256"] in json.dumps(audit.details_json)

        listed = await api_client.get("/trusted-cas")
        assert [row["id"] for row in listed.json()] == [body["id"]]
        fetched = await api_client.get(f"/trusted-cas/{body['id']}")
        assert fetched.json() == body

    @pytest.mark.asyncio
    async def test_a_certificate_trusted_already_is_refused(self, api_client):
        pem, _, _ = _ca()
        first = await api_client.post("/trusted-cas", json={"name": "Lab PKI", "pem": pem})
        assert first.status_code == 201, first.text
        again = await api_client.post("/trusted-cas", json={"name": "Again", "pem": pem})
        assert again.status_code == 409
        assert "trusted already as 'Lab PKI'" in again.json()["detail"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            # Split so the source holds no PEM key block for secret scanners to flag.
            {"name": "x", "pem": "-----BEGIN RSA " + "PRIVATE KEY-----\nAA\n-----END RSA KEY"},
            {"name": "x", "pem": "not a certificate"},
            {"name": "   ", "pem": "PEM"},
            {"name": "x", "pem": "A" * 64_001},
        ],
        ids=["private-key", "not-pem", "blank-name", "too-large"],
    )
    async def test_invalid_payloads_are_refused(self, api_client, payload):
        resp = await api_client.post("/trusted-cas", json=payload)
        assert resp.status_code in (400, 422), resp.text

    @pytest.mark.asyncio
    async def test_rename_and_delete_are_audited(self, api_client, db_session):
        pem, _, _ = _ca()
        created = (await api_client.post("/trusted-cas", json={"name": "Old", "pem": pem})).json()
        renamed = await api_client.patch(f"/trusted-cas/{created['id']}", json={"name": "New"})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["name"] == "New"
        assert renamed.json()["fingerprint_sha256"] == created["fingerprint_sha256"]
        deleted = await api_client.delete(f"/trusted-cas/{created['id']}")
        assert deleted.status_code == 204
        assert (await db_session.execute(select(TrustedCa))).scalars().all() == []
        events = (
            (
                await db_session.execute(
                    select(AuditLog.event_type).where(
                        AuditLog.resource_type == AuditResourceType.TRUST_ANCHOR.value
                    )
                )
            )
            .scalars()
            .all()
        )
        assert sorted(events) == ["entity.created", "entity.deleted", "entity.updated"]

    @pytest.mark.asyncio
    async def test_other_organizations_rows_are_invisible(self, api_client, db_session, second_org):
        pem, _, _ = _ca()
        foreign = _row(second_org.id, pem, "Theirs")
        db_session.add(foreign)
        await db_session.commit()

        assert (await api_client.get("/trusted-cas")).json() == []
        fetched = await api_client.get(f"/trusted-cas/{foreign.id}")
        patched = await api_client.patch(f"/trusted-cas/{foreign.id}", json={"name": "x"})
        deleted = await api_client.delete(f"/trusted-cas/{foreign.id}")
        assert [r.status_code for r in (fetched, patched, deleted)] == [404, 404, 404]

        # The same certificate may be trusted by this organization too.
        mine = await api_client.post("/trusted-cas", json={"name": "Ours", "pem": pem})
        assert mine.status_code == 201, mine.text

    @pytest.mark.asyncio
    async def test_the_shared_organizations_rows_are_not_listed(
        self, api_client, db_session, shared_org
    ):
        pem, _, _ = _ca()
        db_session.add(_row(shared_org.id, pem, "Shared CA"))
        await db_session.commit()
        assert (await api_client.get("/trusted-cas")).json() == []


class TestInternalBundle:
    @pytest.mark.asyncio
    async def test_a_run_gets_its_own_organizations_list_only(
        self, db_session, default_org, second_org, shared_org, sample_run
    ):
        older, _, _ = _ca("Older")
        newer, _, _ = _ca("Newer")
        theirs, _, _ = _ca("Theirs")
        shared, _, _ = _ca("Shared")
        now = datetime.now(UTC)
        db_session.add_all(
            [
                _row(default_org.id, newer, "B", created_at=now),
                _row(default_org.id, older, "A", created_at=now - timedelta(hours=1)),
                _row(second_org.id, theirs, "Theirs"),
                _row(shared_org.id, shared, "Shared"),
            ]
        )
        await db_session.commit()

        bundle = await get_run_trusted_cas_internal(run_id=sample_run.id, db=db_session)
        assert bundle.count == 2
        assert bundle.pem == older + newer
        assert theirs not in bundle.pem and shared not in bundle.pem

    @pytest.mark.asyncio
    async def test_a_shared_flow_run_for_a_consumer_gets_the_consumers_list(
        self, db_session, second_org, shared_org, sample_flow
    ):
        """The run's organization decides, not the flow's: a consumer running a flow the
        shared organization owns trusts its own CAs, never the shared organization's."""
        consumer, _, _ = _ca("Consumer")
        shared, _, _ = _ca("Shared")
        sample_flow.org_id = shared_org.id
        run = Run(
            id=uuid4(),
            org_id=second_org.id,
            name="Shared flow run",
            flow_id=sample_flow.id,
            flow_version=sample_flow.version,
            flow_name=sample_flow.name,
            workflow_id=f"test-workflow-{uuid4().hex[:8]}",
            status=RunStatus.PENDING,
        )
        db_session.add_all(
            [run, _row(second_org.id, consumer, "Consumer"), _row(shared_org.id, shared, "S")]
        )
        await db_session.commit()

        bundle = await get_run_trusted_cas_internal(run_id=run.id, db=db_session)
        assert (bundle.pem, bundle.count) == (consumer, 1)

    @pytest.mark.asyncio
    async def test_an_organization_without_trusted_cas_gets_an_empty_bundle(
        self, db_session, sample_run
    ):
        bundle = await get_run_trusted_cas_internal(run_id=sample_run.id, db=db_session)
        assert (bundle.pem, bundle.count) == ("", 0)

    @pytest.mark.asyncio
    async def test_unknown_run_is_404(self, db_session):
        with pytest.raises(HTTPException) as exc:
            await get_run_trusted_cas_internal(run_id=uuid4(), db=db_session)
        assert exc.value.status_code == 404
