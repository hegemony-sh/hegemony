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
        "CA_DIR": str(tmp_path / "ca"),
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


def _ca_key(env: dict[str, str]) -> Path:
    return Path(env["CA_DIR"]) / "ca.key"


def _openssl(*args: str) -> str:
    return subprocess.run(
        ["openssl", *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _assert_matching_pair_signed_by_the_ca(env: dict[str, str]) -> None:
    _openssl("verify", "-CAfile", str(_tls(env, "ca.crt")), str(_tls(env, "server.crt")))
    cert_pub = _openssl("x509", "-noout", "-pubkey", "-in", str(_tls(env, "server.crt")))
    key_pub = _openssl("pkey", "-pubout", "-in", str(_tls(env, "server.key")))
    assert cert_pub == key_pub


def test_a_renewal_keeps_the_ca_and_issues_a_matching_pair(env: dict[str, str]) -> None:
    first = _run(env)
    assert first.returncode == 0, first.stderr
    ca_key, ca_crt = _ca_key(env).read_bytes(), _tls(env, "ca.crt").read_bytes()
    old_cert = _tls(env, "server.crt").read_bytes()

    renewal = _run(env, OPENBAO_PREP_SCOPE="tls", OPENBAO_TLS_RENEW_WITHIN_SECONDS=ALWAYS_DUE)

    assert renewal.returncode == 0, renewal.stderr
    assert "renewing" in renewal.stdout
    # The CA the API and worker verify against must not change.
    assert _ca_key(env).read_bytes() == ca_key
    assert _tls(env, "ca.crt").read_bytes() == ca_crt
    assert _tls(env, "server.crt").read_bytes() != old_cert
    # Signed by that CA, and the key and certificate belong together.
    _assert_matching_pair_signed_by_the_ca(env)
    # Renamed into place: no half-written leftovers for OpenBao to trip over.
    leftovers = [p.name for p in Path(env["TLS_DIR"]).iterdir() if p.name.startswith(".")]
    assert leftovers == [".prep.lock"]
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
    _ca_key(env).unlink()
    before = {n: _tls(env, n).read_bytes() for n in ("ca.crt", "server.crt", "server.key")}

    result = _run(env, OPENBAO_PREP_SCOPE="tls", OPENBAO_TLS_RENEW_WITHIN_SECONDS=ALWAYS_DUE)

    assert result.returncode == 0, result.stderr
    assert "managed outside Hegemony" in result.stdout
    assert not _ca_key(env).exists()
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


@pytest.mark.parametrize("missing", ["server.key", "server.crt"])
def test_half_a_ca_is_never_overwritten(env: dict[str, str], missing: str) -> None:
    """A leaf to issue and only ca.crt to sign it with: stop, and change nothing.

    Generating a CA there would overwrite a ca.crt the operator supplied and every
    client pinned. Not a renewal, so the renewal guard alone did not cover it.
    """
    assert _run(env).returncode == 0
    _ca_key(env).unlink()
    _tls(env, missing).unlink()
    ca_crt = _tls(env, "ca.crt").read_bytes()

    result = _run(env, OPENBAO_PREP_SCOPE="tls")

    assert result.returncode == 1
    assert "only one of ca.key and ca.crt" in result.stderr
    assert _tls(env, "ca.crt").read_bytes() == ca_crt
    assert not _ca_key(env).exists()
    assert not _tls(env, missing).exists()


def test_a_mismatched_pair_is_reissued(env: dict[str, str]) -> None:
    """OpenBao refuses a pair that does not match and keeps the old certificate.

    So a current but mismatched pair (an interrupted or interleaved renewal) must
    not count as current, or the old certificate would run into its expiry.
    """
    assert _run(env).returncode == 0
    stray = _tls(env, "stray.key")
    _openssl("genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(stray))
    key = _tls(env, "server.key")
    key.chmod(0o600)
    key.write_bytes(stray.read_bytes())
    stray.unlink()

    result = _run(env, OPENBAO_PREP_SCOPE="tls")

    assert result.returncode == 0, result.stderr
    assert "do not match - reissuing" in result.stdout
    _assert_matching_pair_signed_by_the_ca(env)


def test_a_file_that_cannot_be_renamed_over_is_rewritten(
    env: dict[str, str], tmp_path: Path
) -> None:
    """A single-file bind mount answers a rename with EBUSY; renewal must still work."""
    assert _run(env).returncode == 0
    old_cert = _tls(env, "server.crt").read_bytes()
    mv = tmp_path / "bin" / "mv"
    mv.write_text('#!/bin/sh\necho "mv: Device or resource busy" >&2\nexit 1\n')
    mv.chmod(0o755)
    # Rewriting in place needs write access to the files, as root has in the container.
    for name in ("server.key", "server.crt"):
        _tls(env, name).chmod(0o600)

    result = _run(env, OPENBAO_PREP_SCOPE="tls", OPENBAO_TLS_RENEW_WITHIN_SECONDS=ALWAYS_DUE)

    assert result.returncode == 0, result.stderr
    assert _tls(env, "server.crt").read_bytes() != old_cert
    _assert_matching_pair_signed_by_the_ca(env)
    assert not [p for p in Path(env["TLS_DIR"]).iterdir() if p.name.startswith(".server.")]


@pytest.mark.skipif(shutil.which("flock") is None, reason="needs flock")
def test_overlapping_renewals_publish_one_matching_pair(env: dict[str, str]) -> None:
    """The timer and an operator's run can overlap; they must not mix their output."""
    assert _run(env).returncode == 0
    runs = [
        subprocess.Popen(
            ["sh", str(PREP)],
            env={
                **env,
                "OPENBAO_PREP_SCOPE": "tls",
                "OPENBAO_TLS_RENEW_WITHIN_SECONDS": ALWAYS_DUE,
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(4)
    ]
    for run in runs:
        _out, err = run.communicate(timeout=120)
        assert run.returncode == 0, err
    _assert_matching_pair_signed_by_the_ca(env)


def test_the_ca_key_never_lands_in_the_tls_volume(env: dict[str, str]) -> None:
    """openbao-init and openbao-token mount the TLS volume as root; the key stays out."""
    assert _run(env).returncode == 0
    assert _ca_key(env).exists()
    assert not _tls(env, "ca.key").exists()
    assert not _tls(env, "ca.srl").exists()


def test_a_ca_key_in_the_tls_volume_is_moved_out_and_still_used(env: dict[str, str]) -> None:
    """A stack set up before the CA volume existed keeps its CA, now out of reach."""
    assert _run(env).returncode == 0
    legacy = _tls(env, "ca.key")
    legacy.write_bytes(_ca_key(env).read_bytes())
    key_bytes = legacy.read_bytes()
    _ca_key(env).unlink()
    ca_crt = _tls(env, "ca.crt").read_bytes()

    result = _run(env, OPENBAO_PREP_SCOPE="tls", OPENBAO_TLS_RENEW_WITHIN_SECONDS=ALWAYS_DUE)

    assert result.returncode == 0, result.stderr
    assert "moving the CA key out of the TLS volume" in result.stdout
    assert not legacy.exists()
    assert _ca_key(env).read_bytes() == key_bytes
    assert oct(_ca_key(env).stat().st_mode & 0o777) == "0o400"
    # The same CA signed the renewal, so pinned clients keep working.
    assert _tls(env, "ca.crt").read_bytes() == ca_crt
    _assert_matching_pair_signed_by_the_ca(env)


def test_a_second_ca_key_left_in_the_tls_volume_is_reported_not_used(
    env: dict[str, str],
) -> None:
    assert _run(env).returncode == 0
    legacy = _tls(env, "ca.key")
    legacy.write_text("some other key")
    in_use = _ca_key(env).read_bytes()

    result = _run(env, OPENBAO_PREP_SCOPE="tls")

    assert result.returncode == 0, result.stderr
    assert "is still in the TLS volume" in result.stderr
    assert legacy.read_text() == "some other key"
    assert _ca_key(env).read_bytes() == in_use


def test_a_certificate_that_cannot_be_written_leaves_the_old_pair(
    env: dict[str, str], tmp_path: Path
) -> None:
    """Key and certificate go in together or not at all.

    Publishing the key and then failing on the certificate (a read-only mount)
    used to leave a new key beside the old certificate: a pair OpenBao cannot
    load at its next start.
    """
    assert _run(env).returncode == 0
    before = {n: _tls(env, n).read_bytes() for n in ("server.key", "server.crt")}
    commands = tmp_path / "bin"
    mv = commands / "mv"
    mv.write_text('#!/bin/sh\necho "mv: Device or resource busy" >&2\nexit 1\n')
    mv.chmod(0o755)
    real_cp = shutil.which("cp")
    assert real_cp is not None
    cp = commands / "cp"
    cp.write_text(
        "#!/bin/sh\n"
        "for last; do :; done\n"
        'case "$last" in */server.crt) echo "cp: Read-only file system" >&2; exit 1 ;; esac\n'
        f'exec "{real_cp}" "$@"\n'
    )
    cp.chmod(0o755)
    for name in ("server.key", "server.crt"):
        _tls(env, name).chmod(0o600)

    result = _run(env, OPENBAO_PREP_SCOPE="tls", OPENBAO_TLS_RENEW_WITHIN_SECONDS=ALWAYS_DUE)

    assert result.returncode == 1
    assert "put the previous pair back" in result.stderr
    assert "Copies are kept" not in result.stderr
    assert {n: _tls(env, n).read_bytes() for n in before} == before
    assert not [p for p in Path(env["TLS_DIR"]).iterdir() if p.name.startswith(".server.")]


@pytest.mark.parametrize("target", ["server.key", "server.crt"])
def test_a_write_that_fails_halfway_leaves_the_old_pair(
    env: dict[str, str], tmp_path: Path, target: str
) -> None:
    """The in-place copy can empty a file and then fail (a full disk).

    Whichever of the two it happens to, both must end up as they were.
    """
    assert _run(env).returncode == 0
    before = {n: _tls(env, n).read_bytes() for n in ("server.key", "server.crt")}
    commands = tmp_path / "bin"
    mv = commands / "mv"
    mv.write_text('#!/bin/sh\necho "mv: Device or resource busy" >&2\nexit 1\n')
    mv.chmod(0o755)
    real_cp = shutil.which("cp")
    assert real_cp is not None
    cp = commands / "cp"
    # Publishing a staged file (not a backup) onto the target truncates it, then fails.
    cp.write_text(
        "#!/bin/sh\n"
        "for last; do :; done\n"
        f'case "$1:$last" in *.old.*) ;; */.server.*:*/{target}) '
        ': > "$last"; echo "cp: No space left on device" >&2; exit 1 ;; esac\n'
        f'exec "{real_cp}" "$@"\n'
    )
    cp.chmod(0o755)
    for name in ("server.key", "server.crt"):
        _tls(env, name).chmod(0o600)

    result = _run(env, OPENBAO_PREP_SCOPE="tls", OPENBAO_TLS_RENEW_WITHIN_SECONDS=ALWAYS_DUE)

    assert result.returncode == 1
    assert "put the previous pair back" in result.stderr
    assert "Copies are kept" not in result.stderr
    assert {n: _tls(env, n).read_bytes() for n in before} == before
    assert not [p for p in Path(env["TLS_DIR"]).iterdir() if p.name.startswith(".server.")]


def test_a_failed_rollback_keeps_the_copies(env: dict[str, str], tmp_path: Path) -> None:
    """If even putting the old pair back fails, its copies stay on disk and are named."""
    assert _run(env).returncode == 0
    before = {n: _tls(env, n).read_bytes() for n in ("server.key", "server.crt")}
    commands = tmp_path / "bin"
    (commands / "mv").write_text("#!/bin/sh\nexit 1\n")
    (commands / "mv").chmod(0o755)
    real_cp = shutil.which("cp")
    assert real_cp is not None
    cp = commands / "cp"
    # Making the backups works; every write onto the real paths empties it, then fails.
    cp.write_text(
        "#!/bin/sh\n"
        "for last; do :; done\n"
        'case "$last" in */server.key|*/server.crt) : > "$last"; exit 1 ;; esac\n'
        f'exec "{real_cp}" "$@"\n'
    )
    cp.chmod(0o755)
    # Writable, so the failing copy can empty them even when the test does not run as root.
    for name in ("server.key", "server.crt"):
        _tls(env, name).chmod(0o600)

    result = _run(env, OPENBAO_PREP_SCOPE="tls", OPENBAO_TLS_RENEW_WITHIN_SECONDS=ALWAYS_DUE)

    assert result.returncode == 1
    assert "Copies are kept" in result.stderr
    kept = {
        p.name.split(".old.")[0].lstrip("."): p.read_bytes()
        for p in Path(env["TLS_DIR"]).iterdir()
        if ".old." in p.name
    }
    assert kept == before
