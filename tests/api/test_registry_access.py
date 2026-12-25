# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The platform registry's token endpoint and the worker's step grants.

zot sends its clients to ``GET /registry/token``; the credential is a
container step's run token, sent as the Basic password. The token the
endpoint signs carries the part of the requested scopes the step is entitled
to: pulls from its organization's namespace, the shared organization's and
the global one, pushes only into its organization's image cache (and, for a
step that builds an image, under its organization's own image names), never
a delete, never the catalog. The credential dies with its step.
"""

from __future__ import annotations

import base64
import logging
import os
import stat
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import jwt
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key
from sqlalchemy import select

from apps.api.models import AuditLog, Run, RunAccessToken
from hegemony_registry import lifecycle
from hegemony_registry.services.registry_tokens import (
    REGISTRY_SERVICE,
    TOKEN_TTL_SECONDS,
    Access,
    RegistryTokenKeyError,
    decode_token,
    grant,
    load_signing_key,
    parse_scope,
    signer_for,
)
from hegemony_registry.settings import RegistrySettings
from packages.core import get_settings
from packages.core.enums import RunStatus
from packages.core.extensions import ExtensionContext
from tests.api.registry_extension import disable_registry, enable_registry, set_registry_settings
from tests.service_tokens import use_service_tokens

INTERNAL_TOKEN = "internal-test-token"
TOKEN_KEY = "test-registry-token-key-0123456789abcdef0123456789abcdef"
PUBLIC_PEM = signer_for(TOKEN_KEY).public_key_pem()


@pytest_asyncio.fixture(autouse=True)
async def _registry_settings(monkeypatch, db_session):
    await enable_registry(db_session)
    set_registry_settings(
        monkeypatch,
        token_key=TOKEN_KEY,
        token_public_key_path="",
        url="http://registry.hegemony.internal",
    )
    settings = get_settings()
    monkeypatch.setattr(settings, "auth_disabled", False)
    use_service_tokens(monkeypatch, worker=INTERNAL_TOKEN)
    monkeypatch.setattr(settings, "registry_host", "registry.hegemony.internal")
    monkeypatch.setattr(settings, "run_token_end_grace_seconds", 600)
    # The managed-state grant (used once below, to prove its token is refused
    # here) needs a key to exist.
    monkeypatch.setattr(
        settings, "tf_state_encryption_key", base64.b64encode(os.urandom(32)).decode()
    )
    monkeypatch.setattr(settings, "tf_state_key_backend", "")


async def _run(db, org_id: UUID, status: RunStatus = RunStatus.RUNNING) -> Run:
    run_id = uuid4()
    run = Run(
        id=run_id,
        org_id=org_id,
        name="nightly",
        flow_version=1,
        flow_name="Images",
        workflow_id=f"run-{run_id}",
        status=status,
    )
    db.add(run)
    await db.commit()
    return run


async def _step_access(api_client, run_id, body: dict[str, object], **headers: str):
    return await api_client.post(
        f"/internal/runs/{run_id}/step-access",
        json=body,
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}", **headers},
    )


async def _grant(api_client, run: Run, step_id: str = "build", *, build: bool = False) -> dict:
    """The registry extension's grant to a container step, flattened for the assertions."""
    body: dict[str, object] = {"step_id": step_id, "ttl_seconds": 600}
    if build:
        body["builds_images"] = True
    answer = await _step_access(api_client, run.id, body)
    assert answer.status_code == 200, answer.text
    data = answer.json()
    assert data["problems"] == []
    [grant] = data["grants"]
    assert grant["provider"] == "registry"
    [login] = grant["logins"]
    cache = grant["image_cache"]
    assert login["registry"] == cache["registry"]
    build_target = grant["image_build"]
    if build_target is not None:
        assert build_target == {
            "registry": cache["registry"],
            "namespace": cache["namespace"],
            "push": True,
        }
    return {
        "token_id": grant["handle"],
        "token": login["password"],
        "username": login["username"],
        "registry": cache["registry"],
        "api_url": cache["api_url"],
        "namespace": cache["namespace"],
        "read_namespaces": cache["read_namespaces"],
        "build": build_target is not None,
    }


