# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The per-step Docker configuration built from the organization's registry credentials.

The worker fetches secret references from the internal API, resolves them in
the run's organization, writes a private ``config.json`` for the container
runner, registers the values for redaction, and never fails the step over a
credential it could not resolve.
"""

from __future__ import annotations

import base64
import json
import os
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest

from apps.worker.secret_registry import bind_step_secrets, current_step_secrets, reset_step_secrets
from apps.worker.step_handlers import docker_config
from packages.core.settings import get_settings

_ROWS = [
    {
        "host": "ghcr.io",
        "username": "robot",
        "password_ref": "{{ secret('vault://orgs/acme/secrets/ghcr/token') }}",
    },
    {
        "host": "docker.io",
        "username": "hubuser",
        "password_ref": "{{ secret('vault://orgs/acme/secrets/hub/token') }}",
    },
]


_REGISTRY_HANDLE = "11111111-2222-3333-4444-555555555555"
_REGISTRY_GRANT: dict[str, Any] = {
    "provider": "platform.registry",
    "handle": _REGISTRY_HANDLE,
    "logins": [
        {
            "registry": "registry.hegemony.internal",
            "username": "hegemony-run",
            "password": "hgm_run_registry_token_value",
        }
    ],
    "image_cache": {
        "registry": "registry.hegemony.internal",
        "api_url": "http://registry.hegemony.internal/",
        "namespace": "orgs/acme",
        "read_namespaces": ["orgs/shared", "global"],
    },
    "image_build": None,
}
_BUILD_TARGET = {"registry": "registry.hegemony.internal", "namespace": "orgs/acme", "push": True}


class _Api:
    """Answers the internal registry-credentials and step-access routes; records the calls."""

    def __init__(self, rows: list[dict[str, Any]] | None = None, status: int = 200) -> None:
        self.rows = _ROWS if rows is None else rows
        self.status = status
        # What the step-access route answers: the platform registry's grant
        # (with its build target for a building step), unless replaced.
        self.access: dict[str, Any] | None = None
        self.access_status = 200
        self.access_requests: list[dict[str, Any]] = []
        self.revoked: list[tuple[str, str]] = []
        self.paths: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path.endswith("/step-access") and request.method == "POST":
            body = json.loads(request.content or b"{}")
            self.access_requests.append(body)
            answer = self.access
            if answer is None:
                grant = dict(_REGISTRY_GRANT)
                if body.get("builds_images"):
                    grant["image_build"] = _BUILD_TARGET
                answer = {"grants": [grant], "problems": []}
            return httpx.Response(self.access_status, json=answer)
        if "/step-access/" in request.url.path and request.method == "DELETE":
            provider = request.url.path.rsplit("/", 1)[-1]
            self.revoked.append((provider, request.url.params["handle"]))
            return httpx.Response(204)
        return httpx.Response(self.status, json=self.rows)


@pytest.fixture
def api(monkeypatch) -> _Api:
    api = _Api()
    real_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(api.handler), **kwargs)

    monkeypatch.setattr(docker_config.httpx, "AsyncClient", client)
    monkeypatch.setattr(get_settings(), "api_base_url", "http://api:8000")
    return api


@pytest.fixture
def resolver(monkeypatch) -> dict[str, str]:
    """Resolve references from a table; a missing entry raises like a bad backend."""
    table = {
        "{{ secret('vault://orgs/acme/secrets/ghcr/token') }}": "ghp_secret_token_value",
        "{{ secret('vault://orgs/acme/secrets/hub/token') }}": "hub_secret_token_value",
    }

    async def resolve(value: str, *, source: str = "") -> str | None:
        if value not in table:
            raise RuntimeError("backend refused")
        return table[value]

    import apps.worker.template_resolver as template_resolver

    monkeypatch.setattr(template_resolver, "resolve_template_ref", resolve)
    return table


def _read_config(path: str) -> dict[str, Any]:
    with open(os.path.join(path, "config.json"), encoding="utf-8") as handle:
        return json.load(handle)


@pytest.mark.asyncio
async def test_config_holds_every_host_and_docker_hub_under_its_legacy_key(api, resolver):
    secrets = bind_step_secrets()
    try:
        prepared = await docker_config.prepare_step_docker_config("run-1")
        assert prepared is not None and prepared.path is not None
        path = prepared.path
        try:
            document = _read_config(path)
            assert set(document["auths"]) == {"ghcr.io", "https://index.docker.io/v1/"}
            ghcr = base64.b64decode(document["auths"]["ghcr.io"]["auth"]).decode()
            assert ghcr == "robot:ghp_secret_token_value"
            hub = base64.b64decode(document["auths"]["https://index.docker.io/v1/"]["auth"])
            assert hub.decode() == "hubuser:hub_secret_token_value"
            # Only this process may read the login material.
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o700
            assert stat.S_IMODE(os.stat(os.path.join(path, "config.json")).st_mode) == 0o600
            # Both leak forms are redacted: the value and the base64 user:password.
            registered = current_step_secrets() or set()
            assert "ghp_secret_token_value" in registered
            assert document["auths"]["ghcr.io"]["auth"] in registered
        finally:
            docker_config.remove_step_docker_config(path)
        assert not os.path.exists(path)
    finally:
        reset_step_secrets(secrets)
    assert api.paths == ["/internal/runs/run-1/registry-credentials"]


@pytest.mark.asyncio
async def test_no_credentials_means_no_directory(api, resolver):
    api.rows = []
    assert await docker_config.prepare_step_docker_config("run-1") is None


@pytest.mark.asyncio
async def test_an_unresolvable_reference_skips_only_its_host(api, resolver):
    api.rows = [
        *_ROWS,
        {
            "host": "registry.example.com:5000",
            "username": "x",
            "password_ref": "{{ secret('vault://orgs/acme/secrets/missing/token') }}",
        },
    ]
    messages: list[str] = []

    async def emit(message: str, **_: Any) -> bool:
        messages.append(message)
        return True

    secrets = bind_step_secrets()
    try:
        prepared = await docker_config.prepare_step_docker_config("run-1", emit=emit)
        assert prepared is not None and prepared.path is not None
        path = prepared.path
        try:
            assert set(_read_config(path)["auths"]) == {"ghcr.io", "https://index.docker.io/v1/"}
        finally:
            docker_config.remove_step_docker_config(path)
    finally:
        reset_step_secrets(secrets)
    assert [
        m for m in messages if m.startswith("Registry credential for registry.example.com:5000")
    ]


@pytest.mark.asyncio
async def test_an_api_failure_leaves_pulls_anonymous(api, resolver):
    api.status = 500
    messages: list[str] = []

    async def emit(message: str, **_: Any) -> bool:
        messages.append(message)
        return True

    assert await docker_config.prepare_step_docker_config("run-1", emit=emit) is None
    assert messages and "without a login" in messages[0]


def test_removing_nothing_is_fine():
    docker_config.remove_step_docker_config(None)
    docker_config.remove_step_docker_config("/nonexistent/hegemony-docker-config-xyz")


def test_contextvar_round_trip():
    assert docker_config.current_step_docker_config_dir() == ""
    token = docker_config.set_step_docker_config_dir("/tmp/x")
    try:
        assert docker_config.current_step_docker_config_dir() == "/tmp/x"
    finally:
        docker_config.reset_step_docker_config_dir(token)
    assert docker_config.current_step_docker_config_dir() == ""


@pytest.mark.asyncio
async def test_a_failed_local_write_leaves_pulls_anonymous(api, resolver, monkeypatch, tmp_path):
    """A full or read-only temp filesystem degrades to anonymous pulls, never a failed step."""
    messages: list[str] = []

    async def emit(message: str, **_: Any) -> bool:
        messages.append(message)
        return True

    created: list[str] = []
    real_mkdtemp = docker_config.tempfile.mkdtemp

    def mkdtemp(*args: Any, **kwargs: Any) -> str:
        path = real_mkdtemp(*args, **kwargs)
        created.append(path)
        return path

    real_open = os.open

    def failing_open(path: Any, *args: Any, **kwargs: Any) -> int:
        # Only the credential file fails; directory handling (and the cleanup
        # that follows) still works, as on a filesystem that just filled up.
        if str(path).endswith("config.json"):
            raise OSError(28, "No space left on device")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(docker_config.tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(docker_config.os, "open", failing_open)

    secrets = bind_step_secrets()
    try:
        prepared = await docker_config.prepare_step_docker_config("run-1", emit=emit)
    finally:
        reset_step_secrets(secrets)
    assert prepared is None
    assert created and not any(Path(p).exists() for p in created)
    assert [m for m in messages if m.startswith("Registry credentials could not be written")]


# ── The step's access ────────────────────────────────────────────────────────


async def _collect(messages: list[str]):
    async def emit(message: str, **_: Any) -> bool:
        messages.append(message)
        return True

    return emit


@pytest.mark.asyncio
async def test_no_step_id_means_no_access_is_asked_for(api, resolver):
    secrets = bind_step_secrets()
    try:
        prepared = await docker_config.prepare_step_docker_config("run-1")
        assert prepared is not None and prepared.grants == ()
        docker_config.remove_step_docker_config(prepared.path)
    finally:
        reset_step_secrets(secrets)
    assert api.access_requests == []


@pytest.mark.asyncio
async def test_a_grant_joins_the_config_and_the_redaction_registry(api, resolver):
    secrets = bind_step_secrets()
    try:
        prepared = await docker_config.prepare_step_docker_config(
            "run-1", step_id="s1", ttl_seconds=900
        )
        assert prepared is not None and prepared.path is not None
        assert prepared.grants == (docker_config.StepGrant("platform.registry", _REGISTRY_HANDLE),)
        assert prepared.image_cache == docker_config.ImageCacheGrant(
            registry="registry.hegemony.internal",
            api_url="http://registry.hegemony.internal",
            namespace="orgs/acme",
            read_namespaces=("orgs/shared", "global"),
        )
        assert prepared.image_build is None and prepared.access_failed is False
        try:
            auths = _read_config(prepared.path)["auths"]
            assert set(auths) == {
                "ghcr.io",
                "https://index.docker.io/v1/",
                "registry.hegemony.internal",
            }
            login = base64.b64decode(auths["registry.hegemony.internal"]["auth"]).decode()
            assert login == "hegemony-run:hgm_run_registry_token_value"
            registered = current_step_secrets() or set()
            assert "hgm_run_registry_token_value" in registered
            assert auths["registry.hegemony.internal"]["auth"] in registered
        finally:
            await docker_config.end_step_docker_config(prepared, run_id="run-1")
        assert not os.path.exists(prepared.path)
    finally:
        reset_step_secrets(secrets)
    assert api.access_requests == [{"step_id": "s1", "ttl_seconds": 900, "builds_images": False}]
    assert api.revoked == [("platform.registry", _REGISTRY_HANDLE)]


@pytest.mark.asyncio
async def test_every_providers_logins_are_written_and_every_grant_revoked(api, resolver):
    extension_grant = {
        "provider": "mirror",
        "handle": "m-1",
        "logins": [{"registry": "Mirror.Example", "username": "step", "password": "m1rror"}],
        "image_cache": {
            "registry": "mirror.example",
            "api_url": "http://mirror",
            "namespace": "acme",
            "read_namespaces": [],
        },
        "image_build": None,
    }
    api.access = {"grants": [_REGISTRY_GRANT, extension_grant], "problems": []}
    api.rows = []
    secrets = bind_step_secrets()
    try:
        prepared = await docker_config.prepare_step_docker_config("run-1", step_id="s1")
        assert prepared is not None and prepared.path is not None
        # The first image cache granted is the one the runner gets.
        assert prepared.image_cache is not None
        assert prepared.image_cache.registry == "registry.hegemony.internal"
        try:
            assert set(_read_config(prepared.path)["auths"]) == {
                "registry.hegemony.internal",
                "mirror.example",
            }
        finally:
            await docker_config.end_step_docker_config(prepared, run_id="run-1")
    finally:
        reset_step_secrets(secrets)
    assert api.revoked == [
        ("platform.registry", _REGISTRY_HANDLE),
        ("mirror", "m-1"),
    ]


def _mirror_grant(provider: str, password: str, *, namespace: str, cache: bool, build: bool):
    """A grant for mirror.example, as an extension answers it."""
    return {
        "provider": provider,
        "handle": f"{provider}-1",
        "logins": [{"registry": "mirror.example", "username": provider, "password": password}],
        "image_cache": (
            {
                "registry": "mirror.example",
                "api_url": "http://mirror",
                "namespace": namespace,
                "read_namespaces": [],
            }
            if cache
            else None
        ),
        "image_build": (
            {"registry": "mirror.example", "namespace": namespace, "push": True} if build else None
        ),
    }


@pytest.mark.asyncio
async def test_one_provider_speaks_for_a_registry_host(api, resolver):
    """Two providers on one host: the first one's login goes with the first one's target.

    The API answers in extension id order; a later grant for a host an
    earlier one named is left out there, login and target alike, and the
    step's log says so.
    """
    api.access = {
        "grants": [
            _mirror_grant("alpha", "alpha-token", namespace="orgs/acme", cache=True, build=True),
            _mirror_grant("zeta", "zeta-token", namespace="zeta/acme", cache=True, build=True),
        ],
        "problems": [],
    }
    api.rows = []
    messages: list[str] = []
    secrets = bind_step_secrets()
    try:
        prepared = await docker_config.prepare_step_docker_config(
            "run-1", step_id="s1", build=True, emit=await _collect(messages)
        )
        assert prepared is not None and prepared.path is not None
        try:
            auth = _read_config(prepared.path)["auths"]["mirror.example"]["auth"]
            assert base64.b64decode(auth).decode() == "alpha:alpha-token"
            assert prepared.image_build == docker_config.ImageBuildGrant(
                registry="mirror.example", namespace="orgs/acme", push=True
            )
            assert prepared.image_cache is not None
            assert prepared.image_cache.namespace == "orgs/acme"
            assert prepared.access_failed is False
            # The left-out token is still the step's secret, redacted like the rest.
            assert "zeta-token" in (current_step_secrets() or set())
        finally:
            await docker_config.end_step_docker_config(prepared, run_id="run-1")
    finally:
        reset_step_secrets(secrets)
    assert messages == [
        "zeta also grants access to mirror.example, which alpha already does; "
        "the step uses alpha's access there"
    ]
    # Both grants are still handed back.
    assert api.revoked == [("alpha", "alpha-1"), ("zeta", "zeta-1")]


@pytest.mark.asyncio
async def test_a_later_target_on_a_claimed_host_is_left_out(api, resolver):
    """The first provider only logs in there; the second's cache and target would
    pair with the first one's login, so they are left out, and a building step
    is told its access is missing rather than building where it cannot push."""
    api.access = {
        "grants": [
            _mirror_grant("alpha", "alpha-token", namespace="orgs/acme", cache=False, build=False),
            _mirror_grant("zeta", "zeta-token", namespace="zeta/acme", cache=True, build=True),
        ],
        "problems": [],
    }
    api.rows = []
    secrets = bind_step_secrets()
    try:
        prepared = await docker_config.prepare_step_docker_config("run-1", step_id="s1", build=True)
        assert prepared is not None and prepared.path is not None
        try:
            auth = _read_config(prepared.path)["auths"]["mirror.example"]["auth"]
            assert base64.b64decode(auth).decode() == "alpha:alpha-token"
            assert prepared.image_cache is None and prepared.image_build is None
            assert prepared.access_failed is True
        finally:
            await docker_config.end_step_docker_config(prepared, run_id="run-1")
    finally:
        reset_step_secrets(secrets)


@pytest.mark.asyncio
async def test_a_grant_alone_is_enough_for_a_directory(api, resolver):
    api.rows = []
    secrets = bind_step_secrets()
    try:
        prepared = await docker_config.prepare_step_docker_config("run-1", step_id="s1")
        assert prepared is not None and prepared.path is not None and prepared.grants
        try:
            assert set(_read_config(prepared.path)["auths"]) == {"registry.hegemony.internal"}
        finally:
            await docker_config.end_step_docker_config(prepared, run_id="run-1")
    finally:
        reset_step_secrets(secrets)


@pytest.mark.asyncio
async def test_nothing_granted_and_nothing_wrong_means_nothing_to_write(api, resolver):
    api.access = {"grants": [], "problems": []}
    api.rows = []
    assert await docker_config.prepare_step_docker_config("run-1", step_id="s1") is None


@pytest.mark.asyncio
async def test_access_that_cannot_be_fetched_leaves_the_step_without_it(api, resolver):
    api.access_status = 500
    messages: list[str] = []
    secrets = bind_step_secrets()
    try:
        prepared = await docker_config.prepare_step_docker_config(
            "run-1", step_id="s1", emit=await _collect(messages)
        )
        assert prepared is not None and prepared.grants == () and prepared.image_cache is None
        assert prepared.access_failed is True
        assert prepared.path is not None
        try:
            # The organization's own logins are still written.
            assert set(_read_config(prepared.path)["auths"]) == {
                "ghcr.io",
                "https://index.docker.io/v1/",
            }
        finally:
            await docker_config.end_step_docker_config(prepared, run_id="run-1")
    finally:
        reset_step_secrets(secrets)
    [message] = [m for m in messages if m.startswith("The step's access could not be fetched")]
    assert "pulled from their own registries without caching" in message
    assert api.revoked == []


@pytest.mark.asyncio
async def test_a_provider_problem_is_told_and_marks_access_missing(api, resolver):
    api.access = {
        "grants": [],
        "problems": [
            {
                "provider": "platform.registry",
                "message": "The platform registry could not grant access (OperationalError)",
            }
        ],
    }
    api.rows = []
    messages: list[str] = []
    prepared = await docker_config.prepare_step_docker_config(
        "run-1", step_id="s1", emit=await _collect(messages), build=True
    )
    assert prepared is not None and prepared.access_failed is True and prepared.path is None
    assert messages == [
        "The platform registry could not grant access (OperationalError); "
        "this step cannot push the image it builds"
    ]


@pytest.mark.asyncio
async def test_an_unreadable_grant_is_skipped_and_marks_access_missing(api, resolver):
    api.access = {"grants": [{"provider": "mirror"}, _REGISTRY_GRANT], "problems": []}
    api.rows = []
    messages: list[str] = []
    secrets = bind_step_secrets()
    try:
        prepared = await docker_config.prepare_step_docker_config(
            "run-1", step_id="s1", emit=await _collect(messages)
        )
        assert prepared is not None and prepared.access_failed is True
        assert [grant.provider for grant in prepared.grants] == ["platform.registry"]
        await docker_config.end_step_docker_config(prepared, run_id="run-1")
    finally:
        reset_step_secrets(secrets)
    assert [m for m in messages if m.startswith("A grant of the step's access could not be read")]


@pytest.mark.asyncio
async def test_a_failed_revoke_never_raises(api, resolver, monkeypatch):
    secrets = bind_step_secrets()
    try:
        prepared = await docker_config.prepare_step_docker_config("run-1", step_id="s1")
        assert prepared is not None and prepared.path is not None

        def exploding_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("api gone")

        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            docker_config.httpx,
            "AsyncClient",
            lambda **kw: real_client(transport=httpx.MockTransport(exploding_handler), **kw),
        )
        await docker_config.end_step_docker_config(prepared, run_id="run-1")
        assert not os.path.exists(prepared.path)
    finally:
        reset_step_secrets(secrets)


@pytest.mark.asyncio
async def test_a_failed_local_write_hands_the_grants_back(api, resolver, monkeypatch):
    real_open = os.open

    def failing_open(path: Any, *args: Any, **kwargs: Any) -> int:
        if str(path).endswith("config.json"):
            raise OSError(28, "No space left on device")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(docker_config.os, "open", failing_open)
    secrets = bind_step_secrets()
    try:
        prepared = await docker_config.prepare_step_docker_config("run-1", step_id="s1")
    finally:
        reset_step_secrets(secrets)
    # Without the file the logins are useless: the access counts as missing.
    assert prepared is not None and prepared.path is None and prepared.access_failed
    assert prepared.grants == ()
    assert api.revoked == [("platform.registry", _REGISTRY_HANDLE)]


@pytest.mark.asyncio
async def test_a_building_step_asks_for_a_build_target(api, resolver):
    secrets = bind_step_secrets()
    try:
        prepared = await docker_config.prepare_step_docker_config(
            "run-1", step_id="s1", ttl_seconds=900, build=True
        )
        assert prepared is not None
        assert prepared.image_build == docker_config.ImageBuildGrant(
            registry="registry.hegemony.internal", namespace="orgs/acme", push=True
        )
        await docker_config.end_step_docker_config(prepared, run_id="run-1")
    finally:
        reset_step_secrets(secrets)
    assert api.access_requests == [{"step_id": "s1", "ttl_seconds": 900, "builds_images": True}]


@pytest.mark.asyncio
async def test_a_build_target_counts_only_for_a_building_step(api, resolver):
    """A target the API sent for a step that builds nothing is ignored."""
    api.access = {"grants": [{**_REGISTRY_GRANT, "image_build": _BUILD_TARGET}], "problems": []}
    secrets = bind_step_secrets()
    try:
        plain = await docker_config.prepare_step_docker_config("run-1", step_id="s2")
        assert plain is not None and plain.image_build is None
        await docker_config.end_step_docker_config(plain, run_id="run-1")
    finally:
        reset_step_secrets(secrets)


def test_the_build_network_binding_defaults_to_none():
    assert docker_config.current_step_build_network() == "none"
    token = docker_config.set_step_build_network("default")
    try:
        assert docker_config.current_step_build_network() == "default"
    finally:
        docker_config.reset_step_build_network(token)
    assert docker_config.current_step_build_network() == "none"


_CACHE = docker_config.ImageCacheGrant(
    registry="registry.hegemony.internal",
    api_url="http://registry.hegemony.internal",
    namespace="orgs/acme",
    read_namespaces=("global",),
)
_TARGET = docker_config.ImageBuildGrant(
    registry="registry.hegemony.internal", namespace="orgs/acme", push=True
)


def _access(**fields: Any) -> docker_config.StepDockerConfig:
    return docker_config.StepDockerConfig(path=None, **fields)


def test_the_step_access_binding_round_trips():
    assert docker_config.current_step_image_cache() is None
    assert docker_config.current_step_image_build() is None
    assert docker_config.current_step_access_failed() is False
    token = docker_config.set_step_access(
        _access(image_cache=_CACHE, image_build=_TARGET, access_failed=True)
    )
    try:
        assert docker_config.current_step_image_cache() is _CACHE
        assert docker_config.current_step_image_build() is _TARGET
        assert docker_config.current_step_access_failed() is True
    finally:
        docker_config.reset_step_access(token)
    assert docker_config.current_step_image_cache() is None


@pytest.mark.asyncio
async def test_ending_nothing_is_fine():
    await docker_config.end_step_docker_config(None)


# ── The runtime handed to the container plugin ───────────────────────────────


def _runtime_settings(**overrides: Any) -> Any:
    from types import SimpleNamespace

    base = dict(
        docker_bin="docker",
        shared_workspaces_enabled=False,
        shared_workspace_root="/data/shared",
        shared_workspace_volume="",
        container_docker_host="tcp://dind:2375",
        run_artifact_max_file_size_bytes=52_428_800,
        registry_host="registry.hegemony.internal",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_the_runtime_carries_the_image_cache_when_the_sdk_knows_the_field(
    monkeypatch, mark_sandbox_attested
) -> None:
    """A granted image cache becomes the plugin's ImageCache, on an SDK that has the field."""
    import dataclasses

    import hegemony_step_sdk
    from apps.worker import handler_registry
    from apps.worker.step_handlers.services import WorkerHandlerServices

    mark_sandbox_attested("tcp://dind:2375")
    monkeypatch.setattr("packages.core.settings.get_settings", _runtime_settings)

    @dataclasses.dataclass(frozen=True)
    class FakeImageCache:
        registry: str
        api_url: str
        namespace: str
        read_namespaces: tuple[str, ...] = ()

    @dataclasses.dataclass(frozen=True)
    class NewerRuntime(handler_registry.ContainerRuntime):
        image_cache: FakeImageCache | None = None

    monkeypatch.setattr(handler_registry, "ContainerRuntime", NewerRuntime)
    monkeypatch.setattr(hegemony_step_sdk, "ImageCache", FakeImageCache, raising=False)

    token = docker_config.set_step_access(_access(image_cache=_CACHE))
    try:
        runtime = WorkerHandlerServices().container_runtime()
    finally:
        docker_config.reset_step_access(token)
    # Read by name: the SDK the pins name may predate the field.
    assert getattr(runtime, "image_cache", None) == FakeImageCache(
        registry="registry.hegemony.internal",
        api_url="http://registry.hegemony.internal",
        namespace="orgs/acme",
        read_namespaces=("global",),
    )

    # Nothing granted: the field stays at its default.
    runtime = WorkerHandlerServices().container_runtime()
    assert getattr(runtime, "image_cache", "unset") is None


