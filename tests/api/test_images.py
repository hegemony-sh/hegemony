# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Container Images routes against a fake zot.

zot is replaced by an in-memory registry behind ``httpx.MockTransport`` that
answers the three GraphQL shapes the client sends and the distribution API's
manifest delete. What is checked is the API's own work: which namespaces a
caller sees, how paths become origins, who may delete what, and the audit
entry each delete leaves.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from apps.api.models import AuditLog, Organization, PersonalAccessToken
from apps.api.services import api_tokens as pat_svc
from hegemony_registry.permissions import CONTAINER_IMAGE
from hegemony_registry.routers import images as images_router
from hegemony_registry.routers.images import origin_of, split_namespace
from hegemony_registry.services import container_images
from hegemony_registry.services.container_images import ZotClient, parse_time
from hegemony_registry.services.registry_tokens import decode_token, signer_for
from packages.core import get_settings
from tests.api.registry_extension import (
    WEB_FIXTURE,
    assert_page_reads_the_answer,
    enable_registry,
    set_registry_settings,
    web_fixture,
)

CLAB = "orgs/default/ghcr.io/srl-labs/clab"
CLAB_DIGEST = "sha256:" + "1" * 64
CLAB_KEY = "sha256_" + "a" * 64
TOOLS = "orgs/default/tools/net"
PORTED = "orgs/default/registry.example.com_5000/team/tool"
EMPTY = "orgs/default/empty"
SHARED_ALPINE = "orgs/shared/docker.io/library/alpine"
GLOBAL_ALPINE = "global/docker.io/library/alpine"
OTHER = "orgs/org-b/secret/tool"
BACKEND = "http://zot.test:5000"


def _tag(digest: str, size: int, downloads: int = 0, pulled: str | None = None) -> dict:
    return {
        "digest": digest,
        "size": size,
        "downloads": downloads,
        "pushed": "2026-10-01T09:00:00.123456789Z",
        "pulled": pulled,
    }


TOKEN_KEY = "images-test-registry-token-key-0123456789abcdef"
SIGNER = signer_for(TOKEN_KEY)


