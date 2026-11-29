# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Emit the cryptography inventory from :mod:`scripts.sbom.cryptography`.

The same module writes ``sbom/hegemony-cryptography.cbom.json``, so this page
and the machine-readable bill cannot disagree.
"""

from __future__ import annotations

from scripts.docs_gen.common import code_span, escape_markup, finalize, page_header, table

OUTPUT = "docs/reference/cryptography.md"
SOURCES = ["scripts/sbom/cryptography.py"]

_KINDS = {
    "kem": "Key encapsulation",
    "key-agree": "Key agreement",
    "signature": "Signature",
    "ae": "Authenticated encryption",
    "block-cipher": "Block cipher",
    "mac": "Message authentication",
    "kdf": "Key derivation",
    "hash": "Hash",
}

_INTRO = """\
# Cryptography

Every algorithm, key and protocol Hegemony uses, and how each stands against a
quantum computer. The same list is attached to each release, beside the bills
of materials, as {cbom}, a CycloneDX cryptography bill of materials (CBOM). Both come from
{source}.

Defaults of other products and libraries (Keycloak's signing key, Caddy's
certificate, a library's TLS groups) were checked against the versions named
here.

## Quantum safety

- **{hybrid}.** Two key exchanges at once: X25519 and ML-KEM-768 (FIPS 203).
  Reading the traffic needs both broken, so a quantum computer alone does not
  reveal it.
- **{vulnerable}.** A public-key algorithm that a large enough quantum computer
  breaks (Shor's algorithm). For a key exchange, traffic recorded today could
  be read then. For a signature, forging needs that computer at the time.
- **{resistant}.** A symmetric cipher, message authentication code or hash. A
  quantum computer weakens these only modestly; at these sizes they need no
  change.
- **{not_security}.** A checksum or an identifier that protects nothing.

## What changes first

1. **Key exchange.** Traffic recorded today could be read later, so this
   matters now. TLS from the HTTPS overlay, the bundled OpenBao and the Python
   services offers X25519MLKEM768, and CI checks it. Device SSH offers
   mlkem768x25519-sha256 on every transport; most network devices do not
   support it yet.
2. **Signatures.** These follow once ML-DSA (FIPS 204) reaches Keycloak, the
   JOSE standards and the bundled registry.
3. **Symmetric ciphers, message authentication codes and hashes** need no
   change.

Not encrypted by Hegemony itself: traffic between the services on their
internal Docker network, other than to OpenBao, and data the database
and the bundled object store keep on disk.
"""


def _location(location: str, repository_urls: dict[str, str]) -> str:
    repository, _, path = location.rpartition(":")
    if not repository:
        return code_span(location)
    return f"{code_span(path)} in [{repository}]({repository_urls[repository]})"


def render() -> str:
    """Render the legend, the algorithm table and one section per area."""
    from scripts.sbom import cryptography as inventory

    intro = _INTRO.format(
        cbom=code_span(inventory.OUTPUT_NAME),
        source=code_span(SOURCES[0]),
        hybrid=inventory.QUANTUM_LABELS[inventory.HYBRID],
        vulnerable=inventory.QUANTUM_LABELS[inventory.VULNERABLE],
        resistant=inventory.QUANTUM_LABELS[inventory.RESISTANT],
        not_security=inventory.QUANTUM_LABELS[inventory.NOT_SECURITY],
    )

    rows = []
    for algorithm in inventory.ALGORITHMS:
        users = [use.name for use in inventory.USES if algorithm.ref in use.algorithms]
        rows.append(
            (
                algorithm.name,
                _KINDS[algorithm.primitive],
                inventory.QUANTUM_LABELS[algorithm.quantum],
                ", ".join(users),
            )
        )
    algorithms = "## Algorithms\n\n" + table(
        ("Algorithm", "Kind", "Quantum safety", "Used by"), rows
    )

    sections = []
    for area in inventory.AREAS:
        section = f"## {area}\n"
        for use in (use for use in inventory.USES if use.area == area):
            lines = [f"### {escape_markup(use.name)}", "", escape_markup(use.purpose), ""]
            if use.protocol:
                versions = f" {use.version}" if use.version else ""
                protocol = use.protocol.upper() if use.protocol != "other" else "OpenID Connect"
                lines.append(f"- **Protocol:** {protocol}{versions}")
            if use.algorithms:
                names = [
                    f"{escape_markup(inventory.algorithm(ref).name)} "
                    f"({inventory.QUANTUM_LABELS[inventory.algorithm(ref).quantum].lower()})"
                    for ref in use.algorithms
                ]
                lines.append(f"- **Algorithms:** {', '.join(names)}")
            lines.append(f"- **Implemented by:** {escape_markup(use.implementation)}")
            if use.key:
                lines.append(f"- **Key:** {escape_markup(use.key)}")
            for note in use.notes:
                lines.append(f"- **Note:** {escape_markup(note)}")
            where = ", ".join(
                _location(location, inventory.REPOSITORY_URLS) for location in use.locations
            )
            lines.append(f"- **Where:** {where}")
            section += "\n" + "\n".join(lines) + "\n"
        sections.append(section)

    body = intro + "\n" + algorithms + "\n" + "\n".join(sections)
    return finalize(page_header(SOURCES) + "\n" + body)