def test_a_build_target_becomes_the_runtimes_image_build(
    monkeypatch, mark_sandbox_attested
) -> None:
    """A granted build target serves the push target and the bound network.

    The SDK here predates ``push`` and ``external_push``: it gets the fields it
    knows, so it pushes to the platform registry as before.
    """
    import dataclasses

    import hegemony_step_sdk
    from apps.worker import handler_registry
    from apps.worker.step_handlers.services import WorkerHandlerServices

    mark_sandbox_attested("tcp://dind:2375")
    monkeypatch.setattr("packages.core.settings.get_settings", _runtime_settings)

    @dataclasses.dataclass(frozen=True)
    class FakeImageBuild:
        registry: str
        namespace: str
        network: str = "none"

    @dataclasses.dataclass(frozen=True)
    class NewerRuntime(handler_registry.ContainerRuntime):
        image_build: FakeImageBuild | None = None

    monkeypatch.setattr(handler_registry, "ContainerRuntime", NewerRuntime)
    monkeypatch.setattr(hegemony_step_sdk, "ImageBuild", FakeImageBuild, raising=False)

    def runtime_for(config: docker_config.StepDockerConfig | None, network: str | None) -> Any:
        access_token = docker_config.set_step_access(config)
        network_token = docker_config.set_step_build_network(network) if network else None
        try:
            return WorkerHandlerServices().container_runtime()
        finally:
            if network_token is not None:
                docker_config.reset_step_build_network(network_token)
            docker_config.reset_step_access(access_token)

    granted = _access(image_cache=_CACHE, image_build=_TARGET)
    runtime = runtime_for(granted, "default")
    assert getattr(runtime, "image_build", None) == FakeImageBuild(
        registry="registry.hegemony.internal", namespace="orgs/acme", network="default"
    )
    # Nothing bound: the build gets no network (fail closed).
    assert getattr(runtime_for(granted, None), "image_build", None) == FakeImageBuild(
        registry="registry.hegemony.internal", namespace="orgs/acme", network="none"
    )
    # No build target granted, or nothing at all: no push target.
    assert getattr(runtime_for(_access(image_cache=_CACHE), "default"), "image_build", "x") is None
    assert getattr(runtime_for(None, "default"), "image_build", "unset") is None