def _token_access(request: httpx.Request) -> dict[str, list[str]]:
    """What the request's bearer token grants, verified against the API's public key."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme != "Bearer" or not token:
        return {}
    claims = decode_token(token, SIGNER.public_key_pem())
    assert claims["sub"] == "hegemony-api"
    return {entry["name"]: entry["actions"] for entry in claims["access"]}


class FakeZot:
    """What the pages ask zot for, answered from a dict."""

    def __init__(self) -> None:
        self.repos: dict[str, dict[str, dict]] = {
            CLAB: {
                "0.77.0": _tag(
                    CLAB_DIGEST, 129_000_000, downloads=3, pulled="2026-10-01T23:15:11Z"
                ),
                CLAB_KEY: _tag(CLAB_DIGEST, 129_000_000),
            },
            TOOLS: {"1.0": _tag("sha256:" + "2" * 64, 5_000)},
            PORTED: {"v2": _tag("sha256:" + "3" * 64, 7_000)},
            EMPTY: {},
            SHARED_ALPINE: {"3.20": _tag("sha256:" + "4" * 64, 3_000_000)},
            GLOBAL_ALPINE: {"3.20": _tag("sha256:" + "5" * 64, 3_000_000, downloads=10)},
            OTHER: {"1": _tag("sha256:" + "6" * 64, 1_000)},
        }
        self.deleted: list[tuple[str, str]] = []
        self.search_status = 200
        # The repositories each search request's token could see, in order.
        self.search_grants: list[set[str]] = []
        # Catalog page size, when a test wants to see the paging.
        self.catalog_page: int | None = None
        # The query parameters of each catalog request, in order.
        self.catalog_requests: list[dict[str, str]] = []
        # When set, zot runs without authentication.
        self.open = False
        # When set, every delete answers 404: another client got there first.
        self.vanished = False

    def _size(self, name: str) -> int:
        return sum({t["digest"]: t["size"] for t in self.repos[name].values()}.values())

    def handler(self, request: httpx.Request) -> httpx.Response:
        # zot with bearer authentication: every request carries a token the
        # API signed, and zot checks the path's name (empty for the catalog
        # and its extension paths) and the action its method maps to: GET is
        # pull, POST is push, DELETE is delete. Anything else is zot's 401
        # with a fresh challenge. The search answers only for the
        # repositories the token grants pull on by name (zot 2.1.23 and on).
        if self.open:
            # zot without authentication: no token, and the search filters nothing.
            if request.url.path == "/v2/_zot/ext/search" and request.method == "POST":
                return self._graphql(json.loads(request.content), set(self.repos))
            return httpx.Response(404)
        access = _token_access(request)
        if request.url.path == "/v2/_catalog" and request.method == "GET":
            self.catalog_requests.append(dict(request.url.params))
            if "pull" not in access.get("", []):
                return httpx.Response(401, headers={"WWW-Authenticate": 'Bearer realm="x"'})
            return self._catalog(request)
        if request.url.path == "/v2/_zot/ext/search" and request.method == "POST":
            if "push" not in access.get("", []):
                return httpx.Response(401, headers={"WWW-Authenticate": 'Bearer realm="x"'})
            if self.search_status != 200:
                return httpx.Response(self.search_status, text="boom")
            visible = {name for name, actions in access.items() if name and "pull" in actions}
            self.search_grants.append(visible)
            return self._graphql(json.loads(request.content), visible)
        match = re.fullmatch(r"/v2/(.+)/manifests/([^/]+)", request.url.path)
        if match and request.method == "DELETE":
            if "delete" not in access.get(match.group(1), []):
                return httpx.Response(401, headers={"WWW-Authenticate": 'Bearer realm="x"'})
            return self._delete(match.group(1), match.group(2))
        return httpx.Response(404)

    def _catalog(self, request: httpx.Request) -> httpx.Response:
        names = sorted(self.repos)
        last = request.url.params.get("last")
        if last:
            names = [name for name in names if name > last]
        size = self.catalog_page or int(request.url.params.get("n", len(names) or 1))
        page, more = names[:size], len(names) > size
        headers = {"Link": f'</v2/_catalog?n={size}&last={page[-1]}>; rel="next"'} if more else {}
        return httpx.Response(200, json={"repositories": page}, headers=headers)

    def _graphql(self, body: dict, visible: set[str]) -> httpx.Response:
        query, variables = body["query"], body.get("variables", {})
        if "RepoListWithNewestImage" in query:
            names = sorted(name for name in self.repos if name in visible)
            page = names[variables["offset"] : variables["offset"] + variables["limit"]]
            results = [
                {
                    "Name": name,
                    "Size": str(self._size(name)),
                    "LastUpdated": "2026-10-01T10:00:00Z",
                    "DownloadCount": sum(t["downloads"] for t in self.repos[name].values()),
                    "NewestImage": (
                        {"Tag": next(iter(self.repos[name]))} if self.repos[name] else None
                    ),
                }
                for name in page
            ]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "RepoListWithNewestImage": {
                            "Page": {"TotalCount": len(names), "ItemCount": len(page)},
                            "Results": results,
                        }
                    }
                },
            )
        if "ExpandedRepoInfo" in query:
            name = variables["repo"]
            tags = (self.repos.get(name) if name in visible else None) or {}
            if not tags:
                return httpx.Response(
                    200, json={"data": {"ExpandedRepoInfo": {"Summary": None, "Images": []}}}
                )
            images = [
                {
                    "Tag": tag,
                    "Digest": t["digest"],
                    "MediaType": "application/vnd.oci.image.manifest.v1+json",
                    "Size": str(t["size"]),
                    "DownloadCount": t["downloads"],
                    "PushTimestamp": t["pushed"],
                    "LastPullTimestamp": t["pulled"] or "0001-01-01T00:00:00Z",
                    "Manifests": [{"Platform": {"Os": "linux", "Arch": "amd64"}}],
                }
                for tag, t in tags.items()
            ]
            summary = {
                "Name": name,
                "Size": str(self._size(name)),
                "LastUpdated": "2026-10-01T10:00:00Z",
                "DownloadCount": sum(t["downloads"] for t in tags.values()),
            }
            return httpx.Response(
                200, json={"data": {"ExpandedRepoInfo": {"Summary": summary, "Images": images}}}
            )
        if "ImageList" in query:
            data = {
                alias: {
                    "Results": [
                        {"Tag": tag}
                        for tag in (self.repos.get(name, {}) if name in visible else {})
                    ]
                }
                for alias, name in variables.items()
            }
            return httpx.Response(200, json={"data": data})
        return httpx.Response(200, json={"errors": [{"message": "unknown query"}]})

    def _delete(self, name: str, reference: str) -> httpx.Response:
        tags = self.repos.get(name)
        if tags is None or self.vanished:
            return httpx.Response(404)
        if reference.startswith("sha256:"):
            matching = [tag for tag, t in tags.items() if t["digest"] == reference]
            if not matching:
                return httpx.Response(404)
            for tag in matching:
                del tags[tag]
        elif reference in tags:
            del tags[reference]
        else:
            return httpx.Response(404)
        self.deleted.append((name, reference))
        return httpx.Response(202)


@pytest_asyncio.fixture
async def zot(monkeypatch, db_session) -> FakeZot:
    fake = FakeZot()
    await enable_registry(db_session)
    monkeypatch.setattr(get_settings(), "registry_host", "registry.hegemony.internal")
    set_registry_settings(monkeypatch, backend_url=BACKEND, token_key=TOKEN_KEY)
    monkeypatch.setattr(
        images_router,
        "backend_client",
        lambda: ZotClient(BACKEND, signer=SIGNER, transport=httpx.MockTransport(fake.handler)),
    )
    return fake


@pytest_asyncio.fixture
async def shared_org(db_session) -> Organization:
    org = Organization(
        id=uuid4(), slug="shared", name="Shared Standards", is_active=True, is_shared=True
    )
    db_session.add(org)
    await db_session.commit()
    return org


async def _audit_rows(db_session) -> list[AuditLog]:
    result = await db_session.execute(
        select(AuditLog).where(AuditLog.resource_type == CONTAINER_IMAGE).order_by(AuditLog.ts)
    )
    return list(result.scalars())


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_names_split_into_a_namespace_and_a_path() -> None:
    assert split_namespace("orgs/acme/ghcr.io/x/y") == ("orgs/acme", "ghcr.io/x/y")
    assert split_namespace("global/tools/net") == ("global", "tools/net")
    assert split_namespace("orgs/acme") is None
    assert split_namespace("global") is None
    assert split_namespace("elsewhere/x") is None


def test_origin_is_read_from_the_path() -> None:
    assert origin_of("ghcr.io/srl-labs/clab").model_dump() == {
        "kind": "cache",
        "upstream": "ghcr.io/srl-labs/clab",
    }
    assert origin_of("registry.example.com_5000/team/tool").upstream == (
        "registry.example.com:5000/team/tool"
    )
    assert origin_of("localhost_5000/x").upstream == "localhost:5000/x"
    assert origin_of("tools/net").model_dump() == {"kind": "image", "upstream": None}
    assert origin_of("foo_bar/tool").kind == "image"


def test_zot_timestamps_parse_and_the_zero_time_is_none() -> None:
    assert parse_time("2026-10-01T09:00:00.123456789Z") == datetime(
        2026, 10, 1, 9, 0, 0, 123456, tzinfo=UTC
    )
    assert parse_time("2026-10-01T09:00:00Z") == datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
    assert parse_time("0001-01-01T00:00:00Z") is None
    # What zot 2.1 answers for an image nobody pulled.
    assert parse_time("1970-01-01T00:00:00Z") is None
    assert parse_time(None) is None
    assert parse_time("yesterday") is None


# ---------------------------------------------------------------------------
# Reading (auth disabled: the dev principal is a platform admin in the default org)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_routes_do_not_exist_while_the_extension_is_off(api_client) -> None:
    answer = await api_client.get("/images/namespaces")
    assert answer.status_code == 404, answer.text
    assert answer.json()["detail"] == "The Container registry extension is not enabled"
    listed = await api_client.get("/images/repositories", params={"namespace": "global"})
    assert listed.status_code == 404
    usage = await api_client.get("/platform/images/usage")
    assert usage.status_code == 404


@pytest.mark.asyncio
async def test_a_missing_token_key_is_a_503(api_client, db_session, monkeypatch) -> None:
    await enable_registry(db_session)
    set_registry_settings(monkeypatch, token_key="")
    answer = await api_client.get("/images/namespaces")
    assert answer.status_code == 503, answer.text
    assert "token signing key" in answer.json()["detail"]


@pytest.mark.asyncio
async def test_namespaces_count_what_each_prefix_holds(api_client, zot, shared_org) -> None:
    answer = await api_client.get("/images/namespaces")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["registry_host"] == "registry.hegemony.internal"
    by_key = {entry["namespace"]: entry for entry in body["namespaces"]}
    assert [entry["kind"] for entry in body["namespaces"]] == ["organization", "shared", "global"]
    # The empty repository is not counted; the other organization's is not visible.
    assert by_key["orgs/default"]["repository_count"] == 3
    assert by_key["orgs/default"]["size_bytes"] == 129_000_000 + 5_000 + 7_000
    assert by_key["orgs/shared"] == {
        "namespace": "orgs/shared",
        "kind": "shared",
        "label": "Shared Standards",
        "repository_count": 1,
        "size_bytes": 3_000_000,
        "can_manage": False,
    }
    assert by_key["global"]["can_manage"] is True  # the dev principal is a platform admin
    assert by_key["orgs/default"]["can_manage"] is True
    assert "orgs/org-b" not in by_key


@pytest.mark.asyncio
async def test_the_listing_pages_the_catalog_and_signs_each_search_for_its_page(
    monkeypatch,
) -> None:
    """zot's search sees only the repositories the token names, so the list
    comes from the catalog, page by page, and each search token names its page."""
    fake = FakeZot()
    monkeypatch.setattr(container_images, "_PAGE_SIZE", 3)
    client = ZotClient(BACKEND, signer=SIGNER, transport=httpx.MockTransport(fake.handler))
    names = sorted(fake.repos)

    listed = [repo.name for repo in await client.list_repositories()]

    assert listed == names
    # One catalog request without a page size: zot walks its storage per page.
    assert fake.catalog_requests == [{}]
    assert fake.search_grants == [set(names[i : i + 3]) for i in range(0, len(names), 3)]
    detail = await client.repository(TOOLS)
    assert detail is not None and [tag.tag for tag in detail.tags] == ["1.0"]
    assert fake.search_grants[-1] == {TOOLS}


@pytest.mark.asyncio
async def test_a_catalog_zot_pages_anyway_is_followed_to_the_end() -> None:
    fake = FakeZot()
    fake.catalog_page = 2
    client = ZotClient(BACKEND, signer=SIGNER, transport=httpx.MockTransport(fake.handler))

    assert await client.catalog() == sorted(fake.repos)
    assert len(fake.catalog_requests) == 4
    assert fake.catalog_requests[1]["last"] == sorted(fake.repos)[1]


@pytest.mark.asyncio
async def test_without_a_signer_the_listing_pages_the_unfiltered_search(monkeypatch) -> None:
    """zot without authentication filters nothing, so the search is paged by offset."""
    fake = FakeZot()
    fake.open = True
    monkeypatch.setattr(container_images, "_PAGE_SIZE", 3)
    client = ZotClient(BACKEND, transport=httpx.MockTransport(fake.handler))

    listed = [repo.name for repo in await client.list_repositories()]

    assert listed == sorted(fake.repos)


@pytest.mark.asyncio
async def test_a_catalog_answer_without_repositories_is_a_backend_error() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errors": []})

    client = ZotClient(BACKEND, signer=SIGNER, transport=httpx.MockTransport(broken))
    with pytest.raises(container_images.RegistryBackendError):
        await client.list_repositories()


@pytest.mark.asyncio
async def test_repositories_carry_origin_and_tag_counts(api_client, zot) -> None:
    answer = await api_client.get("/images/repositories", params={"namespace": "orgs/default"})
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert (body["namespace"], body["kind"], body["can_manage"]) == (
        "orgs/default",
        "organization",
        True,
    )
    rows = {row["name"]: row for row in body["items"]}
    assert list(rows) == sorted(rows)
    assert EMPTY not in rows
    clab = rows[CLAB]
    assert clab["path"] == "ghcr.io/srl-labs/clab"
    assert clab["origin"] == {"kind": "cache", "upstream": "ghcr.io/srl-labs/clab"}
    assert clab["tag_count"] == 2
    assert clab["size_bytes"] == 129_000_000
    assert clab["pull_count"] == 3
    assert rows[TOOLS]["origin"] == {"kind": "image", "upstream": None}
    assert rows[PORTED]["origin"]["upstream"] == "registry.example.com:5000/team/tool"


@pytest.mark.asyncio
async def test_another_organizations_namespace_is_not_visible(api_client, zot) -> None:
    listed = await api_client.get("/images/repositories", params={"namespace": "orgs/org-b"})
    assert listed.status_code == 403, listed.text
    detail = await api_client.get("/images/repository", params={"name": OTHER})
    assert detail.status_code == 403
    # A name outside every namespace, or not a repository name at all, is a 404.
    for name in ("elsewhere/tool", "Orgs/Default/x", "orgs/default", ""):
        assert (
            await api_client.get("/images/repository", params={"name": name})
        ).status_code == 404


@pytest.mark.asyncio
async def test_repository_detail_lists_tags_with_the_cache_key_last(api_client, zot) -> None:
    answer = await api_client.get("/images/repository", params={"name": CLAB})
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["namespace"] == "orgs/default"
    assert body["origin"]["upstream"] == "ghcr.io/srl-labs/clab"
    assert body["can_manage"] is True
    assert [tag["tag"] for tag in body["tags"]] == ["0.77.0", CLAB_KEY]
    human, key = body["tags"]
    # Each tag says what the page's buttons need: where it is, whether the caller manages it.
    assert (human["repository"], human["namespace"], human["can_manage"]) == (
        CLAB,
        "orgs/default",
        True,
    )
    assert human["digest"] == key["digest"] == CLAB_DIGEST
    assert human["is_cache_key"] is False and key["is_cache_key"] is True
    assert human["platforms"] == ["linux/amd64"]
    assert human["pushed_at"].startswith("2026-10-01T09:00:00.123456")
    assert human["last_pulled_at"].startswith("2026-10-01T23:15:11")
    assert key["last_pulled_at"] is None
    assert human["pull_count"] == 3
    missing = await api_client.get("/images/repository", params={"name": EMPTY})
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_the_shared_and_global_namespaces_are_readable(api_client, zot, shared_org) -> None:
    for namespace, name in (("orgs/shared", SHARED_ALPINE), ("global", GLOBAL_ALPINE)):
        listed = await api_client.get("/images/repositories", params={"namespace": namespace})
        assert listed.status_code == 200, listed.text
        assert [row["name"] for row in listed.json()["items"]] == [name]
        detail = await api_client.get("/images/repository", params={"name": name})
        assert detail.status_code == 200, detail.text
    shared = await api_client.get("/images/repository", params={"name": SHARED_ALPINE})
    assert shared.json()["can_manage"] is False
    assert all(tag["can_manage"] is False for tag in shared.json()["tags"])


@pytest.mark.asyncio
async def test_the_pages_read_what_the_answers_carry(api_client, zot, shared_org) -> None:
    """The extension's pages are data: every key they read must be in the answers."""
    namespaces = await api_client.get("/images/namespaces")
    assert_page_reads_the_answer("images", namespaces.json(), {})
    for namespace in ("orgs/default", "orgs/shared", "global"):
        params = {"namespace": namespace}
        listed = await api_client.get("/images/repositories", params=params)
        assert_page_reads_the_answer("repositories", listed.json(), params)
    for name in (CLAB, SHARED_ALPINE, GLOBAL_ALPINE):
        params = {"name": name}
        detail = await api_client.get("/images/repository", params=params)
        assert_page_reads_the_answer("repository", detail.json(), params)
    usage = await api_client.get("/platform/images/usage")
    assert_page_reads_the_answer("usage", usage.json(), {})


