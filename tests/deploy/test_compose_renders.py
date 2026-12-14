# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every stack the launchers build renders, the smallest ones included.

``docker-compose.dev.yml`` used to declare ``openbao`` with nothing but an
environment override. The openbao-internal overlay is what gives that service its
image, so the default dev stack merged cleanly, and every dev stack without the
overlay did not: ``SERVICES=core`` and with it every root ``db:*`` task, the
``NO_AUTH_SERVICES`` list behind ``dev:auth:disable``, and
scripts/objectstore-backup.sh all died with 'service "openbao" has neither an
image nor a build context'. Nothing noticed, because every check read the
default stack.

So the base files are held to a rule that needs no Docker: each declares every
service in full. Where the docker CLI is installed, the stacks are also rendered
for real with ``docker compose config``, which needs no daemon. The CI job that
runs this directory has the CLI; a machine without it skips those tests and says
why, and the static checks still run.

The override did not go away. It moved to docker-compose.openbao-internal-dev.yml,
which both launchers add right after the overlay in dev and in no other case, so
the OpenBao UI is still on in the default dev stack and never in production.
dc.sh adds it just the same after the overlay named through EXTRA_FILES, which
the Taskfile does not take.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.docs_gen.docs_map import iter_entries, load_docs_map, matches_any

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
DC_SH_PATH = COMPOSE_DIR / "dc.sh"
COMPOSE_TASKFILE_PATH = COMPOSE_DIR / "Taskfile.yml"
OPENBAO_FILE = "docker-compose.openbao-internal.yml"
DEV_UI_FILE = "docker-compose.openbao-internal-dev.yml"

_REQUIRED_VARIABLE_RE = re.compile(r"\$\{([A-Z0-9_]+):\?")
_ENV_LINE_RE = re.compile(r"([A-Z0-9_]+)=(.*)$")

# (ENV, SERVICES, whether the dev UI file belongs in the stack). An upper-case
# SERVICES value names one of the compose Taskfile's lists and is read from it;
# an empty one is each launcher's own default for ENV.
_STACKS = [
    ("dev", "", True),
    ("dev", "auth,openbao-internal", True),
    ("dev", "core", False),  # every root db:* task
    ("dev", "NO_AUTH_SERVICES", False),  # dev:auth:disable and dev:auth:status
    ("prod", "", False),
    ("prod", "core", False),
    ("prod", "auth,s3,otel,openbao-internal", False),
    ("prod", "auth,s3,registry", False),
    ("prod", "auth,s3,otel,logs", False),  # log shipping (docs/deployment/log-shipping.md)
    ("prod", "auth,logs", False),  # log shipping without the otel overlay
]


def _base_file(env: str) -> Path:
    return COMPOSE_DIR / f"docker-compose.{env}.yml"


def _taskfile() -> dict[str, Any]:
    return yaml.safe_load(COMPOSE_TASKFILE_PATH.read_text(encoding="utf-8"))


def _services_value(services: str) -> str:
    return _taskfile()["vars"][services] if services.isupper() else services


def _compose_files(argv: list[str]) -> list[str]:
    """The basenames of every ``-f``/``--file`` file in a compose argv, in order."""
    return [Path(argv[i + 1]).name for i, arg in enumerate(argv[:-1]) if arg in ("-f", "--file")]


def _dc_sh_argv(tmp_path: Path, env: str, services: str, extra_files: str = "") -> list[str]:
    """The compose argv dc.sh builds, captured by a stub ``docker`` first on PATH."""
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
        # Nothing inherited: BUILD=local or EXTRA_FILES in the caller's shell would
        # add files the launcher's defaults do not.
        env={
            "PATH": f"{stub_dir}{os.pathsep}/usr/bin:/bin",
            "ENV": env,
            "SERVICES": _services_value(services),
            "EXTRA_FILES": extra_files,
        },
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