# ── Builds with and without a granted build target ──────────────────────────


def _build_settings(**overrides: Any) -> dict[str, Any] | None:
    base: dict[str, Any] = dict(
        builds=True,
        granted=None,
        access_failed=False,
        network="none",
        registry_host="registry.hegemony.internal",
        org_slug="acme",
    )
    base.update(overrides)
    return docker_config.image_build_settings(**base)


def test_without_a_target_a_build_names_the_namespace_and_keeps_the_image() -> None:
    assert _build_settings() == {
        "registry": "registry.hegemony.internal",
        "namespace": "orgs/acme",
        "network": "none",
        "push": False,
        "external_push": False,
    }


def test_with_a_granted_target_a_build_goes_where_it_says() -> None:
    assert _build_settings(granted=_TARGET) == {
        "registry": "registry.hegemony.internal",
        "namespace": "orgs/acme",
        "network": "none",
        "push": True,
        "external_push": False,
    }
    kept = docker_config.ImageBuildGrant(registry="mirror.example", namespace="acme", push=False)
    assert _build_settings(granted=kept)["push"] is False  # type: ignore[index]


def test_with_access_missing_there_is_nothing_to_build_with() -> None:
    """The step fails saying it cannot push, rather than keeping the image instead."""
    assert _build_settings(access_failed=True) is None
    # Nor a target that was granted all the same: the provider that failed
    # may be the one whose target counts.
    assert _build_settings(access_failed=True, granted=_TARGET) is None