def test_the_web_apps_test_draws_the_declared_pages() -> None:
    """e2e/registry-extension.spec.ts draws the pages from this file; it must be current."""
    assert WEB_FIXTURE.read_text(encoding="utf-8") == web_fixture(), (
        "Regenerate it: uv run python -m tests.api.registry_extension"
    )


# ---------------------------------------------------------------------------
# Deleting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deleting_a_tag_leaves_the_other_tags_of_the_image(
    api_client, zot, db_session
) -> None:
    answer = await api_client.delete(
        "/images/repository/tag", params={"name": CLAB, "tag": "0.77.0"}
    )
    assert answer.status_code == 204, answer.text
    assert zot.deleted == [(CLAB, "0.77.0")]
    assert list(zot.repos[CLAB]) == [CLAB_KEY]
    (row,) = await _audit_rows(db_session)
    assert row.event_type == "entity.deleted"
    assert row.action == "delete"
    assert row.resource_id == CLAB
    assert row.resource_name == f"{CLAB}:0.77.0"
    assert row.details_json["before"]["digest"] == CLAB_DIGEST
    again = await api_client.delete(
        "/images/repository/tag", params={"name": CLAB, "tag": "0.77.0"}
    )
    assert again.status_code == 404


@pytest.mark.asyncio
async def test_deleting_a_repository_removes_every_manifest(api_client, zot, db_session) -> None:
    answer = await api_client.delete("/images/repository", params={"name": CLAB})
    assert answer.status_code == 204, answer.text
    # Both tags point at one manifest: one delete by digest takes them both.
    assert zot.deleted == [(CLAB, CLAB_DIGEST)]
    assert zot.repos[CLAB] == {}
    (row,) = await _audit_rows(db_session)
    assert row.resource_id == CLAB
    assert sorted(row.details_json["before"]["tags"]) == sorted(["0.77.0", CLAB_KEY])
    gone = await api_client.get("/images/repository", params={"name": CLAB})
    assert gone.status_code == 404
    missing = await api_client.delete("/images/repository", params={"name": EMPTY})
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_a_repository_another_client_already_deleted_is_a_404(
    api_client, zot, db_session
) -> None:
    """zot answers 404 to every digest: nothing was removed, so nothing is recorded."""
    zot.vanished = True
    answer = await api_client.delete("/images/repository", params={"name": CLAB})
    assert answer.status_code == 404, answer.text
    assert zot.deleted == []
    assert await _audit_rows(db_session) == []