def _taskfile_files(env: str, services: str) -> list[str]:
    """The files the compose Taskfile's ``_compose`` passes, base file first.

    ``OVERLAY_FLAGS`` is taken from the YAML and run as written with its template
    variables filled in. An empty SERVICES falls back to the Taskfile's default
    for ENV, which is what ``_compose``'s own SERVICES variable does.
    """
    taskfile = _taskfile()
    value = _services_value(services) or taskfile["vars"][f"{env.upper()}_DEFAULT_SERVICES"]
    script = taskfile["tasks"]["_compose"]["vars"]["OVERLAY_FLAGS"]["sh"]
    for name, filled in (("SERVICES", value), ("COMPOSE_DIR", str(COMPOSE_DIR)), ("ENV", env)):
        script = script.replace("{{." + name + "}}", filled)
    assert "{{" not in script, "OVERLAY_FLAGS grew a template variable this test does not fill"
    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0, result.stderr
    return [_base_file(env).name, *_compose_files(result.stdout.split())]


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_a_base_file_declares_every_service_in_full(env: str) -> None:
    """Each base-file service names an image or a build, so the file stands alone.

    A base file is rendered with no overlay at all (``SERVICES=core``). Settings
    for a service an overlay defines belong in a file the launchers apply with
    that overlay, the way docker-compose.openbao-internal-dev.yml carries the
    OpenBao UI; an entry here would declare the service in every stack.
    """
    document = yaml.safe_load(_base_file(env).read_text(encoding="utf-8"))
    incomplete = sorted(
        name
        for name, service in document["services"].items()
        if not (service or {}).get("image") and not (service or {}).get("build")
    )
    assert not incomplete, (
        f"{_base_file(env).name} declares {incomplete} with neither an image nor a build; "
        "compose refuses every stack that does not also load the file defining them"
    )


@pytest.mark.parametrize(("env", "services", "dev_ui"), _STACKS)
def test_both_launchers_add_the_dev_ui_file_only_to_a_dev_openbao_stack(
    tmp_path: Path, env: str, services: str, dev_ui: bool
) -> None:
    """dc.sh and the compose Taskfile build the same stack, dev UI file included.

    The file goes right after the overlay whose service it configures, and only in
    dev: production must never serve the UI, and without the overlay the file
    would declare ``openbao`` with no image, the failure it was moved out of
    docker-compose.dev.yml to fix.
    """
    files = _compose_files(_dc_sh_argv(tmp_path, env, services))

    assert files == _taskfile_files(env, services)
    if dev_ui:
        assert files.count(DEV_UI_FILE) == 1, files
        assert files[files.index(OPENBAO_FILE) + 1] == DEV_UI_FILE, files
    else:
        assert DEV_UI_FILE not in files, files


def test_contributing_spells_out_what_dc_sh_runs(tmp_path: Path) -> None:
    """CONTRIBUTING.md prints the compose command behind ``./dc.sh up -d``; it is dc.sh's.

    That command is what someone who calls compose themselves copies, so a file it
    leaves out is a file they run without: the dev UI file now, and the sandbox
    before that.
    """
    guide = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    block = re.search(r"```bash\n(docker compose -f docker-compose\.dev\.yml.*?)```", guide, re.S)
    assert block, "CONTRIBUTING.md no longer prints the dev stack's compose command"
    command = block.group(1).replace("\\\n", " ").split()

    assert _compose_files(command) == _compose_files(_dc_sh_argv(tmp_path, "dev", ""))


def _file_operands(argv: list[str]) -> list[str]:
    """The basenames of every compose file in an argv, joined spellings included.

    EXTRA_FILES reaches compose as the caller spelled it, and ``--file=FILE``,
    ``-f=FILE`` and ``-fFILE`` are one word each, which ``_compose_files`` does
    not read.
    """
    files: list[str] = []
    words = iter(argv)
    for word in words:
        if word in ("-f", "--file"):
            files.append(Path(next(words)).name)
        elif word.startswith(("--file=", "-f")):
            files.append(Path(word.removeprefix("--file=").removeprefix("-f").lstrip("=")).name)
    return files


# (ENV, SERVICES, EXTRA_FILES, the files dc.sh applies after the sandbox). The
# Taskfile has no EXTRA_FILES, so these are dc.sh's alone.
_EXTRA_FILES_STACKS = [
    # The spelling of dc.sh's own EXTRA_FILES example.
    ("dev", "core", f"-f ./{OPENBAO_FILE}", [OPENBAO_FILE, DEV_UI_FILE]),
    # The same file however it is spelled; the UI file still follows it at once.
    (
        "dev",
        "core",
        f"--file={COMPOSE_DIR / OPENBAO_FILE} -f ./docker-compose.otel.yml",
        [OPENBAO_FILE, DEV_UI_FILE, "docker-compose.otel.yml"],
    ),
    ("dev", "core", f"-f../compose/{OPENBAO_FILE}", [OPENBAO_FILE, DEV_UI_FILE]),
    # Production never gets it.
    ("prod", "core", f"-f ./{OPENBAO_FILE}", [OPENBAO_FILE]),
]