@pytest.mark.parametrize("granted", [None, _TARGET])
def test_only_an_open_egress_policy_allows_pushing_elsewhere(granted: Any) -> None:
    open_policy = _build_settings(granted=granted, network="default")
    closed = _build_settings(granted=granted, network="none")
    assert open_policy is not None and open_policy["external_push"] is True
    assert closed is not None and closed["external_push"] is False


def test_a_step_that_builds_nothing_gets_no_build_settings() -> None:
    assert _build_settings(builds=False) is None
    assert _build_settings(builds=False, granted=_TARGET) is None


@pytest.mark.parametrize(
    ("org_slug", "host"), [(None, "registry.hegemony.internal"), ("", "x"), ("acme", " ")]
)
def test_without_a_target_a_build_needs_its_organization_and_a_host(
    org_slug: str | None, host: str
) -> None:
    assert _build_settings(org_slug=org_slug, registry_host=host) is None


def test_the_worker_names_namespaces_as_the_api_does() -> None:
    from hegemony_registry.services.registry_tokens import ORG_NAMESPACE_ROOT, org_namespace

    assert docker_config.ORG_NAMESPACE_ROOT == ORG_NAMESPACE_ROOT
    assert docker_config.org_image_namespace("acme") == org_namespace("acme")


def test_the_builds_images_binding_defaults_to_false() -> None:
    assert docker_config.current_step_builds_images() is False
    token = docker_config.set_step_builds_images(True)
    try:
        assert docker_config.current_step_builds_images() is True
    finally:
        docker_config.reset_step_builds_images(token)
    assert docker_config.current_step_builds_images() is False


