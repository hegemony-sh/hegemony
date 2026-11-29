# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""PEM certificate bundles that admins paste: bounded, linear-time parsing.

Used by the notification webhooks' ``custom_ca_bundle`` and by the
organization's trusted CAs. Bundles are admin-supplied but unbounded, and
they are parsed synchronously from ``async def`` routes, so a slow parse
stalls the whole event loop. The obvious lazy regex
``-----BEGIN CERTIFICATE-----(.+?)-----END CERTIFICATE-----`` re-scans to end
of string at every BEGIN marker that has no END after it, which is quadratic:
a 112 KB bundle of bare BEGIN markers costs ~6 s of CPU. The delimiters are
fixed literals, so ``str.find`` locates the same blocks in linear time.
"""

from __future__ import annotations

import ssl

PEM_CERT_BEGIN = "-----BEGIN CERTIFICATE-----"
PEM_CERT_END = "-----END CERTIFICATE-----"
MAX_CA_BUNDLE_BYTES = 64_000  # ~30 certificates

#: Every PEM block starts with this; a certificate's label is ``CERTIFICATE``.
_PEM_BLOCK_BEGIN = "-----BEGIN "


def find_pem_certificate_bodies(bundle: str) -> list[str]:
    """Return the body of every BEGIN/END certificate block in ``bundle``."""
    bodies: list[str] = []
    pos = 0
    while (start := bundle.find(PEM_CERT_BEGIN, pos)) != -1:
        body_start = start + len(PEM_CERT_BEGIN)
        # +1 because the regex this replaces required at least one body char.
        end = bundle.find(PEM_CERT_END, body_start + 1)
        if end == -1:
            break
        bodies.append(bundle[body_start:end])
        pos = end + len(PEM_CERT_END)
    return bodies


def pem_block_labels(bundle: str) -> list[str]:
    """The label of every ``-----BEGIN <label>-----`` line in ``bundle``, in order."""
    labels: list[str] = []
    pos = 0
    while (start := bundle.find(_PEM_BLOCK_BEGIN, pos)) != -1:
        label_start = start + len(_PEM_BLOCK_BEGIN)
        end = bundle.find("-----", label_start)
        if end == -1:
            break
        labels.append(bundle[label_start:end].strip())
        pos = end + len("-----")
    return labels


def certificate_bundle_problem(
    bundle: object, *, max_bytes: int = MAX_CA_BUNDLE_BYTES
) -> str | None:
    """Why ``bundle`` is not a PEM bundle of certificates, or None when it is one.

    The bundle must be a non-empty string of at most ``max_bytes`` bytes
    holding at least one PEM certificate, every block in it a certificate
    ``ssl`` can decode. The reason never quotes the bundle.
    """
    if not isinstance(bundle, str) or not bundle.strip():
        return "must be a non-empty PEM string"
    if len(bundle.encode()) > max_bytes:
        return f"exceeds {max_bytes} bytes"
    if PEM_CERT_BEGIN not in bundle:
        return "must contain valid PEM-encoded certificate(s)"
    bodies = find_pem_certificate_bodies(bundle)
    if not bodies:
        return "contains invalid PEM certificate(s)"
    for body in bodies:
        try:
            ssl.PEM_cert_to_DER_cert(PEM_CERT_BEGIN + body + PEM_CERT_END)
        except Exception:
            return "contains invalid PEM certificate(s)"
    return None