# The overlay applied twice, which compose refuses on its own account (the
# overlay's security_opt items would repeat), so these are held to the argv
# alone: whatever else is wrong with the stack, the UI file is not doubled.
_EXTRA_FILES_TWICE = [
    # Named twice in EXTRA_FILES.
    (
        "dev",
        "core",
        f"-f ./{OPENBAO_FILE} --file {OPENBAO_FILE}",
        [OPENBAO_FILE, DEV_UI_FILE, OPENBAO_FILE],
    ),
    # The default dev stack already has the overlay and its UI file, through SERVICES.
    ("dev", "", f"-f ./{OPENBAO_FILE}", [OPENBAO_FILE]),
]


@pytest.mark.parametrize(
    ("env", "services", "extra_files", "extra"), _EXTRA_FILES_STACKS + _EXTRA_FILES_TWICE
)
def test_dc_sh_adds_the_dev_ui_file_to_an_openbao_overlay_in_extra_files(
    tmp_path: Path, env: str, services: str, extra_files: str, extra: list[str]
) -> None:
    """The overlay named through EXTRA_FILES gets its dev UI file, as through SERVICES.

    Before the UI setting moved out of docker-compose.dev.yml, an operator who
    added the overlay this way got the UI with it. The file goes right after
    the overlay, only in dev, and only where the stack does not have it yet.
    """
    files = _file_operands(_dc_sh_argv(tmp_path, env, services, extra_files))

    assert files[files.index("docker-compose.dind.yml") + 1 :] == extra, files
    assert files.count(DEV_UI_FILE) == (1 if env == "dev" else 0), files


def test_the_openbao_page_is_held_to_the_dev_ui_file() -> None:
    """docs/features/openbao-internal.md says where the dev UI setting lives.

    So a change to that file must come with the page, which the docs
    freshness gate asks for only of the files docs/docs-map.yaml has the page
    watch.
    """
    watching = [
        entry
        for entry in iter_entries(load_docs_map())
        if "docs/features/openbao-internal.md" in entry.docs
    ]

    assert watching, "docs/docs-map.yaml no longer maps docs/features/openbao-internal.md"
    for name in (OPENBAO_FILE, DEV_UI_FILE):
        assert any(matches_any(f"deploy/compose/{name}", entry.watch) for entry in watching), name


def _cli_env() -> dict[str, str]:
    """Just enough environment for the docker CLI to find its compose plugin.

    Nothing else is inherited, because every shell variable outranks the env file
    in compose's interpolation.
    """
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/")}
    if "DOCKER_CONFIG" in os.environ:
        env["DOCKER_CONFIG"] = os.environ["DOCKER_CONFIG"]
    return env


@pytest.fixture(scope="module")
def docker() -> str:
    """The docker CLI, if it and a compose plugin that can render offline are installed."""
    docker = shutil.which("docker") or ""
    if not docker:
        pytest.skip("no docker CLI on PATH; the static checks in this module still ran")
    probe = subprocess.run(
        [docker, "compose", "config", "--help"],
        capture_output=True,
        text=True,
        check=False,
        env=_cli_env(),
    )
    if probe.returncode != 0:
        pytest.skip(f"docker compose is not available: {(probe.stderr or probe.stdout).strip()}")
    if "--no-env-resolution" not in probe.stdout:
        pytest.skip("this docker compose predates `config --no-env-resolution`")
    return docker


def _placeholders(env: str) -> dict[str, str]:
    """A value for each required variable the env example leaves empty.

    ``${VAR:?...}`` stops interpolation when VAR is empty, and the examples leave
    secrets and host-specific values empty on purpose. Passed through the process
    environment, which outranks ``--env-file``, so no env file is written anywhere.
    """
    required: set[str] = set()
    for path in COMPOSE_DIR.glob("docker-compose.*.yml"):
        required |= set(_REQUIRED_VARIABLE_RE.findall(path.read_text(encoding="utf-8")))
    example = (COMPOSE_DIR / f".env.{env}.example").read_text(encoding="utf-8")
    values = {
        match.group(1): match.group(2).split("#", 1)[0].strip()
        for line in example.splitlines()
        if (match := _ENV_LINE_RE.match(line))
    }
    return {name: "0" for name in sorted(required) if not values.get(name)}


