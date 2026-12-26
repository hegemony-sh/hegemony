# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""prep.sh issues TLS material that strict verifiers accept, and repairs its own old CA.

Python 3.13 and later verify with X509_V_FLAG_X509_STRICT, which rejects a CA without a
key usage extension. `openssl verify -x509_strict` applies the same check.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

PREP = Path(__file__).resolve().parents[2] / "deploy/openbao/prep.sh"
CA_SUBJECT = "/CN=Hegemony Internal OpenBao CA"

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")


def _openssl(*args, cwd):
    return subprocess.run(["openssl", *args], cwd=cwd, capture_output=True, text=True, check=False)


def _strict_verify(tls):
    return _openssl("verify", "-x509_strict", "-CAfile", "ca.crt", "server.crt", cwd=tls)


def _run_prep(tmp_path):
    commands = tmp_path / "bin"
    commands.mkdir(exist_ok=True)
    # Ownership is not under test and needs root; every other command is real.
    chown = commands / "chown"
    chown.write_text("#!/bin/sh\nexit 0\n")
    chown.chmod(0o755)
    env = {
        **os.environ,
        "SEAL_DIR": str(tmp_path / "seal"),
        "TLS_DIR": str(tmp_path / "tls"),
        "CA_DIR": str(tmp_path / "ca"),
        "OPENBAO_UID": str(os.getuid()),
        "OPENBAO_GID": str(os.getgid()),
        "PATH": f"{commands}:{os.environ['PATH']}",
    }
    result = subprocess.run(["sh", str(PREP)], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    return result


def _legacy_material(tls, subject=CA_SUBJECT):
    """The CA and server certificate prep.sh issued before it set a key usage."""
    tls.mkdir(parents=True)
    # A config of its own, so the host's openssl.cnf cannot add a key usage.
    config = tls / "legacy.cnf"
    config.write_text(
        "[req]\ndistinguished_name = dn\n[dn]\n[v3_ca]\nbasicConstraints = critical,CA:TRUE\n"
    )
    steps = [
        (
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "30",
            "-keyout",
            "ca.key",
            "-out",
            "ca.crt",
            "-subj",
            subject,
            "-config",
            str(config),
            "-extensions",
            "v3_ca",
        ),
        (
            "req",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            "server.key",
            "-out",
            "server.csr",
            "-subj",
            "/CN=openbao",
            "-config",
            str(config),
        ),
    ]
    for step in steps:
        result = _openssl(*step, cwd=tls)
        assert result.returncode == 0, result.stderr
    (tls / "server.ext").write_text("subjectAltName=DNS:openbao\nbasicConstraints=CA:FALSE\n")
    result = _openssl(
        "x509",
        "-req",
        "-in",
        "server.csr",
        "-CA",
        "ca.crt",
        "-CAkey",
        "ca.key",
        "-CAcreateserial",
        "-days",
        "300",
        "-extfile",
        "server.ext",
        "-out",
        "server.crt",
        cwd=tls,
    )
    assert result.returncode == 0, result.stderr
    for name in ("legacy.cnf", "server.csr", "server.ext"):
        (tls / name).unlink()


def _public_key(tls):
    return _openssl("x509", "-in", "ca.crt", "-noout", "-pubkey", cwd=tls).stdout


def test_fresh_material_passes_strict_verification(tmp_path):
    _run_prep(tmp_path)
    result = _strict_verify(tmp_path / "tls")
    assert result.returncode == 0, result.stdout + result.stderr


def test_legacy_ca_is_re_signed_with_its_own_key(tmp_path):
    tls = tmp_path / "tls"
    _legacy_material(tls)
    assert _strict_verify(tls).returncode != 0
    key_before = _public_key(tls)

    result = _run_prep(tmp_path)

    assert "CA re-signed with its existing key" in result.stdout
    assert _public_key(tls) == key_before
    verified = _strict_verify(tls)
    assert verified.returncode == 0, verified.stdout + verified.stderr
    # Once repaired, a second run leaves the CA alone.
    assert "re-sign" not in _run_prep(tmp_path).stdout


def test_operator_ca_is_left_alone(tmp_path):
    tls = tmp_path / "tls"
    _legacy_material(tls, subject="/CN=Example Corp CA")
    before = (tls / "ca.crt").read_bytes()

    result = _run_prep(tmp_path)

    assert "re-sign" not in result.stdout
    assert (tls / "ca.crt").read_bytes() == before


def _matches_key(tls):
    cert = _openssl("x509", "-in", "server.crt", "-noout", "-pubkey", cwd=tls).stdout
    key = _openssl("pkey", "-in", "server.key", "-pubout", cwd=tls).stdout
    return cert == key


def test_issuance_that_fails_part_way_is_finished_by_the_next_run(tmp_path):
    tls = tmp_path / "tls"
    _legacy_material(tls)
    old_cert = (tls / "server.crt").read_bytes()
    old_key = (tls / "server.key").read_bytes()
    # An openssl that repairs the CA and writes the new key, then fails to sign the
    # server certificate: prep stops after the CA is fixed, before the pair is.
    commands = tmp_path / "bin"
    commands.mkdir()
    real = shutil.which("openssl")
    failing = commands / "openssl"
    failing.write_text(
        f'#!/bin/sh\nif [ "$1" = x509 ] && [ "$2" = -req ]; then exit 1; fi\nexec {real} "$@"\n'
    )
    failing.chmod(0o755)
    env = {
        **os.environ,
        "SEAL_DIR": str(tmp_path / "seal"),
        "TLS_DIR": str(tls),
        "CA_DIR": str(tmp_path / "ca"),
        "OPENBAO_UID": str(os.getuid()),
        "OPENBAO_GID": str(os.getgid()),
        "PATH": f"{commands}:{os.environ['PATH']}",
    }
    stopped = subprocess.run(["sh", str(PREP)], env=env, capture_output=True, text=True)
    assert stopped.returncode != 0
    # The live pair is still the old one, whole.
    assert (tls / "server.crt").read_bytes() == old_cert
    assert (tls / "server.key").read_bytes() == old_key
    failing.unlink()

    _run_prep(tmp_path)

    # Whether the next run keeps the old pair or issues a new one, it leaves a key and
    # certificate that belong together and chain to the repaired CA.
    assert _matches_key(tls)
    verified = _strict_verify(tls)
    assert verified.returncode == 0, verified.stdout + verified.stderr


def test_a_key_left_without_its_certificate_is_reissued(tmp_path):
    _run_prep(tmp_path)
    tls = tmp_path / "tls"
    # A run stopped between moving the new key into place and moving its certificate.
    # prep leaves the key read-only; replace the file, as the move would.
    (tls / "server.key").unlink()
    result = _openssl("genpkey", "-algorithm", "RSA", "-out", "server.key", cwd=tls)
    assert result.returncode == 0, result.stderr
    assert not _matches_key(tls)

    result = _run_prep(tmp_path)

    assert "reissuing" in result.stdout
    assert _matches_key(tls)
    assert _strict_verify(tls).returncode == 0
    # A sound pair is kept on the next run.
    assert "certificate is current" in _run_prep(tmp_path).stdout


def test_a_failed_re_sign_keeps_the_ca_and_carries_on(tmp_path):
    tls = tmp_path / "tls"
    _legacy_material(tls)
    ca_before = (tls / "ca.crt").read_bytes()
    # An openssl whose CA re-sign writes part of its output and then fails.
    commands = tmp_path / "bin"
    commands.mkdir()
    real = shutil.which("openssl")
    failing = commands / "openssl"
    failing.write_text(
        "#!/bin/sh\n"
        'case " $* " in *" -x509 -new "*)\n'
        '  while [ $# -gt 0 ]; do [ "$1" = -out ] && echo partial > "$2"; shift; done\n'
        "  exit 1 ;;\n"
        "esac\n"
        f'exec {real} "$@"\n'
    )
    failing.chmod(0o755)

    result = _run_prep(tmp_path)

    assert "could not re-sign" in result.stderr
    assert (tls / "ca.crt").read_bytes() == ca_before
    assert not (tls / "ca.crt.new").exists()
    assert "ready" in result.stdout