def _basic(password: str, username: str = "hegemony-run") -> str:
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


async def _token(
    api_client,
    credential: str | None,
    *scopes: str,
    service: str | None = REGISTRY_SERVICE,
    authorization: str | None = None,
):
    """Ask the token endpoint as the Docker daemon does: Basic credential, service, scopes."""
    params: list[tuple[str, str]] = []
    if service is not None:
        params.append(("service", service))
    params.extend(("scope", scope) for scope in scopes)
    headers = {}
    if credential is not None:
        headers["Authorization"] = _basic(credential)
    if authorization is not None:
        headers["Authorization"] = authorization
    return await api_client.get("/registry/token", params=params, headers=headers)


def _access(response) -> dict[str, tuple[str, ...]]:
    """The access claim of an answer's token, verified with the public key, as name → actions."""
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["token"] == body["access_token"]
    claims = decode_token(body["token"], PUBLIC_PEM)
    return {entry["name"]: tuple(entry["actions"]) for entry in claims["access"]}


# ── The grant ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_grant_names_the_registry_and_the_step_namespaces(
    api_client, db_session, default_org
):
    run = await _run(db_session, default_org.id)
    grant = await _grant(api_client, run)

    assert grant["token"].startswith("hgm_run_")
    assert grant["username"] == "hegemony-run"
    assert grant["registry"] == "registry.hegemony.internal"
    assert grant["api_url"] == "http://registry.hegemony.internal"
    assert grant["namespace"] == f"orgs/{default_org.slug}"
    assert grant["read_namespaces"] == ["global"]
    assert grant["build"] is False
    row = await db_session.get(RunAccessToken, UUID(grant["token_id"]))
    assert row is not None
    assert row.scope == f"registry:step:{default_org.slug}"
    assert row.step_id == "build"


@pytest.mark.asyncio
async def test_a_build_step_asks_for_the_build_scope(api_client, db_session, default_org):
    run = await _run(db_session, default_org.id)
    grant = await _grant(api_client, run, build=True)

    assert grant["build"] is True
    assert grant["namespace"] == f"orgs/{default_org.slug}"
    row = await db_session.get(RunAccessToken, UUID(grant["token_id"]))
    assert row is not None
    assert row.scope == f"registry:build:{default_org.slug}"


@pytest.mark.asyncio
async def test_a_grant_lists_the_shared_organization_for_reading(
    api_client, db_session, default_org, second_org
):
    second_org.is_shared = True
    await db_session.commit()
    run = await _run(db_session, default_org.id)
    grant = await _grant(api_client, run)
    assert grant["read_namespaces"] == [f"orgs/{second_org.slug}", "global"]

    # The shared organization's own steps do not list themselves twice.
    shared_run = await _run(db_session, second_org.id)
    shared_grant = await _grant(api_client, shared_run)
    assert shared_grant["namespace"] == f"orgs/{second_org.slug}"
    assert shared_grant["read_namespaces"] == ["global"]


@pytest.mark.asyncio
async def test_a_grant_needs_the_internal_token_and_a_live_run(api_client, db_session, default_org):
    run = await _run(db_session, default_org.id)
    anonymous = await api_client.post(
        f"/internal/runs/{run.id}/step-access", json={"step_id": "build"}
    )
    assert anonymous.status_code == 401

    unknown = await _step_access(api_client, uuid4(), {"step_id": "build"})
    assert unknown.status_code == 404

    ended = await _run(db_session, default_org.id, status=RunStatus.SUCCESS)
    refused = await _step_access(api_client, ended.id, {"step_id": "build"})
    assert refused.status_code == 409


@pytest.mark.asyncio
async def test_no_grant_while_the_extension_is_off(api_client, db_session, default_org):
    await disable_registry(db_session)
    run = await _run(db_session, default_org.id)
    answer = await _step_access(api_client, run.id, {"step_id": "build", "builds_images": True})
    assert answer.status_code == 200
    # Nothing to grant, and nothing went wrong: a build stays in the sandbox.
    assert answer.json() == {"grants": [], "problems": []}
    tokens = (await db_session.execute(select(RunAccessToken))).scalars().all()
    assert tokens == []


