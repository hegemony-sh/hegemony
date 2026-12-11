# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Static assertions on the bundled OpenBao's security posture.

The Vault deployment this replaced was dev-shaped: no TLS, an unseal key and a
permanent root token sitting in plaintext on a shared volume, AppRole secret IDs
that never expired and were never revoked, no audit device, and memory that could
be swapped to disk. Fixing all of that is most of the value of the change, and
none of it is exercised by a unit test — it lives in a compose file, an HCL config
and a shell script, where a later edit can quietly undo it.

So these tests read those files and assert the posture directly. They are cheap
and they are the reason a reviewer can trust the hardening is still there.

They cannot check that OpenBao *accepts* the configuration; that needs a running
container. See docs/features/openbao-internal.md for the pre-flight.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path

import pytest
import yaml

KV_MOUNT_PLACEHOLDER = "${KV_MOUNT}"
REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
OPENBAO_DIR = REPO_ROOT / "deploy" / "openbao"

OVERLAY = "docker-compose.openbao-internal.yml"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _services(name: str) -> dict:
    return yaml.safe_load(_read(COMPOSE_DIR / name)).get("services", {})


def _compose_default(value: str) -> str:
    """Pull X out of a ``${VAR:-X}`` compose interpolation, or return it unchanged."""
    match = re.fullmatch(r"\$\{[A-Z_][A-Z0-9_]*:-([^}]*)\}", str(value).strip())
    return match.group(1) if match else str(value).strip()


def _duration_seconds(value: str) -> int:
    """Parse an OpenBao duration ("24h", "90m", "1h30m", or bare seconds)."""
    if re.fullmatch(r"\d+", value):
        return int(value)
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    parts = re.findall(r"(\d+)([smhd])", value)
    assert parts and "".join(n + u for n, u in parts) == value, f"unparsable duration {value!r}"
    return sum(int(n) * units[u] for n, u in parts)


# --- server configuration ----------------------------------------------------------


def test_listener_serves_tls() -> None:
    config = _read(OPENBAO_DIR / "config.hcl")
    assert "tls_cert_file" in config
    assert "tls_key_file" in config
    assert "tls_min_version" in config
    # The setting that made the Vault listener plaintext. Its absence is the point.
    assert "tls_disable" not in config


def test_auto_unseal_is_configured() -> None:
    """A seal stanza is what removes the stored-unseal-key design entirely.

    Without it OpenBao comes back sealed from every restart and something has to
    hold the unseal key to let it back in — which is exactly the weakness the
    bundled Vault had.
    """
    config = _read(OPENBAO_DIR / "config.hcl")
    assert 'seal "static"' in config
    assert "current_key" in config


def test_audit_device_is_declared() -> None:
    config = _read(OPENBAO_DIR / "config.hcl")
    assert 'audit "file"' in config
    # `stdout` is the special value; /dev/stdout hits an Alpine image bug, and a
    # network sink can block OpenBao from serving requests altogether.
    assert 'file_path = "stdout"' in config
    assert "/dev/stdout" not in config


def test_storage_is_raft_and_its_path_is_the_image_owned_directory() -> None:
    """Two things a later edit could plausibly get wrong, both fatal.

    The `file` backend is deprecated and removed in OpenBao 2.7.0, so starting on it
    would buy a `bao operator migrate` before that release. Raft is also what makes
    `bao operator raft snapshot save` available at all.

    The path is /openbao/file despite not being the file backend, and must stay
    there: that directory exists in the image owned by the uid the server runs as, so
    Docker initialises the named volume with that ownership. A fresh path would come
    out root-owned and the non-root server could not write to it.
    """
    config = _read(OPENBAO_DIR / "config.hcl")
    assert re.search(r'^\s*storage\s+"raft"', config, re.MULTILINE), (
        "the file backend is removed in OpenBao 2.7.0; stay on raft"
    )
    assert not re.search(r'^\s*storage\s+"file"', config, re.MULTILINE)
    assert 'path    = "/openbao/file"' in config, (
        "the raft path must stay on the image-owned directory, or the volume is "
        "created root-owned and the server cannot write to it"
    )
    # Raft refuses to start without it, single node or not.
    assert re.search(r"^cluster_addr\s*=", config, re.MULTILINE)

    compose = _services(OVERLAY)["openbao"]
    mounts = [v for v in compose["volumes"] if v.startswith("openbao-data:")]
    assert mounts == ["openbao-data:/openbao/file"], (
        "the storage volume must land on the path config.hcl names"
    )