@pytest.mark.asyncio
async def test_only_the_active_organizations_images_are_deleted_from_its_routes(
    api_client, zot, shared_org
) -> None:
    other = await api_client.delete("/images/repository", params={"name": OTHER})
    assert other.status_code == 403
    shared = await api_client.delete("/images/repository", params={"name": SHARED_ALPINE})
    assert shared.status_code == 403
    global_image = await api_client.delete("/images/repository", params={"name": GLOBAL_ALPINE})
    assert global_image.status_code == 403
    assert "platform admins" in global_image.json()["detail"]
    assert zot.deleted == []
    # From within the shared organization, its namespace is the own one.
    headers = {"X-Org-Id": "shared"}
    own = await api_client.delete(
        "/images/repository/tag", params={"name": SHARED_ALPINE, "tag": "3.20"}, headers=headers
    )
    assert own.status_code == 204, own.text


@pytest.mark.asyncio
async def test_global_images_are_deleted_through_the_platform_routes(
    api_client, zot, db_session
) -> None:
    wrong = await api_client.delete("/platform/images/repository", params={"name": CLAB})
    assert wrong.status_code == 403
    tag = await api_client.delete(
        "/platform/images/repository/tag", params={"name": GLOBAL_ALPINE, "tag": "3.20"}
    )
    assert tag.status_code == 204, tag.text
    assert zot.deleted == [(GLOBAL_ALPINE, "3.20")]
    zot.repos[GLOBAL_ALPINE]["3.21"] = _tag("sha256:" + "7" * 64, 10)
    repo = await api_client.delete("/platform/images/repository", params={"name": GLOBAL_ALPINE})
    assert repo.status_code == 204, repo.text
    rows = await _audit_rows(db_session)
    assert [row.resource_name for row in rows] == [f"{GLOBAL_ALPINE}:3.20", GLOBAL_ALPINE]
    assert all(row.org_id is None for row in rows)


