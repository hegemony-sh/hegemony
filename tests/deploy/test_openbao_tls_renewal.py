# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Run prep.sh's certificate renewal for real, with the host's openssl.

openbao-certs re-runs the TLS half of prep.sh every day. These tests pin what a
renewal may and may not do: keep the CA, swap the server pair in whole, leave
the seal key alone, never touch a certificate it has no CA key for, and warn
before anything expires. No root and no Docker daemon needed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

PREP = Path(__file__).resolve().parents[2] / "deploy/openbao/prep.sh"

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")

# Far beyond any certificate's lifetime, so prep treats the certificate as due.
ALWAYS_DUE = str(100 * 365 * 86400)


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    commands = tmp_path / "bin"
    commands.mkdir()
    # prep hands ca.key to root. Unprivileged, that chown would fail, and the owner
    # is not what these tests are about; the server key is chowned to our own uid,
    # which needs no call at all.
    chown = commands / "chown"
    chown.write_text("#!/bin/sh\nexit 0\n")
    chown.chmod(0o755)
    return {
        **os.environ,
        "SEAL_DIR": str(tmp_path / "seal"),
        "TLS_DIR": str(tmp_path / "tls"),
        "OPENBAO_UID": str(os.getuid()),
        "OPENBAO_GID": str(os.getgid()),
        "PATH": f"{commands}:{os.environ['PATH']}",
    }


def _run(env: dict[str, str], **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(PREP)], env={**env, **extra}, capture_output=True, text=True, check=False
    )


def _tls(env: dict[str, str], name: str) -> Path:
    return Path(env["TLS_DIR"]) / name


def _openssl(*args: str) -> str:
    return subprocess.run(
        ["openssl", *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def test_a_renewal_keeps_the_ca_and_issues_a_matching_pair(env: dict[str, str]) -> None:
    first = _run(env)
    assert first.returncode == 0, first.stderr
    ca_key, ca_crt = _tls(env, "ca.key").read_bytes(), _tls(env, "ca.crt").read_bytes()
    old_cert = _tls(env, "server.crt").read_bytes()

    renewal = _run(env, OPENBAO_PREP_SCOPE="tls", OPENBAO_TLS_RENEW_WITHIN_SECONDS=ALWAYS_DUE)

    assert renewal.returncode == 0, renewal.stderr
    assert "renewing" in renewal.stdout
    # The CA the API and worker verify against must not change.
    assert _tls(env, "ca.key").read_bytes() == ca_key
    assert _tls(env, "ca.crt").read_bytes() == ca_crt
    assert _tls(env, "server.crt").read_bytes() != old_cert
    # Signed by that CA, and the key and certificate belong together.
    _openssl("verify", "-CAfile", str(_tls(env, "ca.crt")), str(_tls(env, "server.crt")))
    cert_pub = _openssl("x509", "-noout", "-pubkey", "-in", str(_tls(env, "server.crt")))
    key_pub = _openssl("pkey", "-pubout", "-in", str(_tls(env, "server.key")))
    assert cert_pub == key_pub
    # Renamed into place: no half-written leftovers for OpenBao to trip over.
    assert not [p.name for p in Path(env["TLS_DIR"]).iterdir() if p.name.startswith(".")]
    assert oct(_tls(env, "server.key").stat().st_mode & 0o777) == "0o400"
    assert oct(_tls(env, "server.crt").stat().st_mode & 0o777) == "0o444"


def test_the_tls_scope_never_touches_the_seal_key(env: dict[str, str]) -> None:
    """openbao-certs does not mount the seal volume, and must not need it."""
    result = _run(env, OPENBAO_PREP_SCOPE="tls")
    assert result.returncode == 0, result.stderr
    assert not Path(env["SEAL_DIR"]).exists()
    assert _tls(env, "server.crt").exists()


def test_a_certificate_without_its_ca_key_is_never_renewed(env: dict[str, str]) -> None:
    """An operator-supplied certificate with an offline CA has its own renewal.

    Before this guard, a due renewal with no ca.key generated a brand-new CA over
    the operator's ca.crt, which breaks every client that pinned the real one.
    """
    assert _run(env).returncode == 0
    _tls(env, "ca.key").unlink()
    before = {n: _tls(env, n).read_bytes() for n in ("ca.crt", "server.crt", "server.key")}

    result = _run(env, OPENBAO_PREP_SCOPE="tls", OPENBAO_TLS_RENEW_WITHIN_SECONDS=ALWAYS_DUE)

    assert result.returncode == 0, result.stderr
    assert "managed outside Hegemony" in result.stdout
    assert not _tls(env, "ca.key").exists()
    assert {n: _tls(env, n).read_bytes() for n in before} == before


def test_a_certificate_close_to_expiry_is_warned_about(env: dict[str, str]) -> None:
    """The warning window sits inside the renewal window, so a warning means a failure."""
    result = _run(env, OPENBAO_TLS_CERT_DAYS="1")
    assert result.returncode == 0, result.stderr
    assert "WARNING" in result.stderr
    assert str(_tls(env, "server.crt")) in result.stderr


def test_a_current_certificate_raises_no_warning(env: dict[str, str]) -> None:
    result = _run(env)
    assert result.returncode == 0, result.stderr
    assert "WARNING" not in result.stderr


def test_an_unknown_scope_is_refused(env: dict[str, str]) -> None:
    result = _run(env, OPENBAO_PREP_SCOPE="seal")
    assert result.returncode == 1
    assert "OPENBAO_PREP_SCOPE must be all or tls" in result.stderr
    assert not Path(env["TLS_DIR"]).exists()