def test_mlock_is_not_configured_and_the_ui_is_off() -> None:
    """OpenBao dropped mlock support: any disable_mlock line is a hard startup error.

    The setting is gone rather than flipped, so this asserts its absence -- a future
    edit re-adding it (in either direction) stops the server from booting at all. The
    lost protection moves to the host, and is documented, not silently dropped.
    """
    config = _read(OPENBAO_DIR / "config.hcl")
    assert not re.search(r"^\s*disable_mlock", config, re.MULTILINE), (
        "OpenBao refuses to start with disable_mlock set at all"
    )
    assert "ui = false" in config, "the bundled backend is driven by the API, not by hand"


def test_every_hop_to_the_bundled_store_is_https() -> None:
    """The listener serving TLS is only half of it; every client has to use it.

    This is the assertion the Vault overlay could not have made: it ran with
    ``tls_disable`` and pointed ``VAULT_ADDR`` at ``http://vault:8200``, so the
    bootstrap's AppRole traffic crossed the compose network in the clear on every
    boot. Pinning the scheme on both sides is what stops a later edit reintroducing
    a plaintext hop that nothing else would notice.
    """
    config = _read(OPENBAO_DIR / "config.hcl")
    for setting in ("api_addr", "cluster_addr"):
        match = re.search(rf'^{setting}\s*=\s*"([^"]+)"', config, re.MULTILINE)
        assert match is not None, f"config.hcl must set {setting}"
        assert match.group(1).startswith("https://"), (
            f"{setting} is what the server advertises to clients and peers"
        )

    services = _services(OVERLAY)

    # The server's own environment: BAO_ADDR is what its `bao status` healthcheck
    # dials, so a plaintext value here would fail against its own TLS listener.
    server = services["openbao"]["environment"]
    assert server["BAO_ADDR"].startswith("https://")
    assert server["BAO_API_ADDR"].startswith("https://")
    assert server["BAO_CACERT"] == "/openbao/tls/ca.crt"

    # The bootstrap container: this is the traffic the original report was about.
    init = services["openbao-init"]["environment"]
    assert init["BAO_ADDR"] == "https://openbao:8200"
    assert init["BAO_CACERT"] == "/openbao/tls/ca.crt", (
        "without the CA the self-signed certificate is not in any trust store"
    )

    # And the script's own fallback, for a run outside the overlay.
    script = _read(OPENBAO_DIR / "bootstrap.sh")
    fallback = re.search(r'BAO_ADDR="\$\{BAO_ADDR:-([^}]+)\}"', script)
    assert fallback is not None and fallback.group(1).startswith("https://")


def test_nothing_in_the_bundled_path_skips_certificate_verification() -> None:
    """A self-signed CA makes "just skip verification" a tempting one-line fix.

    It would also make the TLS pointless: an unverified connection encrypts against
    whoever answers. None of these escape hatches may appear in the bundled path.
    """
    escapes = (
        "BAO_SKIP_VERIFY",
        "VAULT_SKIP_VERIFY",
        "tls_skip_verify",
        "-tls-skip-verify",
        "--no-check-certificate",
        "--insecure",
        "InsecureSkipVerify",
    )
    for path in (
        OPENBAO_DIR / "bootstrap.sh",
        OPENBAO_DIR / "prep.sh",
        OPENBAO_DIR / "config.hcl",
        COMPOSE_DIR / OVERLAY,
    ):
        text = _read(path)
        for escape in escapes:
            assert escape not in text, f"{path.name} disables certificate verification"


# --- container hardening ------------------------------------------------------------


def test_openbao_publishes_no_host_port() -> None:
    """Nothing outside the Docker network should reach the bundled secret store."""
    openbao = _services(OVERLAY)["openbao"]
    assert "ports" not in openbao, "the bundled OpenBao must be `expose`d, never published"
    # The API port and Raft's cluster port. `expose` reaches only the Docker network;
    # what matters here is that neither ever appears under `ports`.
    assert openbao["expose"] == ["8200", "8201"]