def _runtime_for_build(network: str = "none") -> Any:
    from apps.worker.step_handlers.services import WorkerHandlerServices
    from apps.worker.template_resolver import reset_run_org_context, set_run_org_context

    org_token = set_run_org_context("org-1", "acme")
    builds_token = docker_config.set_step_builds_images(True)
    network_token = docker_config.set_step_build_network(network)
    try:
        return WorkerHandlerServices().container_runtime()
    finally:
        docker_config.reset_step_build_network(network_token)
        docker_config.reset_step_builds_images(builds_token)
        reset_run_org_context(org_token)


def test_without_a_target_a_building_step_gets_its_build_settings(
    monkeypatch, mark_sandbox_attested
) -> None:
    """With the installed SDK: the image is named under the namespace and kept."""
    import hegemony_step_sdk

    mark_sandbox_attested("tcp://dind:2375")
    monkeypatch.setattr("packages.core.settings.get_settings", _runtime_settings)

    assert _runtime_for_build("default").image_build == hegemony_step_sdk.ImageBuild(
        registry="registry.hegemony.internal",
        namespace="orgs/acme",
        network="default",
        push=False,
        external_push=True,
    )
    assert _runtime_for_build("none").image_build == hegemony_step_sdk.ImageBuild(
        registry="registry.hegemony.internal",
        namespace="orgs/acme",
        network="none",
        push=False,
        external_push=False,
    )