@pytest.mark.asyncio
async def test_usage_groups_every_namespace_for_the_platform(api_client, zot, shared_org) -> None:
    answer = await api_client.get("/platform/images/usage")
    assert answer.status_code == 200, answer.text
    rows = answer.json()
    assert [row["namespace"] for row in rows] == [
        "global",
        "orgs/default",
        "orgs/org-b",
        "orgs/shared",
    ]
    assert rows[0] == {
        "namespace": "global",
        "kind": "global",
        "label": "Global",
        "repository_count": 1,
        "size_bytes": 3_000_000,
    }
    by_key = {row["namespace"]: row for row in rows}
    assert by_key["orgs/default"]["repository_count"] == 3
    assert by_key["orgs/shared"]["kind"] == "shared"
    assert by_key["orgs/org-b"]["kind"] == "organization"


# ---------------------------------------------------------------------------
# zot misbehaving
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unreachable_registry_is_a_503(api_client, zot, monkeypatch) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(
        images_router,
        "backend_client",
        lambda: ZotClient(BACKEND, signer=SIGNER, transport=httpx.MockTransport(refuse)),
    )
    for call in (
        api_client.get("/images/namespaces"),
        api_client.get("/images/repository", params={"name": CLAB}),
        api_client.delete("/images/repository", params={"name": CLAB}),
    ):
        answer = await call
        assert answer.status_code == 503, answer.text
        assert "not reachable" in answer.json()["detail"]