def test_openbao_container_drops_privileges() -> None:
    openbao = _services(OVERLAY)["openbao"]
    assert openbao["cap_drop"] == ["ALL"]
    # No exceptions. IPC_LOCK was the one, for mlock; OpenBao no longer supports mlock,
    # so granting it again would widen the container for nothing.
    assert "cap_add" not in openbao
    assert "no-new-privileges:true" in openbao["security_opt"]
    assert openbao["read_only"] is True


def test_only_openbao_can_read_the_seal_key() -> None:
    """The seal key is the one credential that must not be shared.

    openbao-prep writes it and OpenBao reads it. Anything else mounting that
    volume — the init container, the API, the worker — would widen the blast
    radius of a compromise for no benefit.
    """
    services = _services(OVERLAY)
    for name, service in services.items():
        mounts = [str(v) for v in service.get("volumes", [])]
        touches_seal = any(v.startswith("openbao-seal:") for v in mounts)
        if name in {"openbao-prep", "openbao"}:
            assert touches_seal, f"{name} needs the seal volume"
        else:
            assert not touches_seal, f"{name} must not mount the seal key"


def test_api_and_worker_get_the_ca_but_no_key_material() -> None:
    services = _services(OVERLAY)
    for name in ("api", "worker"):
        mounts = [str(v) for v in services[name]["volumes"]]
        assert "openbao-tls:/openbao/tls:ro" in mounts, f"{name} must verify the certificate"
        # The CA is public material. Neither process may reach the seal key, the
        # bootstrap AppRole, or the recovery keys.
        assert not any(v.startswith("openbao-bootstrap-creds") for v in mounts)
        assert not any(v.startswith("openbao-recovery") for v in mounts)


def test_api_and_worker_read_credentials_read_only() -> None:
    """The creds mount lives in the base compose files, which own /run/secrets."""
    for base in ("docker-compose.dev.yml", "docker-compose.prod.yml"):
        services = _services(base)
        for name in ("api", "worker"):
            mounts = [str(v) for v in services[name]["volumes"]]
            assert "openbao-creds:/run/secrets:ro" in mounts, f"{base}:{name}"


# --- certificate renewal (issue 11) -----------------------------------------------


def test_the_server_reloads_a_renewed_certificate_on_its_own() -> None:
    """Without this a renewed certificate sits on disk while the old one expires.

    OpenBao otherwise reads its certificate only at start or on a SIGHUP, and
    nothing in this stack can send one: the server drops every capability and no
    container has the Docker socket.
    """
    listener = _read(OPENBAO_DIR / "config.hcl").split('listener "tcp"')[1].split("\n}")[0]
    assert re.search(r"^\s*tls_auto_reload\s*=\s*true\s*$", listener, re.M), listener
    interval = re.search(r'^\s*tls_auto_reload_interval\s*=\s*"([^"]+)"', listener, re.M)
    assert interval, "set the poll interval explicitly"
    # OpenBao refuses anything under 5s; anything over a day wastes the renewal margin.
    assert 5 <= _duration_seconds(interval.group(1)) <= 86400


def test_a_config_change_recreates_the_running_server() -> None:
    """config.hcl is a bind mount; Compose does not recreate a container for that.

    Without this an upgraded stack keeps running the configuration it started with:
    openbao-certs renews the files, and a server without tls_auto_reload never loads
    them. A label is part of what Compose compares, so tying it to the file's hash
    makes the next `up` recreate openbao whenever the file changes.
    """
    labels = _services(OVERLAY)["openbao"]["labels"]
    config = (OPENBAO_DIR / "config.hcl").read_bytes().replace(b"\r\n", b"\n")
    expected = hashlib.sha256(config).hexdigest()[:12]
    assert labels["sh.hegemony.openbao.config-sha256"] == expected, (
        "config.hcl changed: set the openbao label sh.hegemony.openbao.config-sha256 to "
        f"{expected!r} (sha256sum deploy/openbao/config.hcl | cut -c1-12)"
    )


def test_tls_auto_reload_needs_the_openbao_release_that_has_it() -> None:
    """tls_auto_reload arrived in OpenBao 2.7.0; an older image refuses the config."""
    for name, service in _services(OVERLAY).items():
        image = str(service.get("image", ""))
        if image.startswith("openbao/openbao:"):
            major, minor = (int(part) for part in image.split(":")[1].split(".")[:2])
            assert (major, minor) >= (2, 7), f"{name}: {image} predates tls_auto_reload"