def test_a_building_step_with_access_missing_gets_no_build_settings(
    monkeypatch, mark_sandbox_attested
) -> None:
    mark_sandbox_attested("tcp://dind:2375")
    monkeypatch.setattr("packages.core.settings.get_settings", _runtime_settings)
    token = docker_config.set_step_access(_access(access_failed=True))
    try:
        assert getattr(_runtime_for_build("default"), "image_build", "unset") is None
    finally:
        docker_config.reset_step_access(token)


def test_an_sdk_older_than_push_gets_no_build_settings_without_a_target(
    monkeypatch, mark_sandbox_attested
) -> None:
    """It can only push to the platform registry, so its build step fails saying so."""
    import dataclasses

    import hegemony_step_sdk
    from apps.worker import handler_registry

    mark_sandbox_attested("tcp://dind:2375")
    monkeypatch.setattr("packages.core.settings.get_settings", _runtime_settings)

    @dataclasses.dataclass(frozen=True)
    class OlderImageBuild:
        registry: str
        namespace: str
        network: str = "none"

    @dataclasses.dataclass(frozen=True)
    class NewerRuntime(handler_registry.ContainerRuntime):
        image_build: OlderImageBuild | None = None

    monkeypatch.setattr(handler_registry, "ContainerRuntime", NewerRuntime)
    monkeypatch.setattr(hegemony_step_sdk, "ImageBuild", OlderImageBuild, raising=False)
    assert getattr(_runtime_for_build("default"), "image_build", "unset") is None


