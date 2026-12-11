# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Exercise prep's permission handling without requiring root or a Docker daemon."""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

PREP = Path(__file__).resolve().parents[2] / "deploy/openbao/prep.sh"


@pytest.fixture
def material(tmp_path):
    seal = tmp_path / "seal"
    tls = tmp_path / "tls"
    ca = tmp_path / "ca"
    seal.mkdir()
    tls.mkdir()
    ca.mkdir()
    files = {
        "seal.key": seal / "seal.key",
        "server.key": tls / "server.key",
        "server.crt": tls / "server.crt",
        "ca.crt": tls / "ca.crt",
    }
    for name, path in files.items():
        path.write_text("test material")
        path.chmod(0o400 if name.endswith(".key") else 0o444)
    commands = tmp_path / "bin"
    commands.mkdir()
    # These tests concern metadata, not certificate validation. Existing TLS
    # material is current and verifies, so no key/certificate generation should be
    # attempted.
    openssl = commands / "openssl"
    openssl.write_text(
        '#!/bin/sh\ncase "$1 $2" in "x509 -checkend" | "verify -x509_strict") exit 0 ;; esac\nexit 1\n'
    )
    openssl.chmod(0o755)
    env = {
        **os.environ,
        "SEAL_DIR": str(seal),
        "TLS_DIR": str(tls),
        "CA_DIR": str(ca),
        "OPENBAO_UID": str(os.getuid()),
        "OPENBAO_GID": str(os.getgid()),
        "PATH": f"{commands}:{os.environ['PATH']}",
    }
    return files, commands, env


def _deny_metadata_changes(commands):
    # Simulate EROFS for either operation, including nominal no-ops.
    for name in ("chmod", "chown"):
        command = commands / name
        command.write_text('#!/bin/sh\necho "Read-only file system" >&2\nexit 1\n')
        command.chmod(0o755)


def _run(env):
    return subprocess.run(["sh", str(PREP)], env=env, capture_output=True, text=True, check=False)


def test_current_read_only_material_is_preserved(material):
    files, commands, env = material
    _deny_metadata_changes(commands)
    result = _run(env)
    assert result.returncode == 0, result.stderr
    assert "openbao-prep: ready" in result.stdout.splitlines()
    assert result.stderr == ""
    assert all(path.read_text() == "test material" for path in files.values())


@pytest.mark.parametrize("name", ["seal.key", "server.key", "server.crt", "ca.crt"])
def test_writable_material_is_still_hardened(material, name):
    files, _, env = material
    files[name].chmod(0o666)
    result = _run(env)
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(files[name].stat().st_mode) == (0o400 if name.endswith(".key") else 0o444)


@pytest.mark.parametrize("name", ["seal.key", "server.key", "server.crt", "ca.crt", "ca.key"])
def test_incorrect_read_only_mode_fails_with_remediation(material, name):
    files, commands, env = material
    path = files.get(name, Path(env["CA_DIR"]) / name)
    if name == "ca.key":
        path.write_text("offline CA test material")
    path.chmod(0o644)
    _deny_metadata_changes(commands)
    result = _run(env)
    assert result.returncode != 0
    assert f"{path} must have mode" in result.stderr
    assert "set it on the host" in result.stderr
    assert "openbao-prep: ready" not in result.stdout.splitlines()


@pytest.mark.parametrize("name", ["seal.key", "server.key"])
def test_unreadable_owner_on_read_only_key_is_rejected(material, name):
    files, commands, env = material
    # Report a wrong owner only for this key; use real metadata for every mode
    # and all other files, so each key's ownership check is exercised.
    real_stat = shutil.which("stat")
    assert real_stat is not None
    command = commands / "stat"
    command.write_text(
        "#!/bin/sh\n"
        f'if [ "$2" = "%u:%g" ] && [ "$3" = "{files[name]}" ]; then\n'
        "  echo 99999:99999\n"
        f'else exec "{real_stat}" "$@"; fi\n'
    )
    command.chmod(0o755)
    _deny_metadata_changes(commands)
    result = _run(env)
    assert result.returncode != 0
    assert f"{files[name]} must be owned by {os.getuid()}:{os.getgid()}" in result.stderr
    assert "openbao-prep: ready" not in result.stdout.splitlines()


def test_prep_reports_when_the_certificate_expires(material):
    """The expiry shows in `docker compose logs openbao-prep` long before it matters."""
    _files, commands, env = material
    openssl = commands / "openssl"
    openssl.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  "x509 -checkend "*) exit 0 ;;\n'
        '  "x509 -enddate -noout -in "*) echo "notAfter=Nov 11 23:30:23 2027 GMT" ;;\n'
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    result = _run(env)
    assert result.returncode == 0, result.stderr
    assert (
        "openbao-prep: server certificate valid until Nov 11 23:30:23 2027 GMT; "
        "prep renews it when run within 30 days of that"
    ) in result.stdout.splitlines()


def test_an_unreadable_expiry_does_not_stop_prep(material):
    """The default fake openssl fails `-enddate`, as for a certificate prep cannot parse."""
    _files, _commands, env = material
    result = _run(env)
    assert result.returncode == 0, result.stderr
    assert "valid until" not in result.stdout
    assert result.stdout.splitlines()[-1] == "openbao-prep: ready"