@pytest.mark.asyncio
async def test_a_registry_that_answers_wrongly_is_a_502(api_client, zot) -> None:
    zot.search_status = 500
    answer = await api_client.get("/images/namespaces")
    assert answer.status_code == 502, answer.text
    assert "answered with an error" in answer.json()["detail"]


# ---------------------------------------------------------------------------
# Roles, with authentication on
# ---------------------------------------------------------------------------


async def _pat(db_session, *, scopes: list[str], org_id) -> str:
    plaintext, token_hash, display = pat_svc.generate_token()
    db_session.add(
        PersonalAccessToken(
            id=uuid4(),
            org_id=org_id,
            user_username="bot",
            name="test",
            token_hash=token_hash,
            display_prefix=display,
            scopes=scopes,
            issued_by_username="admin",
        )
    )
    await db_session.commit()
    return plaintext


def _as(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Org-Id": "default"}


@pytest.mark.asyncio
async def test_a_viewer_browses_and_an_organization_admin_deletes_but_not_globally(
    api_client, zot, db_session, default_org, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "auth_disabled", False)
    viewer = await _pat(db_session, scopes=["viewer"], org_id=default_org.id)
    admin = await _pat(db_session, scopes=["admin"], org_id=default_org.id)
    platform_admin = await _pat(db_session, scopes=["admin"], org_id=None)

    seen = await api_client.get("/images/namespaces", headers=_as(viewer))
    assert seen.status_code == 200, seen.text
    by_key = {entry["namespace"]: entry for entry in seen.json()["namespaces"]}
    assert by_key["orgs/default"]["can_manage"] is False
    assert by_key["global"]["can_manage"] is False
    refused = await api_client.delete(
        "/images/repository", params={"name": TOOLS}, headers=_as(viewer)
    )
    assert refused.status_code == 403

    seen = await api_client.get("/images/namespaces", headers=_as(admin))
    by_key = {entry["namespace"]: entry for entry in seen.json()["namespaces"]}
    assert by_key["orgs/default"]["can_manage"] is True
    assert by_key["global"]["can_manage"] is False
    deleted = await api_client.delete(
        "/images/repository", params={"name": TOOLS}, headers=_as(admin)
    )
    assert deleted.status_code == 204, deleted.text
    not_global = await api_client.delete(
        "/platform/images/repository", params={"name": GLOBAL_ALPINE}, headers=_as(admin)
    )
    assert not_global.status_code == 403, not_global.text
    usage = await api_client.get("/platform/images/usage", headers=_as(admin))
    assert usage.status_code == 403

    allowed = await api_client.delete(
        "/platform/images/repository",
        params={"name": GLOBAL_ALPINE},
        headers=_as(platform_admin),
    )
    assert allowed.status_code == 204, allowed.text
    usage = await api_client.get("/platform/images/usage", headers=_as(platform_admin))
    assert usage.status_code == 200