def test_an_older_sdk_gets_a_runtime_without_the_field(monkeypatch, mark_sandbox_attested) -> None:
    """A plugin release that predates image_cache still constructs its runtime."""
    import dataclasses

    from apps.worker import handler_registry
    from apps.worker.step_handlers.services import WorkerHandlerServices

    mark_sandbox_attested("tcp://dind:2375")
    monkeypatch.setattr("packages.core.settings.get_settings", _runtime_settings)
    # The installed SDK may or may not have image_cache; the guard below is what matters.

    @dataclasses.dataclass(frozen=True)
    class OlderRuntime:
        docker_bin: str
        shared_workspaces_enabled: bool
        shared_workspace_root: str
        shared_workspace_volume: str
        docker_host: str
        artifact_max_file_size_bytes: int = 0
        docker_network: str = ""
        docker_mac: str = ""

    monkeypatch.setattr(handler_registry, "ContainerRuntime", OlderRuntime)
    token = docker_config.set_step_access(_access(image_cache=_CACHE))
    try:
        runtime = WorkerHandlerServices().container_runtime()
    finally:
        docker_config.reset_step_access(token)
    assert not hasattr(runtime, "image_cache")
    assert not hasattr(runtime, "docker_config_dir")

    # Nor does a build target break a runtime that predates image_build.
    token = docker_config.set_step_access(_access(image_cache=_CACHE, image_build=_TARGET))
    try:
        runtime = WorkerHandlerServices().container_runtime()
    finally:
        docker_config.reset_step_access(token)
    assert not hasattr(runtime, "image_build")
