# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The platform's TLS clients against a server whose private CA has no key usage."""

from __future__ import annotations

import http.server
import ssl
import subprocess
import sys
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def _name(text: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])


def _certificate(
    subject: str, key: ec.EllipticCurvePrivateKey, issuer: str, issuer_key, *extensions
) -> bytes:
    now = datetime.now(UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(subject))
        .issuer_name(_name(issuer))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
    )
    for extension, critical in extensions:
        builder = builder.add_extension(extension, critical)
    return builder.sign(issuer_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)


@pytest.fixture
def private_server(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    """An HTTPS server and its CA file; the CA is what ``openssl req -x509`` makes."""
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_file = tmp_path / "ca.pem"
    ca_file.write_bytes(
        _certificate(
            "Company Root",
            ca_key,
            "Company Root",
            ca_key,
            (x509.BasicConstraints(ca=True, path_length=None), True),
            (x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False),
        )
    )
    server_file = tmp_path / "server.pem"
    server_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + _certificate(
            "localhost",
            key,
            "Company Root",
            ca_key,
            (x509.SubjectAlternativeName([x509.DNSName("localhost")]), False),
        )
    )

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(server_file)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://localhost:{server.server_address[1]}/", ca_file
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


_CLIENTS = """
import ssl, sys, urllib.request
import httpx, requests
from packages.core.tls import accept_private_cas_as_in_1_0

url, ca = sys.argv[1:]
{setup}
clients = {{
    "httpx": lambda ca: httpx.get(url, verify=ssl.create_default_context(cafile=ca), trust_env=False),
    "requests": lambda ca: requests.get(url, verify=ca, proxies={{"https": ""}}),
    "urllib": lambda ca: urllib.request.build_opener(
        urllib.request.ProxyHandler({{}}),
        urllib.request.HTTPSHandler(context=ssl._create_default_https_context(cafile=ca)),
    ).open(url),
}}
for name, get in clients.items():
    try:
        get({ca})
    except Exception as exc:
        print(name, "refused" if "CERTIFICATE_VERIFY_FAILED" in str(exc) else repr(exc))
    else:
        print(name, "accepted")
"""


def _answers(private_server: tuple[str, Path], *, setup: str, ca: str = "ca") -> set[str]:
    """What each client says, in a process of its own: the setting is process-wide."""
    url, ca_file = private_server
    done = subprocess.run(
        [sys.executable, "-c", _CLIENTS.format(setup=setup, ca=ca), url, str(ca_file)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return {line.split()[1] for line in done.stdout.splitlines()} or {done.stderr}


def test_a_company_root_without_key_usage_is_accepted(private_server) -> None:
    assert _answers(private_server, setup="accept_private_cas_as_in_1_0()") == {"accepted"}


def test_a_ca_nobody_trusts_is_still_refused(private_server) -> None:
    import certifi

    answers = _answers(
        private_server, setup="accept_private_cas_as_in_1_0()", ca=repr(certifi.where())
    )
    assert answers == {"refused"}