# ── The token endpoint ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_turning_the_extension_off_hides_the_token_endpoint(
    api_client, db_session, default_org
):
    run = await _run(db_session, default_org.id)
    grant = await _grant(api_client, run)
    await disable_registry(db_session)
    answer = await _token(api_client, grant["token"])
    assert answer.status_code == 404
    assert answer.json() == {"detail": "The Container registry extension is not enabled"}
    # What was granted is still revoked when the step ends.
    closed = await api_client.delete(
        f"/internal/runs/{run.id}/step-access/registry",
        params={"handle": grant["token_id"]},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert closed.status_code == 204


@pytest.mark.asyncio
async def test_a_missing_token_key_is_a_503_not_a_token(
    api_client, db_session, default_org, monkeypatch
):
    run = await _run(db_session, default_org.id)
    grant = await _grant(api_client, run)
    set_registry_settings(monkeypatch, token_key="")
    answer = await _token(api_client, grant["token"])
    assert answer.status_code == 503
    assert answer.json()["errors"][0]["code"] == "UNAVAILABLE"


@pytest.mark.asyncio
async def test_missing_or_dead_credentials_get_the_basic_challenge(
    api_client, db_session, default_org
):
    run = await _run(db_session, default_org.id)
    grant = await _grant(api_client, run)

    anonymous = await _token(api_client, None)
    assert anonymous.status_code == 401
    assert anonymous.headers["WWW-Authenticate"] == 'Basic realm="hegemony-registry"'
    assert anonymous.json()["errors"][0]["code"] == "UNAUTHORIZED"

    bogus = await _token(api_client, "hgm_run_not-a-token")
    assert bogus.status_code == 401
    assert bogus.headers["WWW-Authenticate"] == 'Basic realm="hegemony-registry"'

    # The run token itself is not a bearer token for this endpoint.
    bearer = await _token(api_client, None, authorization=f"Bearer {grant['token']}")
    assert bearer.status_code == 401

    not_base64 = await _token(api_client, None, authorization="Basic %%%")
    assert not_base64.status_code == 401

    closed = await api_client.delete(
        f"/internal/runs/{run.id}/step-access/registry",
        params={"handle": grant["token_id"]},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert closed.status_code == 204
    revoked = await _token(api_client, grant["token"])
    assert revoked.status_code == 401


def _auth_failures(caplog) -> list[tuple[str, int]]:
    """The reason and level of each failed login in the audit log stream."""
    return [
        (record.audit["reason"], record.levelno)
        for record in caplog.records
        if record.name == "hegemony.audit" and record.msg == "auth_failed"
    ]


async def _auth_failed_rows(db) -> list[AuditLog]:
    rows = await db.execute(select(AuditLog).where(AuditLog.event_type == "auth.failed"))
    return list(rows.scalars())


@pytest.mark.asyncio
async def test_an_oauth2_login_is_sent_to_get_and_is_no_failed_login(
    api_client, db_session, default_org, caplog
):
    """containerd and BuildKit POST first, and repeat the request as GET on a 404."""
    caplog.set_level(logging.INFO)
    run = await _run(db_session, default_org.id)
    grant = await _grant(api_client, run)
    scope = "repository:global/alpine:pull"

    for password in (grant["token"], "hgm_run_not-a-token"):
        posted = await api_client.post(
            "/registry/token",
            data={
                "grant_type": "password",
                "service": REGISTRY_SERVICE,
                "client_id": "containerd-client",
                "scope": scope,
                "username": "hegemony-run",
                "password": password,
            },
        )
        # The same answer whatever the login: the POST tells nothing about it.
        assert posted.status_code == 404
        assert posted.json()["errors"][0]["code"] == "UNSUPPORTED"

    pulled = await _token(api_client, grant["token"], scope)
    assert _access(pulled) == {"global/alpine": ("pull",)}
    assert _auth_failures(caplog) == []
    assert await _auth_failed_rows(db_session) == []
    assert "No permission rule" not in caplog.text


@pytest.mark.asyncio
async def test_a_refused_credential_is_recorded_as_a_failed_login(
    api_client, db_session, default_org, caplog
):
    caplog.set_level(logging.INFO, logger="hegemony.audit")
    run = await _run(db_session, default_org.id)
    run_id = run.id
    grant = await _grant(api_client, run)

    # Names nobody: the log stream only, as on every other route.
    assert (await _token(api_client, "hgm_run_not-a-token")).status_code == 401
    malformed = await _token(api_client, None, authorization="Basic %%%")
    assert malformed.status_code == 401
    # Refused for its service name, before the credential is read: no failed login.
    other = await _token(api_client, None, service="other", authorization="Basic %%%")
    assert other.status_code == 400
    assert _auth_failures(caplog) == [
        ("run_token_unknown", logging.WARNING),
        ("invalid_authorization_header", logging.INFO),
    ]
    assert await _auth_failed_rows(db_session) == []

    # A token that ended with its step names the step: an audit entry.
    await api_client.delete(
        f"/internal/runs/{run_id}/step-access/registry",
        params={"handle": grant["token_id"]},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert (await _token(api_client, grant["token"])).status_code == 401
    [entry] = await _auth_failed_rows(db_session)
    assert entry.resource_id == "GET /registry/token"
    assert entry.actor_username == f"run:{run_id}/build"
    assert entry.actor_auth_method == "run_token"
    assert entry.details_json["reason"] == "run_token_revoked"


@pytest.mark.asyncio
async def test_the_service_must_be_this_registry(api_client, db_session, default_org):
    run = await _run(db_session, default_org.id)
    token = (await _grant(api_client, run))["token"]
    other = await _token(api_client, token, service="some-other-registry")
    assert other.status_code == 400
    assert other.json()["errors"][0]["code"] == "UNSUPPORTED"
    # A client that names no service gets this registry's token.
    assert (await _token(api_client, token, service=None)).status_code == 200


@pytest.mark.asyncio
async def test_a_live_token_gets_a_token_for_the_version_check(api_client, db_session, default_org):
    """The version check (``/v2/``) needs no scope: zot takes any valid token there."""
    run = await _run(db_session, default_org.id)
    grant = await _grant(api_client, run)
    answer = await _token(api_client, grant["token"])
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["expires_in"] == TOKEN_TTL_SECONDS
    assert body["issued_at"].endswith("Z")
    claims = decode_token(body["token"], PUBLIC_PEM)
    assert claims["access"] == []
    assert claims["aud"] == REGISTRY_SERVICE
    assert claims["iss"] == "hegemony-api"
    assert claims["sub"] == f"run:{run.id}/build"
    assert claims["exp"] - claims["iat"] == TOKEN_TTL_SECONDS
    assert jwt.get_unverified_header(body["token"])["alg"] == "EdDSA"


@pytest.mark.asyncio
async def test_pulls_reach_the_own_shared_and_global_namespaces_only(
    api_client, db_session, default_org, second_org
):
    run = await _run(db_session, default_org.id)
    token = (await _grant(api_client, run))["token"]
    own = default_org.slug
    other = second_org.slug

    readable = [
        f"orgs/{own}/ghcr.io/x/tool",
        f"orgs/{own}/tools/net",
        "global/docker.io/library/alpine",
        "global/base",
    ]
    unreadable = [
        f"orgs/{other}/ghcr.io/x/tool",
        f"orgs/{other}/tools/net",
        "orgs",
        f"orgs/{own}-evil/tool",
        "not-a-namespace/tool",
    ]
    answer = await _token(
        api_client, token, *(f"repository:{name}:pull" for name in readable + unreadable)
    )
    assert _access(answer) == {name: ("pull",) for name in readable}

    # The catalog and zot's extension paths (an empty name) are never a step's.
    assert _access(await _token(api_client, token, "repository::pull")) == {}

    # The shared organization opens up once designated.
    second_org.is_shared = True
    await db_session.commit()
    shared = await _token(api_client, token, f"repository:orgs/{other}/tools/net:pull")
    assert _access(shared) == {f"orgs/{other}/tools/net": ("pull",)}


@pytest.mark.asyncio
async def test_pushes_land_only_in_the_own_cache(api_client, db_session, default_org, second_org):
    run = await _run(db_session, default_org.id)
    token = (await _grant(api_client, run))["token"]
    own = default_org.slug
    cache = f"orgs/{own}/ghcr.io/x/tool"

    pushes = {
        # The cache paths: pull and push.
        cache: ("pull", "push"),
        f"orgs/{own}/localhost_5000/tool": ("pull", "push"),
        f"orgs/{own}/registry.example.com_5000/team/tool": ("pull", "push"),
        # The organization's own images are not a plain step's to write: a
        # build step's token is (see the build scope test below).
        f"orgs/{own}/tools/net": ("pull",),
        # Not even the cache of another organization, or the global namespace.
        f"orgs/{second_org.slug}/ghcr.io/x/tool": (),
        "global/docker.io/library/alpine": ("pull",),
    }
    answer = await _token(api_client, token, *(f"repository:{name}:pull,push" for name in pushes))
    assert _access(answer) == {name: actions for name, actions in pushes.items() if actions}

    # Deleting a copy is not a step's job; the pull next to it survives.
    delete = await _token(api_client, token, f"repository:{cache}:pull,delete")
    assert _access(delete) == {cache: ("pull",)}
    assert _access(await _token(api_client, token, f"repository:{cache}:delete")) == {}

    # What the Docker daemon asks for a blob mount: push on the target, pull
    # on the source. zot then lets the mount happen only if the token reads
    # the source, so a foreign source gets no pull here.
    mount = await _token(
        api_client,
        token,
        f"repository:{cache}:pull,push",
        "repository:global/base:pull",
        f"repository:orgs/{second_org.slug}/tools/net:pull",
    )
    assert _access(mount) == {cache: ("pull", "push"), "global/base": ("pull",)}

    # Malformed scopes are left out, not errors: zot refuses the request then.
    odd = await _token(
        api_client,
        token,
        f"repository:{cache}:pull",
        "registry:catalog:*",
        f"repository:ORGS/{own}/x:pull",
        "repository:orgs/../x:pull",
        f"repository:{cache}:admin",
        "nonsense",
    )
    assert _access(odd) == {cache: ("pull",)}


@pytest.mark.asyncio
async def test_a_build_token_also_pushes_the_own_image_names(
    api_client, db_session, default_org, second_org
):
    run = await _run(db_session, default_org.id)
    token = (await _grant(api_client, run, build=True))["token"]
    own = default_org.slug

    pushes = {
        # The organization's own images: what a build pushes.
        f"orgs/{own}/tools/net": ("pull", "push"),
        f"orgs/{own}/netbox-sync": ("pull", "push"),
        f"orgs/{own}/foo_bar/tool": ("pull", "push"),
        # Everything a plain step gets, the cache included.
        f"orgs/{own}/ghcr.io/x/tool": ("pull", "push"),
        # A host-shaped first segment is the cache's; a single such segment is
        # neither a cache path nor an image name a build may take.
        f"orgs/{own}/tools.v2": ("pull",),
        f"orgs/{own}/localhost": ("pull",),
        # Never another organization or the global namespace.
        f"orgs/{second_org.slug}/tools/net": (),
        "global/base": ("pull",),
    }
    answer = await _token(api_client, token, *(f"repository:{name}:pull,push" for name in pushes))
    assert _access(answer) == {name: actions for name, actions in pushes.items() if actions}

    # Still never a delete, and never the catalog.
    image = f"orgs/{own}/tools/net"
    assert _access(await _token(api_client, token, f"repository:{image}:delete")) == {}
    assert _access(await _token(api_client, token, "repository::pull,push")) == {}
    # The subject names the run and step, as for every step token.
    claims = decode_token(
        (await _token(api_client, token, f"repository:{image}:push")).json()["token"], PUBLIC_PEM
    )
    assert claims["sub"] == f"run:{run.id}/build"


@pytest.mark.asyncio
async def test_a_state_token_is_not_a_registry_token(api_client, db_session, default_org):
    run = await _run(db_session, default_org.id)
    minted = await api_client.post(
        f"/internal/runs/{run.id}/tf-state-access",
        json={"step_id": "plan", "state_name": "core", "ttl_seconds": 600},
        headers={"Authorization": f"Bearer {INTERNAL_TOKEN}"},
    )
    assert minted.status_code == 200, minted.text
    answer = await _token(
        api_client, minted.json()["token"], f"repository:orgs/{default_org.slug}/x:pull"
    )
    assert answer.status_code == 401
    [entry] = await _auth_failed_rows(db_session)
    assert entry.details_json["reason"] == "run_token_wrong_route"


@pytest.mark.asyncio
async def test_the_run_end_grace_bounds_a_token(api_client, db_session, default_org):
    run = await _run(db_session, default_org.id)
    grant = await _grant(api_client, run)
    row = (await db_session.execute(select(Run).where(Run.id == run.id))).scalar_one()
    row.status = RunStatus.SUCCESS
    row.finished_at = datetime.now(UTC) - timedelta(seconds=601)
    await db_session.commit()
    answer = await _token(api_client, grant["token"])
    assert answer.status_code == 401


# ── Pure parsing and the grant table ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ("repository:orgs/acme/x:pull", Access("orgs/acme/x", ("pull",))),
        ("repository:orgs/acme/x:pull,push", Access("orgs/acme/x", ("pull", "push"))),
        ("repository:orgs/acme/x:push,pull,push", Access("orgs/acme/x", ("push", "pull"))),
        ("repository:orgs/acme/x:delete", Access("orgs/acme/x", ("delete",))),
        # The catalog and extension paths: zot asks for an empty name.
        ("repository::pull", Access("", ("pull",))),
        # Repository components may be called like the API's own words.
        (
            "repository:orgs/acme/manifests/blobs:pull",
            Access("orgs/acme/manifests/blobs", ("pull",)),
        ),
        ("registry:catalog:*", None),
        ("repository:orgs/acme/x", None),
        ("repository:orgs/ACME/x:pull", None),
        ("repository:orgs/../x:pull", None),
        ("repository:orgs/acme/x:", None),
        ("repository:orgs/acme/x:admin", None),
        ("repository:orgs/acme/x:pull,*", None),
        ("", None),
        ("pull", None),
    ],
)
def test_parse_scope(scope, expected):
    assert parse_scope(scope) == expected


def test_grant_table():
    scope = "registry:step:acme"
    pull = lambda repo: Access(repo, ("pull",))  # noqa: E731
    push = lambda repo: Access(repo, ("pull", "push"))  # noqa: E731

    assert grant(scope, pull("orgs/acme/anything/at/all"), shared_slug=None) == pull(
        "orgs/acme/anything/at/all"
    )
    assert grant(scope, pull("global/base"), shared_slug=None) == pull("global/base")
    assert grant(scope, pull("orgs/other/x"), shared_slug=None) is None
    assert grant(scope, pull("orgs/other/x"), shared_slug="other") == pull("orgs/other/x")
    assert grant(scope, pull("orgs/acme"), shared_slug=None) is None
    assert grant(scope, pull(""), shared_slug=None) is None
    assert grant(scope, push("orgs/acme/ghcr.io/x"), shared_slug=None) == push(
        "orgs/acme/ghcr.io/x"
    )
    assert grant(scope, push("orgs/acme/localhost/x"), shared_slug=None) == push(
        "orgs/acme/localhost/x"
    )
    assert grant(scope, push("orgs/acme/localhost_5000/x"), shared_slug=None) == push(
        "orgs/acme/localhost_5000/x"
    )
    assert grant(scope, push("orgs/acme/registry.example.com_5000/x"), shared_slug=None) == push(
        "orgs/acme/registry.example.com_5000/x"
    )
    # A dotted first segment is a host by rule: the shape is reserved, and the
    # import and build paths refuse organization image names of that shape.
    assert grant(scope, push("orgs/acme/tools.v2/net"), shared_slug=None) == push(
        "orgs/acme/tools.v2/net"
    )
    # An underscore alone is not a host: organization images keep such names,
    # and a registry with no dot in its name is pulled from, never cached.
    assert grant(scope, push("orgs/acme/foo_bar/tool"), shared_slug=None) == pull(
        "orgs/acme/foo_bar/tool"
    )
    assert grant(scope, push("orgs/acme/myregistry_5000/tool"), shared_slug=None) == pull(
        "orgs/acme/myregistry_5000/tool"
    )
    assert grant(scope, push("orgs/acme/x"), shared_slug=None) == pull("orgs/acme/x")
    assert grant(scope, push("orgs/acme/ghcr.io"), shared_slug=None) == pull("orgs/acme/ghcr.io")
    assert grant(scope, push("global/ghcr.io/x"), shared_slug=None) == pull("global/ghcr.io/x")
    assert grant(scope, Access("orgs/acme/ghcr.io/x", ("push",)), shared_slug=None) == Access(
        "orgs/acme/ghcr.io/x", ("push",)
    )
    assert grant(scope, Access("orgs/other/ghcr.io/x", ("push",)), shared_slug="other") is None
    assert grant(scope, Access("orgs/acme/ghcr.io/x", ("delete",)), shared_slug=None) is None
    assert grant(scope, Access("orgs/acme/ghcr.io/x", ("pull", "delete")), shared_slug=None) == (
        pull("orgs/acme/ghcr.io/x")
    )
    assert grant(scope, Access("orgs/acme/x", ("pull",), type="registry"), shared_slug=None) is None
    assert grant("tf_state:core", pull("orgs/acme/x"), shared_slug=None) is None
    assert grant("registry:step:", pull("orgs/acme/x"), shared_slug=None) is None


def test_build_grant_table():
    """The build scope: everything the step scope gets, plus push on own image names."""
    scope = "registry:build:acme"
    pull = lambda repo: Access(repo, ("pull",))  # noqa: E731
    push = lambda repo: Access(repo, ("pull", "push"))  # noqa: E731

    # The organization's own image names, at any depth.
    assert grant(scope, push("orgs/acme/x"), shared_slug=None) == push("orgs/acme/x")
    assert grant(scope, push("orgs/acme/tools/net"), shared_slug=None) == push(
        "orgs/acme/tools/net"
    )
    assert grant(scope, push("orgs/acme/foo_bar/tool"), shared_slug=None) == push(
        "orgs/acme/foo_bar/tool"
    )
    assert grant(scope, Access("orgs/acme/x", ("push",)), shared_slug=None) == Access(
        "orgs/acme/x", ("push",)
    )
    # The cache paths, as for a plain step.
    assert grant(scope, push("orgs/acme/ghcr.io/x"), shared_slug=None) == push(
        "orgs/acme/ghcr.io/x"
    )
    assert grant(scope, push("orgs/acme/localhost_5000/x"), shared_slug=None) == push(
        "orgs/acme/localhost_5000/x"
    )
    # A host-shaped single segment is neither.
    assert grant(scope, push("orgs/acme/ghcr.io"), shared_slug=None) == pull("orgs/acme/ghcr.io")
    assert grant(scope, push("orgs/acme/localhost"), shared_slug=None) == pull(
        "orgs/acme/localhost"
    )
    # Pulls as for a plain step; never another organization, global, a delete.
    assert grant(scope, pull("global/base"), shared_slug=None) == pull("global/base")
    assert grant(scope, push("global/base"), shared_slug=None) == pull("global/base")
    assert grant(scope, push("orgs/other/x"), shared_slug=None) is None
    assert grant(scope, push("orgs/other/x"), shared_slug="other") == pull("orgs/other/x")
    assert grant(scope, Access("orgs/acme/x", ("delete",)), shared_slug=None) is None
    assert grant(scope, Access("orgs/acme/x", ("pull", "delete")), shared_slug=None) == pull(
        "orgs/acme/x"
    )
    assert grant(scope, pull(""), shared_slug=None) is None
    assert grant(scope, Access("", ("pull", "push")), shared_slug=None) is None
    assert grant("registry:build:", push("orgs/acme/x"), shared_slug=None) is None
    # The prefix is exact: an organization slug cannot borrow another's names.
    assert grant("registry:build:acme", push("orgs/acme-evil/x"), shared_slug=None) is None


# ── The signing key ──────────────────────────────────────────────────────────


def test_the_same_secret_gives_the_same_key_and_a_pem_key_is_taken_as_it_is() -> None:
    derived = load_signing_key(TOKEN_KEY)
    again = load_signing_key(f"  {TOKEN_KEY}\n")
    assert derived.public_key().public_bytes_raw() == again.public_key().public_bytes_raw()
    assert (
        load_signing_key("another-secret-of-the-same-length-0123456789")
        .public_key()
        .public_bytes_raw()
        != derived.public_key().public_bytes_raw()
    )

    generated = Ed25519PrivateKey.generate()
    pem = generated.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    loaded = load_signing_key(pem)
    assert loaded.public_key().public_bytes_raw() == generated.public_key().public_bytes_raw()

    rsa_pem = (
        generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )
    with pytest.raises(RegistryTokenKeyError, match="Ed25519"):
        load_signing_key(rsa_pem)
    with pytest.raises(RegistryTokenKeyError, match="not a readable PEM"):
        load_signing_key("-----BEGIN PRIVATE KEY-----\nnope\n-----END PRIVATE KEY-----")


def test_tokens_verify_with_the_public_key_and_expire() -> None:
    signer = signer_for(TOKEN_KEY)
    access = [Access("orgs/acme/ghcr.io/x", ("pull", "push"))]
    token, issued, expires = signer.issue(subject="run:1/build", access=access, ttl_seconds=60)
    assert (expires - issued).total_seconds() == 60
    claims = decode_token(token, PUBLIC_PEM)
    assert claims["access"] == [
        {"type": "repository", "name": "orgs/acme/ghcr.io/x", "actions": ["pull", "push"]}
    ]
    assert claims["nbf"] == claims["iat"] - 30

    other = signer_for("a-different-secret-with-enough-characters-in-it")
    with pytest.raises(jwt.InvalidSignatureError):
        decode_token(token, other.public_key_pem())

    stale, _, _ = signer.issue(
        subject="run:1/build",
        access=access,
        ttl_seconds=60,
        now=datetime.now(UTC) - timedelta(minutes=5),
    )
    with pytest.raises(jwt.ExpiredSignatureError):
        decode_token(stale, PUBLIC_PEM)


def _context(**values: object) -> ExtensionContext:
    return ExtensionContext(
        extension_id="registry",
        settings=get_settings(),
        logger=logging.getLogger("tests.registry"),
        extension_settings=RegistrySettings(**values),  # type: ignore[arg-type]
    )


def test_the_public_key_is_written_where_zot_reads_it(tmp_path) -> None:
    path = tmp_path / "token" / "public.pem"
    context = _context(token_key=TOKEN_KEY, token_public_key_path=str(path))
    written = lifecycle.publish_public_key(context, context.extension_settings)
    assert written == str(path)
    assert path.read_bytes() == PUBLIC_PEM
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert not [p for p in path.parent.iterdir() if p.name.startswith(".")], "no temp file left"

    # Written again at every start (a rotated key reaches zot at its next restart).
    path.write_text("stale")
    lifecycle.publish_public_key(context, context.extension_settings)
    assert path.read_bytes() == PUBLIC_PEM

    unset = _context(token_key=TOKEN_KEY, token_public_key_path="")
    assert lifecycle.publish_public_key(unset, unset.extension_settings) is None

    blocker = tmp_path / "file"
    blocker.write_text("in the way")
    blocked = _context(token_key=TOKEN_KEY, token_public_key_path=str(blocker / "public.pem"))
    with pytest.raises(RuntimeError, match="Cannot write the registry token public key"):
        lifecycle.publish_public_key(blocked, blocked.extension_settings)