def _render(
    docker: str, argv: list[str], env: str, project_dir: Path, log_driver: str = ""
) -> dict[str, Any]:
    """``docker compose config`` for a launcher's argv, read against the env example.

    ``--no-env-resolution`` leaves the contents of each service's ``env_file:``
    unread, and interpolation reads the example through ``--env-file``. Compose
    before v5 still requires the file itself to exist, though, and the
    ``.env.<env>`` the base files name is never committed, so a CI checkout has
    none (CI's runner ships compose v2). The render therefore runs with a
    temporary ``--project-directory``, which is where compose resolves relative
    paths inside the files, holding an empty one; the ``-f`` paths stay relative
    to the compose directory, and nothing is written to the worktree.
    """
    args = list(argv)
    assert args[0] == "compose", args
    args[args.index("--env-file") + 1] = str(COMPOSE_DIR / f".env.{env}.example")
    (project_dir / f".env.{env}").touch()
    # Each service's `extends` names ./logging/, which compose opens from the
    # project directory too; the launchers' project directory has it.
    if not (project_dir / "logging").exists():
        (project_dir / "logging").symlink_to(COMPOSE_DIR / "logging")
    args[1:1] = ["--project-directory", str(project_dir)]
    result = subprocess.run(
        [docker, *args, "--format", "json", "--no-env-resolution"],
        cwd=COMPOSE_DIR,
        capture_output=True,
        text=True,
        check=False,
        env={
            **_cli_env(),
            **_placeholders(env),
            **({"HEGEMONY_LOG_DRIVER": log_driver} if log_driver else {}),
        },
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_a_base_file_renders_on_its_own(docker: str, tmp_path: Path, env: str) -> None:
    """Compose accepts the base file with no overlay, not just the default stack."""
    argv = ["compose", "-f", f"./{_base_file(env).name}", "--env-file", "", "config"]

    assert _render(docker, argv, env, tmp_path)["services"]


@pytest.mark.parametrize(("env", "services", "dev_ui"), _STACKS)
def test_every_launcher_stack_renders_with_the_ui_only_in_dev(
    docker: str, tmp_path: Path, env: str, services: str, dev_ui: bool
) -> None:
    """The stacks operators actually get render, and BAO_UI is true only in dev.

    dc.sh's argv is rendered; the test above holds the Taskfile to the same files.
    A stack without the overlay has no ``openbao`` at all, and a production one
    with it serves no UI.
    """
    argv = _dc_sh_argv(tmp_path, env, services)
    rendered = _render(docker, argv, env, tmp_path)
    openbao = rendered["services"].get("openbao")

    if OPENBAO_FILE not in _compose_files(argv):
        assert openbao is None, f"openbao is declared without its overlay: {openbao}"
    elif dev_ui:
        assert openbao["environment"].get("BAO_UI") == "true", openbao["environment"]
    else:
        assert "BAO_UI" not in openbao["environment"], openbao["environment"]


@pytest.mark.parametrize(("env", "services", "dev_ui"), _STACKS)
def test_every_launcher_stack_loads_the_env_file_only_where_it_is_read(
    docker: str, tmp_path: Path, env: str, services: str, dev_ui: bool
) -> None:
    """After the overlays merge, the env file reaches the services that run
    Hegemony's Python code, plus the dev UI server; every other service gets
    only what it names. The production UI's settings come from the example
    through ``--env-file``, as an operator's do from theirs."""
    rendered = _render(docker, _dc_sh_argv(tmp_path, env, services), env, tmp_path)["services"]
    loaders = {name for name, service in rendered.items() if service.get("env_file")}

    allowed = {"api", "worker", "scheduler", "migrate"} | ({"ui"} if env == "dev" else set())
    assert {"api", "worker", "scheduler"} <= loaders <= allowed, loaders
    if env == "prod":
        environment = dict(rendered["ui"]["environment"])
        # The registry overlay blanks its signing key for the UI service, for
        # the dev server's sake; here that is an empty value and nothing more.
        registry_token_key = environment.pop("HEGEMONY_REGISTRY_TOKEN_KEY", "")
        assert registry_token_key == ""
        assert set(environment) == {
            "HEGEMONY_KEYCLOAK_PUBLIC_ISSUER",
            "HEGEMONY_KEYCLOAK_ISSUER",
            "HEGEMONY_UI_CSP_ENFORCE",
            "HEGEMONY_UI_HSTS_MAX_AGE",
        }
        example = (COMPOSE_DIR / ".env.prod.example").read_text(encoding="utf-8")
        issuer = re.search(r"^HEGEMONY_KEYCLOAK_PUBLIC_ISSUER=(.*)$", example, re.MULTILINE)
        assert issuer, "the example no longer sets HEGEMONY_KEYCLOAK_PUBLIC_ISSUER"
        assert environment["HEGEMONY_KEYCLOAK_PUBLIC_ISSUER"] == issuer.group(1).strip()


def test_the_registry_stack_renders_zot_on_bearer_tokens(docker: str, tmp_path: Path) -> None:
    """After interpolation, zot's inline configuration parses, names the API's token
    endpoint and the key file the API writes, and the two share that volume."""
    argv = _dc_sh_argv(tmp_path, "prod", "auth,s3,registry")
    rendered = _render(docker, argv, "prod", tmp_path)
    registry = rendered["services"]["registry"]
    zot = json.loads(rendered["configs"]["registry_zot_config"]["content"])

    assert "ports" not in registry
    assert registry["networks"]["default"]["aliases"] == ["registry.hegemony.internal"]
    assert zot["http"]["port"] == "80"
    assert zot["http"]["compat"] == ["docker2s2"]
    assert zot["http"]["auth"] == {
        "bearer": {
            "realm": "http://api:8000/registry/token",
            "service": "hegemony-registry",
            "cert": "/etc/zot/token/public.pem",
        }
    }
    # The object store the overlay's default names is on the compose network,
    # as is zot.
    assert zot["storage"]["storageDriver"]["regionendpoint"] == "http://objectstore:9000"
    assert "default" in rendered["services"]["objectstore"]["networks"]
    # The public key: written by the API into the volume, read by zot from it.
    api = rendered["services"]["api"]
    assert api["environment"]["HEGEMONY_REGISTRY_TOKEN_PUBLIC_KEY_PATH"] == (
        "/var/lib/hegemony/registry-token/public.pem"
    )
    api_mounts = {v["source"]: v for v in api["volumes"] if v.get("type") == "volume"}
    assert api_mounts["registry-token-key"]["target"] == "/var/lib/hegemony/registry-token"
    zot_mounts = {v["source"]: v for v in registry["volumes"] if v.get("type") == "volume"}
    assert zot_mounts["registry-token-key"]["target"] == "/etc/zot/token"
    assert zot_mounts["registry-token-key"].get("read_only") is True
    assert "registry-proxy" not in rendered["services"]
    # The signing key reaches the api alone: every other service that reads the
    # shared env file gets it overridden with an empty value.
    for name, service in rendered["services"].items():
        if name != "api" and service.get("env_file"):
            assert service["environment"].get("HEGEMONY_REGISTRY_TOKEN_KEY") == "", name


@pytest.mark.parametrize(
    ("env", "services", "extra_files"),
    [(env, services, extra_files) for env, services, extra_files, _ in _EXTRA_FILES_STACKS],
)
def test_an_openbao_overlay_in_extra_files_renders_with_the_ui_only_in_dev(
    docker: str, tmp_path: Path, env: str, services: str, extra_files: str
) -> None:
    """Compose takes each spelling, and the UI is on in dev and off in production."""
    argv = _dc_sh_argv(tmp_path, env, services, extra_files)
    environment = _render(docker, argv, env, tmp_path)["services"]["openbao"]["environment"]

    if env == "dev":
        assert environment.get("BAO_UI") == "true", environment
    else:
        assert "BAO_UI" not in environment, environment


@pytest.mark.parametrize(("env", "services", "dev_ui"), _STACKS)
def test_every_launcher_stack_logs_where_its_overlays_say(
    docker: str, tmp_path: Path, env: str, services: str, dev_ui: bool
) -> None:
    """Every container rotates its local log, and only a stack with the logs
    overlay sends it to log-shipper. log-shipper, otel-collector and openbao-token keep
    json-file either way (tests/deploy/test_container_logging.py says why).

    The driver is the one dc.sh exports for the stack.
    """
    argv = _dc_sh_argv(tmp_path, env, services)
    driver = "fluentd" if "docker-compose.logs.yml" in _compose_files(argv) else "json-file"
    rendered = _render(docker, argv, env, tmp_path, log_driver=driver)["services"]
    for name, service in rendered.items():
        expected = (
            "json-file" if name in {"log-shipper", "otel-collector", "openbao-token"} else driver
        )
        logging = service.get("logging") or {}
        assert logging.get("driver") == expected, f"{name}: {logging}"
        options = logging.get("options") or {}
        assert options.get("labels") == "com.docker.compose.service,com.docker.compose.project"
        assert options.get("max-size") or options.get("cache-max-size"), f"{name} never rotates"
