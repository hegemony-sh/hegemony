# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Compose-level assertions for the Docker-in-Docker sandbox.

Raw-YAML string pinning in the house pattern of ``test_openbao_hardening.py``:
the sandbox file's security- and correctness-critical wiring (privileged
sandbox, TLS-off TCP never published and served on the stack network only,
fixed address, shared-workspace volume registration, worker daemon selection,
egress NFLOG sidecar) must not drift silently. The demo's own overlay, which layers on top of this one, is pinned
the same way in the hegemony-demo repository. See
docs/architecture/container-sandbox.md.

The sandbox is mandatory, so this also runs both launchers (``dc.sh`` and the
compose Taskfile's ``_compose``) and checks every other script that assembles a
compose file list: no entry point may produce a stack without it.
"""

from __future__ import annotations

import ipaddress
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
DIND_COMPOSE_PATH = COMPOSE_DIR / "docker-compose.dind.yml"
COMPOSE_TASKFILE_PATH = COMPOSE_DIR / "Taskfile.yml"
DC_SH_PATH = COMPOSE_DIR / "dc.sh"
DEV_ENV_EXAMPLE_PATH = COMPOSE_DIR / ".env.dev.example"
PROD_ENV_EXAMPLE_PATH = COMPOSE_DIR / ".env.prod.example"
DIND_FILE = "docker-compose.dind.yml"

# The overlay must *require* this rather than default it: it stacks on any
# base file and each base declares its own shared-workspace volume name, so a
# default would register one env's name on every env's sandbox daemon.
_REQUIRED_VOLUME_EXPR = "${HEGEMONY_SHARED_WORKSPACE_VOLUME:?"


def test_dind_service_shape() -> None:
    compose = yaml.safe_load(DIND_COMPOSE_PATH.read_text(encoding="utf-8"))
    dind = compose["services"]["dind"]

    assert dind["image"].startswith("docker:28-dind"), "pin the dind image tag"
    assert dind["privileged"] is True
    assert dind["restart"] == "unless-stopped"
    # Empty DOCKER_TLS_CERTDIR turns off TLS provisioning; the entrypoint then
    # serves the unix socket plus plain TCP 2375 itself. No --host flags may
    # appear in command (duplicate listeners abort dockerd startup), and the
    # unix socket must stay served for attach_docker_socket steps.
    assert "DOCKER_TLS_CERTDIR=" in dind["environment"]
    assert not any(str(arg).startswith("--host") for arg in dind["command"])
    assert "--mtu=${HEGEMONY_DIND_MTU:-1500}" in dind["command"]
    # Dual-stack daemon: --ipv6 + a ULA fixed-cidr-v6 for the inner default
    # bridge, and --ip6tables so the DOCKER-USER v6 chain and NAT66 exist.
    assert "--ipv6" in dind["command"]
    assert "--ip6tables" in dind["command"]
    assert "--fixed-cidr-v6=${HEGEMONY_DIND_FIXED_CIDR_V6:-fd00:d00d::/64}" in dind["command"]

    # Fixed addresses: v4 is the next-hop of the demo's host route into the lab
    # subnet; both must survive dind recreation.
    assert dind["networks"]["default"]["ipv4_address"] == "${HEGEMONY_DIND_IPV4:-172.28.100.10}"
    assert dind["networks"]["default"]["ipv6_address"] == "${HEGEMONY_DIND_IPV6:-fd00:28:100::10}"

    # Named data volume (persistence + one-stroke cleanup) and the worker's
    # shared-workspace bytes at the path dind-init binds the named volume to.
    assert "dind-data:/var/lib/docker" in dind["volumes"]
    assert "shared-workspaces:/data/shared" in dind["volumes"]
    assert "dind-data" in compose["volumes"]

    assert dind["healthcheck"]["test"] == ["CMD", "docker", "info"]


def test_dind_daemon_api_is_never_published() -> None:
    """The TLS-off daemon API must stay stack-internal: no 2375/2376 publish."""
    compose = yaml.safe_load(DIND_COMPOSE_PATH.read_text(encoding="utf-8"))
    dind = compose["services"]["dind"]

    for port in dind.get("ports", []):
        assert "2375" not in str(port), port
        assert "2376" not in str(port), port
    assert not dind.get("ports"), "Shared sandbox services must not publish demo ports"


def test_dind_serves_the_daemon_api_on_the_stack_network_only() -> None:
    """dind's entrypoint drops TCP 2375/2376 on every interface but the stack one.

    The worker, the API and dind-init reach tcp://dind:2375 over the stack
    network; flow containers, with or without an egress policy, reach the
    daemon only through an attach_docker_socket bind of the unix socket. The
    rules cover both families and both API ports, and go in before dockerd
    starts. test_egress_docker_integration.py runs this entrypoint against a
    real daemon.
    """
    compose = yaml.safe_load(DIND_COMPOSE_PATH.read_text(encoding="utf-8"))
    dind = compose["services"]["dind"]

    shell, flags, script, argv0 = dind["entrypoint"]
    assert (shell, flags, argv0) == ("/bin/sh", "-ec", "dockerd-entrypoint.sh")
    # The stack interface is the one holding the address compose pins on it,
    # so the two must be one expression.
    address = dind["networks"]["default"]["ipv4_address"]
    assert script.startswith(f"addr={address}\n")
    assert 'ip -o -4 addr show to "$$addr/32"' in script
    assert 'if [ -z "$$stack_if" ]; then' in script
    assert "for ipt in iptables ip6tables; do" in script
    assert "for port in 2375 2376; do" in script
    drop = '"$$ipt" -I INPUT -p tcp --dport "$$port" ! -i "$$stack_if" -j DROP'
    assert drop in script
    # Rules first, then the image's own entrypoint with `command` as its
    # arguments, so the unix socket and the TCP listener are served as before.
    assert script.rstrip().endswith('exec dockerd-entrypoint.sh "$$@"')
    assert script.index(drop) < script.index("exec dockerd-entrypoint.sh")


def test_dind_network_declares_parameterized_subnet() -> None:
    compose = yaml.safe_load(DIND_COMPOSE_PATH.read_text(encoding="utf-8"))
    network = compose["networks"]["default"]

    # Dual-stack: enable_ipv6 plus a parameterized v4 and v6 (ULA) subnet.
    # ip_range fences dynamic allocation away from dind's fixed addresses —
    # see test_fixed_addresses_sit_outside_the_dynamic_ip_range for why.
    assert network["enable_ipv6"] is True
    assert network["ipam"]["config"] == [
        {
            "subnet": "${HEGEMONY_COMPOSE_SUBNET:-172.28.100.0/24}",
            "ip_range": "${HEGEMONY_COMPOSE_IP_RANGE:-172.28.100.128/25}",
            "gateway": "${HEGEMONY_COMPOSE_GATEWAY:-172.28.100.1}",
        },
        {
            "subnet": "${HEGEMONY_COMPOSE_SUBNET_V6:-fd00:28:100::/64}",
            "ip_range": "${HEGEMONY_COMPOSE_IP_RANGE_V6:-fd00:28:100::1:0/112}",
            "gateway": "${HEGEMONY_COMPOSE_GATEWAY_V6:-fd00:28:100::1}",
        },
    ]


def test_dind_init_registers_shared_workspace_volume() -> None:
    """dind-init must bind the worker-managed /data/shared as the named volume.

    The name must equal the worker's HEGEMONY_SHARED_WORKSPACE_VOLUME so the
    handler's `--mount type=volume,...,volume-subpath=<run_id>` argv resolves
    on the dind daemon into the directories the worker creates and cleans up.
    """
    compose = yaml.safe_load(DIND_COMPOSE_PATH.read_text(encoding="utf-8"))
    init = compose["services"]["dind-init"]

    assert init["image"].startswith("docker:28-cli")
    assert init["depends_on"] == {"dind": {"condition": "service_healthy"}}
    assert "DOCKER_HOST=tcp://dind:2375" in init["environment"]

    script = init["command"][0]
    assert "docker volume create" in script
    assert "--opt type=none --opt o=bind --opt device=/data/shared" in script
    assert _REQUIRED_VOLUME_EXPR in script


def test_dind_init_prepulls_the_egress_helper_image() -> None:
    """The helper image must be warmed here, and never block the stack.

    The sandbox daemon starts with an empty image store, so without this the
    first policied step's `docker run` pulls a few hundred MB inline and
    stalls for ~18s (container-sandbox.md#dind-init). The worker gates on this one-shot
    completing, so the pull has to stay best-effort: a registry hiccup must
    degrade to the old inline pull, not stop the stack from booting.
    """
    compose = yaml.safe_load(DIND_COMPOSE_PATH.read_text(encoding="utf-8"))
    script = compose["services"]["dind-init"]["command"][0]

    # Same expression as container_egress_helper_image's default, resolved
    # from the same --env-file the worker's env_file supplies, so the two
    # sides cannot name different images.
    assert 'docker pull "${HEGEMONY_CONTAINER_EGRESS_HELPER_IMAGE:-docker:28-dind}"' in script

    # `sh -ec` aborts the script on any failure, so the pull needs its own
    # escape hatch — and it must come after the volume registration, which is
    # the part that genuinely must succeed.
    pull_line = next(line for line in script.splitlines() if "docker pull" in line)
    assert script.index("hegemony-sandbox-marker") < script.index(pull_line)
    assert "||" in script[script.index(pull_line) :]


def test_dind_init_stamps_tokenized_sandbox_marker() -> None:
    """The attestation marker must carry the required deployment token.

    Egress enforcement (container-sandbox.md#enforcement) refuses daemons whose marker volume is
    absent or holds a different token, so dind-init must stamp it and the
    token must be required (`:?`) — a tokenless sandbox would fail every
    policied step with a confusing runtime error instead of a compose-time
    one.
    """
    compose = yaml.safe_load(DIND_COMPOSE_PATH.read_text(encoding="utf-8"))
    script = compose["services"]["dind-init"]["command"][0]

    assert "hegemony-sandbox-marker" in script
    assert "hegemony.sandbox.token=${HEGEMONY_SANDBOX_TOKEN:?" in script

    worker_env = compose["services"]["worker"]["environment"]
    token_entries = [e for e in worker_env if e.startswith("HEGEMONY_CONTAINER_SANDBOX_TOKEN=")]
    assert len(token_entries) == 1
    # Same required variable feeds both sides so they can never disagree.
    assert "${HEGEMONY_SANDBOX_TOKEN:?" in token_entries[0]


def test_dind_overlay_wires_worker_daemon_selection() -> None:
    compose = yaml.safe_load(DIND_COMPOSE_PATH.read_text(encoding="utf-8"))
    worker = compose["services"]["worker"]

    # dind-init must complete before the worker can run steps: a step's
    # volume mount racing ahead of the registration would leave a plain
    # empty volume squatting on the shared-workspaces name.
    assert worker["depends_on"] == {
        "dind": {"condition": "service_healthy"},
        "dind-init": {"condition": "service_completed_successfully"},
    }
    # ${VAR:-default}, NOT ${VAR-default}: an explicitly EMPTY env value
    # must still resolve to the sandbox. The unset-only form let an empty
    # value reach the worker, whose container runtime then used the host
    # daemon (root on the machine) for every flow container.
    assert (
        "HEGEMONY_CONTAINER_DOCKER_HOST=${HEGEMONY_CONTAINER_DOCKER_HOST:-tcp://dind:2375}"
        in worker["environment"]
    )
    # The worker's volume name and the dind-side registration must be the
    # same compose expression — substitution cannot read service environment
    # blocks, so repeating it is what guarantees they always agree.
    prefix = f"HEGEMONY_SHARED_WORKSPACE_VOLUME={_REQUIRED_VOLUME_EXPR}"
    assert any(entry.startswith(prefix) for entry in worker["environment"])
    init_script = compose["services"]["dind-init"]["command"][0]
    assert _REQUIRED_VOLUME_EXPR in init_script
    # Compose merges service volume lists by target path, so the overlay
    # adding its own mount does not displace the base file's. The overlay may
    # only ever add the read-only NFLOG stream, nothing else.
    assert worker["volumes"] == ["egress-nflog:/var/log/hegemony-egress:ro"]


def test_dind_overlay_wires_api_sandbox_pruning() -> None:
    compose = yaml.safe_load(DIND_COMPOSE_PATH.read_text(encoding="utf-8"))
    api = compose["services"]["api"]

    # The API runs the maintenance registry, so the sandbox prune job needs
    # the same endpoint expression the worker gets — an empty value resolves
    # to the sandbox here too, rather than leaving the job without a daemon.
    assert (
        "HEGEMONY_CONTAINER_DOCKER_HOST=${HEGEMONY_CONTAINER_DOCKER_HOST:-tcp://dind:2375}"
        in api["environment"]
    )
    # Attestation is what makes the prune safe: without the same token
    # dind-init stamps into the marker volume, the job refuses to delete.
    token_prefix = "HEGEMONY_CONTAINER_SANDBOX_TOKEN=${HEGEMONY_SANDBOX_TOKEN:?"
    assert any(entry.startswith(token_prefix) for entry in api["environment"])
    worker_token = next(
        entry
        for entry in compose["services"]["worker"]["environment"]
        if entry.startswith("HEGEMONY_CONTAINER_SANDBOX_TOKEN=")
    )
    api_token = next(
        entry
        for entry in api["environment"]
        if entry.startswith("HEGEMONY_CONTAINER_SANDBOX_TOKEN=")
    )
    # Both services must attest against the identical expression; a drift here
    # would let one of them talk to a daemon the other rejects.
    assert api_token == worker_token
    # The API gets no Docker socket — it reaches the sandbox over TCP only.
    assert "volumes" not in api


def _compose_files(argv: list[str]) -> list[str]:
    """The basenames of every ``-f``/``--file`` file in a compose argv, in order."""
    return [Path(argv[i + 1]).name for i, arg in enumerate(argv[:-1]) if arg in ("-f", "--file")]


def _run_dc_sh(tmp_path: Path, *, ok: bool = True, **env: str) -> tuple[list[str], str]:
    """Run dc.sh against a stub ``docker`` and return (compose argv, stderr).

    dc.sh ends in ``exec docker compose ...``; the stub records the argv it was
    handed instead of reaching a daemon, so this exercises the real script.
    With ``ok=False`` the run is expected to fail instead.
    """
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    stub = stub_dir / "docker"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    stub.chmod(0o755)
    result = subprocess.run(
        ["bash", str(DC_SH_PATH), "config"],
        cwd=COMPOSE_DIR,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": f"{stub_dir}{os.pathsep}/usr/bin:/bin", **env},
    )
    assert (result.returncode == 0) == ok, result.stderr
    return result.stdout.splitlines(), result.stderr


def _taskfile_overlay_flags(
    services: str, env: str = "dev", *, ok: bool = True
) -> tuple[list[str], str]:
    """Run the compose Taskfile's OVERLAY_FLAGS script and return (argv, stderr).

    Taken from the YAML and run as-is with its three template variables filled
    in, so this tests the script the launcher runs rather than a paraphrase.
    With ``ok=False`` the run is expected to fail instead.
    """
    taskfile = yaml.safe_load(COMPOSE_TASKFILE_PATH.read_text(encoding="utf-8"))
    script = taskfile["tasks"]["_compose"]["vars"]["OVERLAY_FLAGS"]["sh"]
    script = script.replace("{{.SERVICES}}", services)
    script = script.replace("{{.COMPOSE_DIR}}", str(COMPOSE_DIR))
    script = script.replace("{{.ENV}}", env)
    assert "{{" not in script, "OVERLAY_FLAGS grew a template variable this test does not fill"
    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert (result.returncode == 0) == ok, result.stderr
    return result.stdout.split(), result.stderr


def _taskfile_default(name: str) -> str:
    taskfile = yaml.safe_load(COMPOSE_TASKFILE_PATH.read_text(encoding="utf-8"))
    return taskfile["vars"][name]


@pytest.mark.parametrize(
    ("env", "services"),
    [
        ("dev", ""),  # dc.sh's own dev default list
        ("prod", ""),  # dc.sh's own prod default list
        ("dev", "core"),
        ("prod", "core"),
        ("prod", "auth,s3"),
    ],
)
def test_dc_sh_always_applies_the_sandbox(tmp_path: Path, env: str, services: str) -> None:
    """Every dc.sh stack carries the sandbox, `core` included, exactly once.

    It is appended outside the `core` gate and after the SERVICES overlays,
    so a caller cannot leave it out: without it the worker has no daemon for
    flow containers. `core` is what every root `db:*` task passes.
    """
    argv, _ = _run_dc_sh(tmp_path, ENV=env, SERVICES=services)
    files = _compose_files(argv)

    assert files[0] == f"docker-compose.{env}.yml"
    assert files.count(DIND_FILE) == 1, files
    # After every SERVICES overlay, the same order the appliance uses.
    assert files[-1] == DIND_FILE, files


def test_dc_sh_keeps_the_sandbox_under_build_local_and_extra_files(tmp_path: Path) -> None:
    """The auto-added prod-local and any EXTRA_FILES do not displace it.

    EXTRA_FILES must still come last so a file layered on top of the stack
    (the demo's, say) can override what the sandbox file sets.
    """
    argv, _ = _run_dc_sh(
        tmp_path,
        ENV="prod",
        SERVICES="core",
        BUILD="local",
        EXTRA_FILES="-f ./docker-compose.otel.yml",
    )
    files = _compose_files(argv)

    assert files == [
        "docker-compose.prod.yml",
        "docker-compose.prod-local.yml",
        DIND_FILE,
        "docker-compose.otel.yml",
    ]


@pytest.mark.parametrize("name", ["dind", "vault-internal"])
def test_dc_sh_refuses_the_removed_overlay_names(tmp_path: Path, name: str) -> None:
    """`dind` and `vault-internal` were pre-release names; dc.sh no longer takes them."""
    _, stderr = _run_dc_sh(tmp_path, ok=False, ENV="dev", SERVICES=f"auth,{name}")

    assert f"Unknown service overlay: {name}" in stderr


@pytest.mark.parametrize(
    "extra_files",
    [
        f"-f ./{DIND_FILE}",
        f"-f {DIND_FILE}",
        f"-f ./docker-compose.otel.yml --file {DIND_FILE} -f ./docker-compose.https.yml",
        f"--file=./{DIND_FILE}",
        f"-f ./docker-compose.otel.yml -f./{DIND_FILE}",
        f"-f=./{DIND_FILE}",
        # Paths to it that no list of names would think of: dc.sh runs in the
        # compose directory, so these all name the file it applies itself.
        f"-f {DIND_COMPOSE_PATH}",
        f"--file {DIND_COMPOSE_PATH} -f ./docker-compose.otel.yml",
        f"-f ../compose/{DIND_FILE}",
        f"-f ./docker-compose.otel.yml --file={DIND_COMPOSE_PATH}",
        f"-f../compose/{DIND_FILE} -f ./docker-compose.https.yml",
    ],
)
def test_dc_sh_drops_the_sandbox_file_from_extra_files(tmp_path: Path, extra_files: str) -> None:
    """Naming the sandbox in EXTRA_FILES warns and does not apply it twice.

    Applied twice, compose merges the two ipam blocks into one without the
    IPv4 pool while dind still asks for a fixed IPv4 address: `config` passes
    and `up` fails. It is the same file however the operand spells it, as a
    separate or joined flag and by a relative, absolute or `..` path. Every
    other EXTRA_FILES entry keeps its place.
    """
    argv, stderr = _run_dc_sh(tmp_path, ENV="prod", SERVICES="core", EXTRA_FILES=extra_files)
    files = _compose_files(argv)

    others = [Path(word).name for word in extra_files.split() if word.endswith(".yml")]
    assert files == ["docker-compose.prod.yml", DIND_FILE] + [f for f in others if f != DIND_FILE]
    # Joined spellings (--file=..., -f./...) never show up as a separate -f word,
    # so count every argv word that names the file, not just the -f operands.
    assert sum(word.endswith(DIND_FILE) for word in argv) == 1, argv
    assert "EXTRA_FILES naming docker-compose.dind.yml is ignored" in stderr


@pytest.mark.parametrize(
    "operand",
    [
        "-f {path}",
        "--file {path}",
        "--file={path}",
        "-f{path}",
        # One that does not exist is not the sandbox file either; compose says
        # so, which is better than dc.sh dropping it without a word.
        f"-f ./missing/{DIND_FILE}",
    ],
)
def test_dc_sh_keeps_another_file_named_like_the_sandbox(tmp_path: Path, operand: str) -> None:
    """A file of the same name in another directory is a different file, so it stays.

    The demo stack layers its own overlay on top of this one, and an overlay
    with the same basename there must reach compose unwarned, after the
    sandbox file it layers on.
    """
    other = tmp_path / "demo" / DIND_FILE
    other.parent.mkdir()
    other.write_text("services: {}\n", encoding="utf-8")
    extra_files = operand.format(path=other)

    argv, stderr = _run_dc_sh(tmp_path, ENV="prod", SERVICES="core", EXTRA_FILES=extra_files)

    # dc.sh's own sandbox file, then the operand exactly as it was spelled.
    after_sandbox = argv[argv.index(f"./{DIND_FILE}") + 1 : argv.index("--env-file")]
    assert after_sandbox == extra_files.split()
    assert "EXTRA_FILES naming docker-compose.dind.yml" not in stderr


def test_dc_sh_is_committed_executable() -> None:
    """The docs run it as `./dc.sh`, which needs the executable bit in git.

    A clone takes the file mode from the index, not from anyone's working tree,
    so a 100644 entry makes the CONTRIBUTING.md local setup and the sandbox
    runbooks fail with `Permission denied` on a fresh checkout.
    """
    result = subprocess.run(
        ["git", "ls-files", "--stage", "--", DC_SH_PATH.relative_to(REPO_ROOT).as_posix()],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.split()[:1] == ["100755"], result.stdout


@pytest.mark.parametrize(
    "services",
    [
        "core",
        "DEV_DEFAULT_SERVICES",
        "PROD_DEFAULT_SERVICES",
        "PROD_LOCAL_SERVICES",
        # dev:auth:disable/status recreate and exec the api with this list;
        # before the sandbox was unconditional they dropped its environment.
        "NO_AUTH_SERVICES",
    ],
)
def test_compose_taskfile_always_applies_the_sandbox(services: str) -> None:
    """The Taskfile's own launcher appends the sandbox for every SERVICES value."""
    value = services if services == "core" else _taskfile_default(services)
    env = "prod" if services.startswith("PROD_") else "dev"
    argv, _ = _taskfile_overlay_flags(value, env)
    files = _compose_files(argv)

    assert files.count(DIND_FILE) == 1, files
    assert files[-1] == DIND_FILE, files
    # The flag must name the file inside the compose directory, like the base.
    assert str(COMPOSE_DIR / DIND_FILE) in argv


@pytest.mark.parametrize("name", ["dind", "vault-internal"])
def test_compose_taskfile_refuses_the_removed_overlay_names(name: str) -> None:
    """The names map straight onto filenames there, so they must be refused, not accepted."""
    _, stderr = _taskfile_overlay_flags(f"auth,{name}", ok=False)

    assert f"Unknown overlay in SERVICES: {name}" in stderr


# A `-f` naming a base environment file, literally or through a variable
# (`docker-compose.${ENV}.yml`), and a `-f` naming the sandbox file.
_BASE_FILE_FLAG_RE = re.compile(
    r'-f\s+"?[^\s"]*docker-compose\.(?:dev|prod|\$\{?[A-Za-z_]+\}?)\.yml'
)
_DIND_FILE_FLAG_RE = re.compile(r'-f\s+"?[^\s"]*docker-compose\.dind\.yml')


def test_every_script_that_picks_a_base_file_also_applies_the_sandbox() -> None:
    """A compose file list assembled outside the two launchers must add it too.

    objectstore-backup.sh used to recreate api and worker with a list of its
    own. Before that list named the sandbox file, a backup or restore recreated
    the worker without HEGEMONY_CONTAINER_DOCKER_HOST, which put flow
    containers on the host daemon. It now runs compose through dc.sh and picks
    no base file, so it is not found here any more: test_objectstore_backup.py
    holds its compose calls to dc.sh's flags, the sandbox included. A script
    that goes back to a list of its own is found, and checked, here.
    """
    launchers = {
        path.relative_to(REPO_ROOT).as_posix(): path.read_text(encoding="utf-8")
        for root in ("scripts", "deploy")
        for path in sorted((REPO_ROOT / root).rglob("*.sh"))
        if _BASE_FILE_FLAG_RE.search(path.read_text(encoding="utf-8"))
    }
    # dc.sh builds the one list left; if it is not found, this test checks nothing.
    assert "deploy/compose/dc.sh" in launchers
    missing = sorted(
        name for name, text in launchers.items() if not _DIND_FILE_FLAG_RE.search(text)
    )
    assert not missing, f"compose file lists without {DIND_FILE}: {missing}"


def test_env_examples_set_the_required_shared_workspace_volume() -> None:
    """Both env examples must set the variable live, not as a comment.

    The sandbox file has no default for it, so a stack whose env file was
    copied from an example with the line commented out fails to render at all.
    Each example names *its own* base file's volume, so the sandbox-side
    registration carries the same name as the compose volume it binds.
    """
    for path, expected in (
        (DEV_ENV_EXAMPLE_PATH, "hegemony-dev-shared-workspaces"),
        (PROD_ENV_EXAMPLE_PATH, "hegemony-prod-shared-workspaces"),
    ):
        lines = path.read_text(encoding="utf-8").splitlines()
        assert f"HEGEMONY_SHARED_WORKSPACE_VOLUME={expected}" in lines, path.name


def test_env_examples_carry_a_live_sandbox_token_line() -> None:
    """Every stack renders the sandbox, so every env file needs the token.

    The sandbox file requires it (`:?`), and it is no longer an opt-in: an
    example that only mentions it in a comment yields an env file every
    compose command rejects. Dev ships a working placeholder so a fresh
    checkout comes up; prod ships the line empty, so compose refuses to render
    until the operator generates one, the same way the other prod secrets do.
    """
    dev = DEV_ENV_EXAMPLE_PATH.read_text(encoding="utf-8").splitlines()
    prod = PROD_ENV_EXAMPLE_PATH.read_text(encoding="utf-8").splitlines()

    dev_tokens = [line for line in dev if line.startswith("HEGEMONY_SANDBOX_TOKEN=")]
    assert len(dev_tokens) == 1, dev_tokens
    assert dev_tokens[0] != "HEGEMONY_SANDBOX_TOKEN=", "dev needs a working placeholder"

    assert prod.count("HEGEMONY_SANDBOX_TOKEN=") == 1
    # The generate instruction sits in the comment block right above it.
    above = prod[: prod.index("HEGEMONY_SANDBOX_TOKEN=")][-8:]
    assert any(line.startswith("# Generate: openssl rand") for line in above), above


def test_env_examples_drop_the_host_socket_rollback() -> None:
    """Nothing may still tell an operator that an empty daemon means the host."""
    for path in (DEV_ENV_EXAMPLE_PATH, PROD_ENV_EXAMPLE_PATH):
        text = path.read_text(encoding="utf-8")
        assert "host socket (rollback)" not in text, path.name
        assert "opt-in: SERVICES=...,dind" not in text, path.name
        # Nothing in this repository reads it; the demo overlay owns that port.
        assert "HEGEMONY_DIND_GITEA_BIND" not in text, path.name


def test_fixed_addresses_sit_outside_the_dynamic_ip_range() -> None:
    """dind's fixed addresses must be unstealable at boot.

    A host reboot auto-starts the surviving containers in arbitrary order and
    IPAM hands out dynamic addresses sequentially from the bottom of the
    subnet. Before the ip_range fence, whichever sibling drew dind's fixed
    address first left dind permanently unable to start ("Address already in
    use" is a start failure, not a crash the restart policy can ride out) —
    a dead sandbox with every other container green. The invariant, for the
    compose defaults and for every env file that overrides them: the fixed
    addresses and the gateway live inside the subnet but OUTSIDE the dynamic
    ip_range, and the ip_range lives inside the subnet.
    """

    def check(label: str, subnet: str, ip_range: str, gateway: str, fixed: str) -> None:
        net = ipaddress.ip_network(subnet)
        pool = ipaddress.ip_network(ip_range)
        assert pool.subnet_of(net), f"{label}: ip_range {pool} outside subnet {net}"
        for name, addr in (("gateway", gateway), ("dind", fixed)):
            ip = ipaddress.ip_address(addr)
            assert ip in net, f"{label}: {name} {ip} outside subnet {net}"
            assert ip not in pool, (
                f"{label}: {name} {ip} inside the dynamic ip_range {pool} — "
                "a dynamically-addressed container can steal it at boot"
            )

    # Compose-file defaults: pull the `${VAR:-default}` fallbacks out of the
    # network block so the defaults stay consistent even with no env file.
    raw = DIND_COMPOSE_PATH.read_text(encoding="utf-8")
    defaults = dict(re.findall(r"\$\{(HEGEMONY_[A-Z0-9_]+):-([^}]+)\}", raw))
    check(
        "defaults/v4",
        defaults["HEGEMONY_COMPOSE_SUBNET"],
        defaults["HEGEMONY_COMPOSE_IP_RANGE"],
        defaults["HEGEMONY_COMPOSE_GATEWAY"],
        defaults["HEGEMONY_DIND_IPV4"],
    )
    check(
        "defaults/v6",
        defaults["HEGEMONY_COMPOSE_SUBNET_V6"],
        defaults["HEGEMONY_COMPOSE_IP_RANGE_V6"],
        defaults["HEGEMONY_COMPOSE_GATEWAY_V6"],
        defaults["HEGEMONY_DIND_IPV6"],
    )

    # The env examples: any file that overrides the subnet must override the
    # whole set consistently. Dev documents the defaults in comments; prod
    # sets its own values live (see the next test).
    for path, prefix in (
        (DEV_ENV_EXAMPLE_PATH, "# "),
        (PROD_ENV_EXAMPLE_PATH, ""),
    ):
        text = path.read_text(encoding="utf-8")
        values = dict(re.findall(rf"^{prefix}(HEGEMONY_[A-Z0-9_]+)=([^\s#]+)$", text, flags=re.M))
        check(
            f"{path.name}/v4",
            values["HEGEMONY_COMPOSE_SUBNET"],
            values["HEGEMONY_COMPOSE_IP_RANGE"],
            values["HEGEMONY_COMPOSE_GATEWAY"],
            values["HEGEMONY_DIND_IPV4"],
        )
        check(
            f"{path.name}/v6",
            values["HEGEMONY_COMPOSE_SUBNET_V6"],
            values["HEGEMONY_COMPOSE_IP_RANGE_V6"],
            values["HEGEMONY_COMPOSE_GATEWAY_V6"],
            values["HEGEMONY_DIND_IPV6"],
        )


def test_dev_example_comments_carry_the_compose_defaults() -> None:
    """The dev example says its commented sandbox values are the compose defaults.

    That sentence is what lets an operator uncomment the block without
    changing anything, so every commented value the sandbox file also defaults
    must be that default; a different one silently moves dind's inner bridge.
    """
    raw = DIND_COMPOSE_PATH.read_text(encoding="utf-8")
    defaults = dict(re.findall(r"\$\{(HEGEMONY_[A-Z0-9_]+):-([^}]+)\}", raw))
    text = DEV_ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
    assert "The values below are the compose defaults" in text
    commented = dict(re.findall(r"^# (HEGEMONY_[A-Z0-9_]+)=([^\s#]+)$", text, flags=re.M))

    documented = {name: value for name, value in commented.items() if name in defaults}
    # If the block stopped being parsed, this test would check nothing.
    assert "HEGEMONY_DIND_FIXED_CIDR_V6" in documented, sorted(commented)
    assert documented == {name: defaults[name] for name in documented}


def test_prod_example_sets_its_own_network_live() -> None:
    """Prod must not land on the compose defaults, which are the dev stack's.

    Every stack now pins its default network through the sandbox file, so a
    prod stack left on the defaults collides with a dev stack on the same host
    ("Pool overlaps") and one of them cannot start.
    """
    raw = DIND_COMPOSE_PATH.read_text(encoding="utf-8")
    defaults = dict(re.findall(r"\$\{(HEGEMONY_[A-Z0-9_]+):-([^}]+)\}", raw))
    text = PROD_ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
    live = dict(re.findall(r"^(HEGEMONY_[A-Z0-9_]+)=([^\s#]+)$", text, flags=re.M))

    for name in ("HEGEMONY_COMPOSE_SUBNET", "HEGEMONY_COMPOSE_SUBNET_V6"):
        assert name in live, f"{name} must be a live line in {PROD_ENV_EXAMPLE_PATH.name}"
        prod_net = ipaddress.ip_network(live[name])
        dev_net = ipaddress.ip_network(defaults[name])
        assert not prod_net.overlaps(dev_net), f"{name}: {prod_net} overlaps {dev_net}"


def test_egress_nflog_sidecar_shape() -> None:
    """The per-destination denial pipeline's wiring must not drift.

    Everything here is load-bearing: the shared netns is what makes the
    nfnetlink bind see the DOCKER-USER samplers at all (nfnetlink_log groups
    are netns-scoped), NET_ADMIN is what the bind requires, and the group and
    file must reach the worker and the sidecar as the *same expression* — two
    values here would mean rules logging to a group nobody reads, which
    degrades silently by design and so would never fail loudly.
    """
    compose = yaml.safe_load(DIND_COMPOSE_PATH.read_text(encoding="utf-8"))
    sidecar = compose["services"]["egress-nflog"]

    assert sidecar["network_mode"] == "service:dind"
    assert sidecar["cap_add"] == ["NET_ADMIN"]
    assert sidecar["restart"] == "unless-stopped"
    assert sidecar["build"]["dockerfile"] == "deploy/compose/Dockerfile.egress-nflog"
    assert "egress-nflog:/var/log/hegemony-egress" in sidecar["volumes"]
    assert "egress-nflog" in compose["volumes"]

    group_expr = (
        "HEGEMONY_CONTAINER_EGRESS_NFLOG_GROUP=${HEGEMONY_CONTAINER_EGRESS_NFLOG_GROUP:-32}"
    )
    file_expr = (
        "HEGEMONY_CONTAINER_EGRESS_NFLOG_FILE="
        "${HEGEMONY_CONTAINER_EGRESS_NFLOG_FILE:-/var/log/hegemony-egress/nflog.json}"
    )
    worker = compose["services"]["worker"]
    for service in (sidecar, worker):
        assert group_expr in service["environment"]
        assert file_expr in service["environment"]

    # The worker only reads the stream; only the sidecar writes it.
    assert "egress-nflog:/var/log/hegemony-egress:ro" in worker["volumes"]

    # No listener means no detail but full enforcement; the sidecar must
    # never gate the stack the way dind-init does.
    assert "dind-init" not in (sidecar.get("depends_on") or {})


def test_egress_nflog_env_examples_document_the_settings() -> None:
    for path in (DEV_ENV_EXAMPLE_PATH, PROD_ENV_EXAMPLE_PATH):
        text = path.read_text(encoding="utf-8")
        assert "HEGEMONY_CONTAINER_EGRESS_NFLOG_GROUP" in text, path.name
        assert "HEGEMONY_CONTAINER_EGRESS_NFLOG_FILE" in text, path.name


def test_egress_nflog_image_is_published() -> None:
    """The prod path pulls this image from ghcr; the publish matrix must build it."""
    publish = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "docker-publish.yml").read_text(encoding="utf-8")
    )
    matrix = publish["jobs"]["build-and-push"]["strategy"]["matrix"]["include"]
    entries = {item["image"]: item for item in matrix}
    assert "egress-nflog" in entries
    assert entries["egress-nflog"]["dockerfile"] == "deploy/compose/Dockerfile.egress-nflog"