def test_prep_and_the_renewer_use_the_same_lifetimes() -> None:
    """A renewal must issue what first boot issued, and judge it by the same window."""
    services = _services(OVERLAY)
    for name in ("OPENBAO_TLS_CERT_DAYS", "OPENBAO_TLS_RENEW_WITHIN_SECONDS", "OPENBAO_TLS_SANS"):
        assert (
            services["openbao-prep"]["environment"][name]
            == services["openbao-certs"]["environment"][name]
        ), name


def test_a_long_lived_service_renews_the_certificate() -> None:
    """Renewal must run on its own, also after a host reboot.

    openbao-prep is a true one-shot (see test_restart_policies.py), so the daemon
    never starts it at boot. Something with `restart: unless-stopped` has to run
    the renewal, or the certificate quietly expires a year after the first start.
    """
    certs = _services(OVERLAY)["openbao-certs"]
    assert certs["restart"] == "unless-stopped"
    assert certs["init"] is True, "a shell loop as PID 1 ignores SIGTERM"
    assert certs["environment"]["OPENBAO_PREP_SCOPE"] == "tls"
    loop = "".join(certs["entrypoint"])
    assert "/openbao/prep.sh" in loop
    assert "while" in loop and "sleep" in loop
    interval = int(_compose_default(certs["environment"]["OPENBAO_TLS_CHECK_INTERVAL_SECONDS"]))
    # The renewal window is 30 days; a check interval anywhere near it could miss it.
    assert 0 < interval <= 7 * 86400
    assert certs["depends_on"]["openbao-prep"]["condition"] == "service_completed_successfully"


def test_the_renewal_service_holds_the_ca_key_and_nothing_else() -> None:
    """It is the second container with the CA private key, so it gets the least.

    No seal key (test_only_openbao_can_read_the_seal_key covers that), no network,
    no credentials, and only the capabilities needed to rewrite the server key.
    """
    certs = _services(OVERLAY)["openbao-certs"]
    mounts = sorted(str(v) for v in certs["volumes"])
    assert mounts == [
        "../openbao/prep.sh:/openbao/prep.sh:ro",
        "openbao-ca:/openbao/ca",
        "openbao-tls:/openbao/tls",
    ]
    assert certs["network_mode"] == "none"
    assert "networks" not in certs and "ports" not in certs
    assert certs["cap_drop"] == ["ALL"]
    assert set(certs["cap_add"]) <= {"CHOWN", "DAC_OVERRIDE", "FOWNER"}
    assert "no-new-privileges:true" in certs["security_opt"]
    assert certs["read_only"] is True


def test_an_expiring_certificate_turns_the_renewal_service_unhealthy() -> None:
    """The warning before expiry: visible in `docker compose ps`, gating nothing."""
    services = _services(OVERLAY)
    certs = services["openbao-certs"]
    check = " ".join(certs["healthcheck"]["test"])
    assert "-checkend" in check
    assert "/openbao/tls/server.crt" in check
    assert "/openbao/tls/ca.crt" in check
    env = certs["environment"]
    warn = int(_compose_default(env["OPENBAO_TLS_WARN_WITHIN_SECONDS"]))
    renew = int(_compose_default(env["OPENBAO_TLS_RENEW_WITHIN_SECONDS"]))
    # Inside the renewal window, so the warning means renewal did not happen.
    assert 0 < warn < renew
    # A late certificate must not take the stack down before it actually expires.
    for name, service in services.items():
        assert "openbao-certs" not in service.get("depends_on", {}), (
            f"{name} must not gate on openbao-certs: its health is a warning only"
        )


def _holders(services: dict, volume: str) -> list[str]:
    return [
        name
        for name, service in services.items()
        if any(str(v).startswith(f"{volume}:") for v in service.get("volumes", []))
    ]


def test_only_the_signing_containers_mount_the_ca_key() -> None:
    """The CA key can mint certificates OpenBao's clients trust.

    It used to sit in openbao-tls, which openbao-init and openbao-token mount as
    root, so they could read it. Its own volume keeps it with the two containers
    that sign, neither of which serves requests.
    """
    assert sorted(_holders(_services(OVERLAY), "openbao-ca")) == ["openbao-certs", "openbao-prep"]


