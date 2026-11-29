# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""An organization's trusted CAs: checking a pasted certificate, and the bundle steps get.

An admin pastes one CA certificate per entry. It is checked with the PEM
rules of the notification webhooks' CA bundle (:mod:`apps.api.utils.pem`),
and further: certificates only (a private key is refused outright), exactly
one, and one ``cryptography`` can read. The stored PEM is the certificate
alone, re-encoded, so text around it never reaches a step.

The bundle a run's steps trust is :func:`run_org_bundle`: the run
organization's own rows, never the shared organization's and never two
organizations' combined (see :class:`apps.api.models.TrustedCa`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import TrustedCa
from ..utils.pem import MAX_CA_BUNDLE_BYTES, certificate_bundle_problem, pem_block_labels

#: One certificate is a few KiB; the webhook bundle's cap is ample for one.
MAX_TRUSTED_CA_PEM_BYTES = MAX_CA_BUNDLE_BYTES


@dataclass(frozen=True, slots=True)
class TrustedCaFacts:
    """What is stored for one pasted certificate."""

    pem: str
    subject: str
    fingerprint_sha256: str
    not_before: datetime
    not_after: datetime


def parse_trusted_ca(text: str) -> TrustedCaFacts:
    """Check one pasted CA certificate and derive what is stored for it.

    Raises ``ValueError`` with a reason that never quotes the text.
    """
    if not isinstance(text, str):
        raise ValueError("the PEM must be a non-empty PEM string")
    if len(text.encode()) > MAX_TRUSTED_CA_PEM_BYTES:
        raise ValueError(f"the PEM exceeds {MAX_TRUSTED_CA_PEM_BYTES} bytes")
    labels = pem_block_labels(text)
    if any("PRIVATE KEY" in label for label in labels):
        raise ValueError(
            "the PEM holds a private key; paste the CA certificate only, never its key"
        )
    others = sorted({label for label in labels if label != "CERTIFICATE"})
    if others:
        raise ValueError(f"the PEM holds {', '.join(others)}; paste certificates only")
    problem = certificate_bundle_problem(text, max_bytes=MAX_TRUSTED_CA_PEM_BYTES)
    if problem is not None:
        raise ValueError(f"the PEM {problem}")
    if len(labels) != 1:
        raise ValueError(
            f"the PEM holds {len(labels)} certificates; add each CA certificate as its own entry"
        )
    try:
        cert = x509.load_pem_x509_certificate(text.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise ValueError("the PEM certificate cannot be read") from exc
    return TrustedCaFacts(
        pem=cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
        subject=cert.subject.rfc4514_string(),
        fingerprint_sha256=cert.fingerprint(hashes.SHA256()).hex(),
        not_before=cert.not_valid_before_utc.astimezone(UTC),
        not_after=cert.not_valid_after_utc.astimezone(UTC),
    )


async def run_org_bundle(db: AsyncSession, org_id: UUID) -> tuple[str, int]:
    """The PEM bundle of organization ``org_id``'s trusted CAs, and how many it holds.

    Only that organization's rows, oldest first so the bundle is stable.
    """
    result = await db.execute(
        select(TrustedCa.pem)
        .where(TrustedCa.org_id == org_id)
        .order_by(TrustedCa.created_at.asc(), TrustedCa.id.asc())
    )
    pems = [pem.strip() + "\n" for pem in result.scalars().all() if pem and pem.strip()]
    return "".join(pems), len(pems)