def test_bootstrap_creds_stay_with_the_init_container() -> None:
    """Nothing but openbao-init has any use for the scoped bootstrap AppRole."""
    assert _holders(_services(OVERLAY), "openbao-bootstrap-creds") == ["openbao-init"]


def test_the_default_recovery_quorum_needs_more_than_one_holder() -> None:
    """Out of the box no one person holding a share can use the recovery keys alone.

    The compose overlay and bootstrap.sh each carry the default, so they must agree.
    """
    environment = _services(OVERLAY)["openbao-init"]["environment"]
    shares = int(_compose_default(environment["OPENBAO_RECOVERY_SHARES"]))
    threshold = int(_compose_default(environment["OPENBAO_RECOVERY_THRESHOLD"]))
    script = _read(OPENBAO_DIR / "bootstrap.sh")

    assert 2 <= threshold < shares
    assert f'RECOVERY_SHARES="${{OPENBAO_RECOVERY_SHARES:-{shares}}}"' in script
    assert f'RECOVERY_THRESHOLD="${{OPENBAO_RECOVERY_THRESHOLD:-{threshold}}}"' in script


@pytest.mark.parametrize(
    ("threshold", "advice"),
    [("2", "to a different person"), ("1", "makes the quorum alone")],
)
def test_the_custody_advice_fits_the_quorum(threshold: str, advice: str) -> None:
    """A quorum of one is not told to split its shares so no one can act alone."""
    script = _read(OPENBAO_DIR / "bootstrap.sh")
    log = re.search(r"^log\(\) \{.*\}$", script, re.MULTILINE)
    function = re.search(
        r"^recovery_custody_advice\(\) \{\n.*?^\}$", script, re.MULTILINE | re.DOTALL
    )
    assert log is not None and function is not None

    printed = subprocess.run(
        ["sh", "-c", f"{log.group(0)}\n{function.group(0)}\nrecovery_custody_advice"],
        env={"RECOVERY_THRESHOLD": threshold},
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    assert advice in printed
    assert ("no one of them can act alone" in printed) == (threshold != "1")


def test_recovery_keys_never_leave_the_init_container() -> None:
    """Nothing else has a use for them, and one attempt to find one failed.

    An ``openbao-root`` service briefly mounted this volume to run the
    ``generate-root`` ceremony, on the assumption -- which the docs made too -- that
    the recovery keys are the way back in after bootstrap revokes the root token.
    They are not, as of OpenBao 2.6.0: ``bao operator generate-root`` calls the
    *authenticated* ``/sys/generate-root-token`` endpoint, so the ceremony answers
    ``403 permission denied`` when the keys are all you hold. The service was
    replaced by ``openbao-token``, which logs in with the ``hegemony-api`` AppRole
    and needs no recovery material at all.

    So this is back to a single holder, and the point of pinning it is that any new
    claimant is now a deliberate decision rather than a copied volume line.

    api and worker are covered separately above and must never hold either volume.
    """
    assert _holders(_services(OVERLAY), "openbao-recovery") == ["openbao-init"]


# --- credential lifecycle -----------------------------------------------------------


def test_approle_credentials_expire_and_are_bound() -> None:
    script = _read(OPENBAO_DIR / "bootstrap.sh")
    assert "token_ttl" in script
    assert "token_max_ttl" in script
    assert "secret_id_ttl" in script
    assert "secret_id_bound_cidrs" in script
    assert "token_bound_cidrs" in script


def test_superseded_secret_ids_are_destroyed() -> None:
    """The Vault setup left every secret ID it ever issued valid forever."""
    script = _read(OPENBAO_DIR / "bootstrap.sh")
    assert "secret-id-accessor/destroy" in script
    # Revoking without a grace period would break a process that has not yet
    # re-read its credential file.
    assert "REVOKE_GRACE_SECONDS" in script


def test_one_rotation_cycle_fits_inside_the_secret_id_ttl() -> None:
    """The two halves of the rotation design are set in different files and units.

    ``OPENBAO_SECRET_ID_TTL`` is an OpenBao duration read by bootstrap.sh;
    ``OPENBAO_ROTATE_INTERVAL_SECONDS`` is raw seconds, consumed by the loop in the
    compose overlay. Nothing ties them together, so shortening the TTL alone gives
    credentials that expire before their replacements are written — and the symptom
    (api and worker failing to authenticate) shows up hours later, nowhere near the
    setting that caused it.

    So: the shipped defaults must satisfy the invariant, and bootstrap.sh must refuse
    to start when they do not.
    """
    script = _read(OPENBAO_DIR / "bootstrap.sh")
    assert "check_rotation_fits_in_the_secret_id_ttl" in script
    assert re.search(r"^check_rotation_fits_in_the_secret_id_ttl$", script, re.MULTILINE), (
        "the guard must actually be called, not only defined"
    )

    environment = _services(OVERLAY)["openbao-init"]["environment"]
    ttl = _duration_seconds(_compose_default(environment["OPENBAO_SECRET_ID_TTL"]))
    interval = int(_compose_default(environment["OPENBAO_ROTATE_INTERVAL_SECONDS"]))
    grace = int(_compose_default(environment["OPENBAO_REVOKE_GRACE_SECONDS"]))

    assert ttl > 0, "an unbounded secret ID is the Vault behaviour this replaced"
    assert interval + grace < ttl, (
        f"a rotation cycle takes {interval + grace}s but a secret ID lives {ttl}s: "
        "every credential would expire before it was replaced"
    )


def test_the_revoke_grace_cannot_be_set_below_the_consumer_cache_ttl() -> None:
    """The grace has a floor as well as a ceiling, and the floor lives in Python.

    A superseded secret ID must stay valid long enough for the **worker** to refresh
    its backend-config cache. That window is ``_BACKEND_CACHE_TTL_SECONDS`` in
    apps/worker/template_resolver.py, so the shell guard's floor has to track it — if
    someone raises the Python constant and not the shell one, the grace silently stops
    covering the cache and the failure shows up as mid-flight auth errors in the
    worker, nowhere near either setting.

    Deliberately the worker alone: the API's cache
    (apps/api/services/secret_clients.py) is fingerprint-keyed with no TTL, so there is
    no equivalent number to bound. A cached API client does not pin a stale credential
    anyway — the config carries the credential's *path*, which the plugin re-reads at
    the next authentication. Naming both here would imply this assertion covers the API
    too, and it does not.
    """
    resolver = _read(REPO_ROOT / "apps" / "worker" / "template_resolver.py")
    match = re.search(r"^_BACKEND_CACHE_TTL_SECONDS\s*=\s*(\d+)", resolver, re.MULTILINE)
    assert match is not None, "the worker's backend-config cache TTL moved or was renamed"
    cache_ttl = int(match.group(1))

    script = _read(OPENBAO_DIR / "bootstrap.sh")
    floor = re.search(r"^MIN_REVOKE_GRACE_SECONDS=(\d+)", script, re.MULTILINE)
    assert floor is not None, "bootstrap.sh must pin a minimum revoke grace"
    assert int(floor.group(1)) >= cache_ttl, (
        f"the revoke grace floor ({floor.group(1)}s) is below the cache it must "
        f"outlast ({cache_ttl}s)"
    )
    assert "$MIN_REVOKE_GRACE_SECONDS" in script, "the floor must actually be enforced"

    # And the shipped default must satisfy its own floor.
    environment = _services(OVERLAY)["openbao-init"]["environment"]
    grace = int(_compose_default(environment["OPENBAO_REVOKE_GRACE_SECONDS"]))
    assert grace >= cache_ttl


def test_a_failed_accessor_list_is_reported_rather_than_skipped() -> None:
    """An unreadable LIST must not look like a role with nothing to revoke.

    The caller has just minted a secret ID for the role, so the list is never
    legitimately empty. Collapsing a failed call into "nothing to do" is how
    superseded secret IDs would start accumulating again — silently, which is the
    property the whole rotation design exists to remove.
    """
    script = _read(OPENBAO_DIR / "bootstrap.sh")
    body = script.split("queue_stale_secret_ids() {")[1].split("\n}")[0]

    assert "2>/dev/null" not in body, "discarding stderr hides why the list failed"
    assert re.search(r"rc=\$\?", body), "the exit status must be captured, not discarded"
    assert re.search(r'\[ "\$rc" -ne 0 \]', body), "a failed list must be distinguished"
    assert "err " in body, "a failed list must be reported at error level, not logged quietly"


def test_a_list_without_this_run_s_own_accessor_is_not_acted_on() -> None:
    """Emptiness is the weaker half of the test; presence of the new accessor is the real one.

    ``[]`` and ``{"keys":[]}`` are non-empty *strings* that parse to zero accessors, so
    a ``-z`` check waves them through and the role is silently skipped — the same
    silent-skip this design exists to remove, one layer down.

    The discriminator that actually works is whether the secret ID this run just minted
    comes back in the role's own list. It was created moments earlier, so a response
    without it is not describing this role, and nothing it *does* name can be trusted:
    revoking one of those could destroy a credential a reader is still holding. So the
    accessors are buffered and only committed once that check passes.
    """
    script = _read(OPENBAO_DIR / "bootstrap.sh")
    body = script.split("queue_stale_secret_ids() {")[1].split("\n}")[0]

    assert "found_keep" in body, (
        "the function must verify its own freshly minted accessor came back"
    )
    assert re.search(r'\[ "\$found_keep" -eq 0 \]', body), (
        "a list missing the new accessor must take the error path"
    )
    # Buffered first, committed after the check — appending straight to the global
    # would act on a response already judged untrustworthy.
    assert re.search(r"queued=\"\$\{queued\}", body), "stale accessors must be buffered"
    commit = body.index('PENDING_REVOKE="${PENDING_REVOKE}${queued}"')
    check = body.index('found_keep" -eq 0')
    assert check < commit, "the trust check must precede the commit to PENDING_REVOKE"


def test_root_token_is_revoked_and_never_written_to_disk() -> None:
    script = _read(OPENBAO_DIR / "bootstrap.sh")
    assert "bao token revoke -self" in script
    # The persisted init.json has the root token substituted out.
    assert "<revoked after bootstrap>" in script


def test_bootstrap_policy_grants_no_blanket_sys_access() -> None:
    """The bootstrap credential must not reach capability classes it has no use for.

    Read this for what it is: a scope check, not a containment claim. The policy
    cannot stop this credential reading secrets and no rewriting of it could --
    openbao-init issues the api and worker secret IDs and writes them to the shared
    volume, so it holds credentials that read the whole tree before policy is even
    consulted. The header of bootstrap.hcl says so; an earlier version of it claimed
    the opposite, and this test's own docstring repeated the claim.

    What the paths below are still worth pinning is that the credential stays inside
    the classes it provisions: no `sys/*` wildcard (so no arbitrary mount, no audit
    device), and no write to its own policy or its own role, which would let it
    outlive a revocation of the credential itself.
    """
    policy = _read(OPENBAO_DIR / "policies" / "bootstrap.hcl")
    assert 'path "sys/*"' not in policy
    assert 'path "*"' not in policy
    # It provisions the api/worker policies but deliberately not its own.
    assert 'path "sys/policies/acl/hegemony-api"' in policy
    assert 'path "sys/policies/acl/hegemony-bootstrap"' not in policy
    # Nor can it rewrite its own role: a role's token_policies decide what a login gets.
    assert 'path "auth/approle/role/hegemony-bootstrap"' not in policy
    # It must still be able to rotate its own secret ID, via the wildcard paths.
    assert 'path "auth/approle/role/+/secret-id"' in policy


def test_the_bootstrap_policy_states_the_boundary_it_actually_has() -> None:
    """The file must not promise containment it cannot deliver.

    It used to: "a compromised bootstrap credential cannot read secrets". That is
    false by construction, and a security comment that overstates its own guarantee
    is worse than none -- it is the sentence someone quotes when deciding the volume
    does not need protecting.
    """
    policy = _read(OPENBAO_DIR / "policies" / "bootstrap.hcl")

    assert "cannot read secrets" not in policy, (
        "bootstrap.hcl claims this credential cannot read secrets. openbao-init "
        "issues and stores the api AppRole's secret ID, so it always can."
    )
    assert "openbao-bootstrap-creds" in policy, (
        "bootstrap.hcl should name the volume that is the real trust boundary"
    )


def test_backend_config_uses_credential_file_paths_not_resolved_values() -> None:
    """Rotation only reaches a running process through the *_file fields.

    A ``{{ file(...) }}`` placeholder is resolved to a literal value once, when
    the host builds the client, so a rotated credential would never be seen.
    """
    settings = _read(REPO_ROOT / "apps" / "api" / "routers" / "settings.py")
    assert '"api_role_id_file"' in settings
    assert '"worker_secret_id_file"' in settings
    assert '"api_role_id":' not in settings, "resolved-once values defeat rotation"
    assert '"ca_cert_file"' in settings
    assert '"verify_ssl": True' in settings


# --- the demo's secondary Vault -----------------------------------------------------


def test_the_api_uses_transit_keys_but_cannot_manage_them() -> None:
    """Managed Terraform/OpenTofu state keys: create and use, never reconfigure.

    The API wraps and unwraps state data keys with one Transit key per
    organization. Anything below a key (config, which can allow deletion or
    export; rotate; trim, which destroys old key versions and so old states)
    stays out of its reach, and the worker gets no Transit access at all.
    """
    api = _read(OPENBAO_DIR / "policies" / "api.hcl")
    assert 'path "transit/datakey/plaintext/hegemony-org-*"' in api
    assert 'path "transit/decrypt/hegemony-org-*"' in api
    # "*" is a prefix glob (and literal anywhere but at the end), so any glob
    # rule under transit/keys/ would also grant update on a key's config,
    # rotate and trim paths, and no deny rule can take them back. Checked
    # against OpenBao 2.6 and Vault 1.19: only "+" (one segment) keeps them out.
    key_rules = re.findall(r'path "(transit/keys/[^"]*)"', api)
    assert key_rules == ["transit/keys/+"], key_rules
    key_capabilities = api.split('path "transit/keys/+"')[1].split("}")[0]
    # Only what creating a key needs: no delete, and no read of the metadata
    # of every key on the mount (the API and the vault plugin never read one).
    assert re.findall(r'"(\w+)"', key_capabilities) == ["create", "update"], key_capabilities
    assert "transit/export" not in api
    assert "transit" not in _read(OPENBAO_DIR / "policies" / "worker.hcl")

    bootstrap = _read(OPENBAO_DIR / "policies" / "bootstrap.hcl")
    assert 'path "sys/mounts/transit"' in bootstrap
    script = _read(OPENBAO_DIR / "bootstrap.sh")
    assert "ensure_transit_mount\n" in script


def test_ci_watches_a_renewal_reach_the_running_server() -> None:
    """The static tests above pin the wiring; this job proves the lifecycle live."""
    ci = _read(REPO_ROOT / ".github" / "workflows" / "ci.yml")
    job = re.split(
        r"\n  [a-z][\w-]*:\n", ci.split("\n  openbao-tls-lifecycle:\n", 1)[1], maxsplit=1
    )[0]
    assert "run: python3 scripts/check-openbao-tls-lifecycle.py" in job
    assert "needs.changes.outputs.openbao_tls == 'true'" in job
    watched = ci.split("            openbao_tls:\n", 1)[1].split(":\n", 1)[0]
    for path in (
        "deploy/openbao/prep.sh",
        "deploy/openbao/config.hcl",
        "deploy/compose/docker-compose.openbao-internal.yml",
        "scripts/check-openbao-tls-lifecycle.py",
    ):
        assert f"              - '{path}'" in watched, path
    gate = ci.split("\n  ci:\n", 1)[1]
    assert "openbao-tls-lifecycle," in gate.split("]", 1)[0], "the CI gate must wait for the job"


def test_the_lifecycle_check_runs_the_real_overlay_with_short_lifetimes() -> None:
    """Short lifetimes come in through the overlay's own variables, nothing else."""
    script = _read(REPO_ROOT / "scripts" / "check-openbao-tls-lifecycle.py")
    assert 'OVERLAY = COMPOSE_DIR / "docker-compose.openbao-internal.yml"' in script
    certs_env = _services(OVERLAY)["openbao-certs"]["environment"]
    for name in re.findall(r'"(OPENBAO_TLS_[A-Z_]+)":', script):
        assert name in certs_env, f"{name} is not a variable openbao-certs reads"
    # Nothing under deploy/openbao is swapped out: the reload is the production one.
    assert '"openbao" /' not in script and "deploy/openbao" not in script
