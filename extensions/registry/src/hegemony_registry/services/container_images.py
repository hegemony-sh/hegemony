# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Container Images pages' view of the platform registry: zot, read directly.

The pages list namespaces, repositories and tags with sizes, timestamps and
pull counts, and delete tags or whole repositories. zot answers all of that
with bearer tokens the API signs for itself
(:mod:`hegemony_registry.services.registry_tokens`): one for the catalog and
extension paths, which no step token ever carries, and one per repository
for a delete, which steps are never granted either. Sizes, timestamps and
pull counts come from zot's search extension (a GraphQL endpoint); deletes
use the distribution API.

zot's search answers only for the repositories the token grants pull on by
exact name (a token with no repository grant sees none, and zot takes no
wildcard), so the client first lists the names from the catalog
(``/v2/_catalog``, which a token with the empty name reads in full) and
signs each search request for the names it asks about, a page at a time.

Image import and export (:mod:`hegemony_registry.services.image_transfers`) use the
distribution API too, with a token per request for the one repository: pull
to read manifests and stream blobs, push to upload blobs (one monolithic
``PUT`` each, streamed) and put manifests. zot takes the action from the
method, so a ``HEAD`` for a blob that may already be there needs pull.

The client raises :class:`RegistryBackendUnavailable` when zot cannot be
reached and :class:`RegistryBackendError` when it answers with something
other than what was asked for; the router turns those into 503 and 502.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterable, AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from .oci_archive import MANIFEST_TYPES, MAX_MANIFEST_BYTES, digest_of, is_digest, matches_digest
from .registry_tokens import API_SUBJECT, CATALOG_ACCESS, Access, TokenSigner, repository_access

#: zot's search extension (GraphQL), relative to the registry base URL.
SEARCH_PATH = "/v2/_zot/ext/search"
#: The distribution API's repository list, relative to the registry base URL.
CATALOG_PATH = "/v2/_catalog"

#: Repositories per page when listing: the catalog page, and the names one
#: search token grants (each adds about a hundred bytes to its header).
_PAGE_SIZE = 200
#: Repositories whose tag lists are asked for in one GraphQL document.
_TAG_BATCH = 50

_TIMEOUT = httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=5.0)
#: For blob uploads and downloads: zot may take minutes to finish storing a
#: large blob in the bucket after the last byte arrived.
_TRANSFER_TIMEOUT = httpx.Timeout(connect=5.0, read=600.0, write=120.0, pool=5.0)
#: Every manifest type an export reads (the Accept header of a manifest GET).
MANIFEST_ACCEPT = ", ".join(sorted(MANIFEST_TYPES))

# The copy's key tag, sha256_<upstream digest>. An underscore: sha256-<hex> is
# the OCI referrers-tag shape, which zot keeps out of its index entirely.
_CACHE_KEY_TAG = re.compile(r"^sha256_[0-9a-f]{64}$")
_FRACTION = re.compile(r"(\.\d{1,6})\d*")
#: What zot reports for a time it never recorded; Go's zero time is earlier still.
_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class RegistryBackendUnavailable(Exception):
    """zot could not be reached."""


class RegistryBackendError(Exception):
    """zot answered, but not with what was asked for."""


@dataclass(frozen=True, slots=True)
class ImageTag:
    """One tag of a repository as zot serves it."""

    tag: str
    digest: str
    media_type: str | None
    size_bytes: int | None
    pushed_at: datetime | None
    last_pulled_at: datetime | None
    pull_count: int
    platforms: list[str] = field(default_factory=list)

    @property
    def is_cache_key(self) -> bool:
        """Whether the tag is the cache's key tag, named after the upstream digest."""
        return bool(_CACHE_KEY_TAG.match(self.tag))


@dataclass(frozen=True, slots=True)
class RegistryManifest:
    """A manifest or index as zot serves it: its exact bytes, type and digest."""

    digest: str
    media_type: str
    body: bytes


def _zot_error(response: httpx.Response) -> str:
    """zot's own error message (the distribution API's errors list), for messages."""
    try:
        body = response.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return response.text[:200]
    errors = body.get("errors") if isinstance(body, dict) else None
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        first = errors[0]
        return f"{first.get('code', '')}: {first.get('message', '')}".strip(": ")[:300]
    return response.text[:200]


@dataclass(frozen=True, slots=True)
class RepositorySummary:
    """A repository in zot's listing."""

    name: str
    size_bytes: int | None
    last_updated: datetime | None
    pull_count: int
    has_images: bool


@dataclass(frozen=True, slots=True)
class RepositoryDetail:
    """A repository with its tags."""

    name: str
    size_bytes: int | None
    last_updated: datetime | None
    pull_count: int
    tags: list[ImageTag]


def parse_time(value: object) -> datetime | None:
    """A zot timestamp as an aware datetime; None when missing or zero.

    zot reports a time it never recorded (an image nobody pulled) as the
    Unix epoch (``1970-01-01T00:00:00Z``), or as Go's zero time.
    """
    if not isinstance(value, str) or not value:
        return None
    text = _FRACTION.sub(r"\1", value.strip())
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    if parsed <= _UNIX_EPOCH:
        return None
    return parsed


def _size(value: object) -> int | None:
    # zot sends sizes as strings (its schema has no 64-bit integer).
    if value is None:
        return None
    try:
        return int(str(value))
    except ValueError:
        return None


def _count(value: object) -> int:
    return value if isinstance(value, int) else 0


def _summary(entry: dict[str, Any]) -> RepositorySummary:
    """One ``RepoListWithNewestImage`` result as the pages show it."""
    return RepositorySummary(
        name=str(entry["Name"]),
        size_bytes=_size(entry.get("Size")),
        last_updated=parse_time(entry.get("LastUpdated")),
        pull_count=_count(entry.get("DownloadCount")),
        has_images=bool(entry.get("NewestImage")),
    )


_REPO_LIST_QUERY = """
query ($limit: Int!, $offset: Int!) {
  RepoListWithNewestImage(
    requestedPage: {limit: $limit, offset: $offset, sortBy: ALPHABETIC_ASC}
  ) {
    Page { TotalCount ItemCount }
    Results {
      Name
      Size
      LastUpdated
      DownloadCount
      NewestImage { Tag }
    }
  }
}
"""

_REPO_INFO_QUERY = """
query ($repo: String!) {
  ExpandedRepoInfo(repo: $repo) {
    Summary { Name Size LastUpdated DownloadCount }
    Images {
      Tag
      Digest
      MediaType
      Size
      DownloadCount
      PushTimestamp
      LastPullTimestamp
      Manifests { Platform { Os Arch } }
    }
  }
}
"""


class ZotClient:
    """What the pages need from zot, over its own HTTP API."""

    def __init__(
        self,
        base_url: str,
        *,
        signer: TokenSigner | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._signer = signer
        self._transport = transport

    def _auth(self, access: Access) -> dict[str, str]:
        """A fresh bearer token for one request; nothing when zot runs without auth."""
        if self._signer is None:
            return {}
        token, _issued, _expires = self._signer.issue(subject=API_SUBJECT, access=[access])
        return {"Authorization": f"Bearer {token}"}

    def _client(self, timeout: httpx.Timeout = _TIMEOUT) -> httpx.AsyncClient:
        # trust_env=False: the platform containers may carry proxy variables
        # that must never intercept traffic to a stack-internal service.
        return httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
            transport=self._transport,
        )

    def _search_auth(self, repositories: list[str]) -> dict[str, str]:
        """A token for the search extension that sees exactly ``repositories``.

        The empty name with push is what the extension path itself needs (a
        POST); pull on each name is what zot filters the answer by.
        """
        if self._signer is None:
            return {}
        access = [CATALOG_ACCESS, *(repository_access(name, "pull") for name in repositories)]
        token, _issued, _expires = self._signer.issue(subject=API_SUBJECT, access=access)
        return {"Authorization": f"Bearer {token}"}

    async def catalog(self) -> list[str]:
        """Every repository name zot holds, from the catalog.

        One request without a page size: zot walks its storage from the root
        for every catalog page, so asking page by page costs a walk per page.
        A ``Link`` to a next page is still followed, should zot send one.
        """
        names: list[str] = []
        params: dict[str, str | int] = {}
        try:
            async with self._client() as client:
                while True:
                    response = await client.get(
                        CATALOG_PATH,
                        params=params,
                        headers=self._auth(Access(name="", actions=("pull",))),
                    )
                    if response.status_code != 200:
                        raise RegistryBackendError(
                            f"{self._base_url}{CATALOG_PATH} answered HTTP {response.status_code}"
                        )
                    try:
                        body = response.json()
                    except json.JSONDecodeError as exc:
                        raise RegistryBackendError("zot's catalog answer is not JSON") from exc
                    page = body.get("repositories") if isinstance(body, dict) else None
                    if not isinstance(page, list):
                        raise RegistryBackendError("zot's catalog answer has no repositories")
                    page_names = [name for name in page if isinstance(name, str) and name]
                    names.extend(page_names)
                    # zot links the next page while more remain; its last entry is the cursor.
                    if "next" not in response.links or not page_names:
                        break
                    params = {"n": len(page_names), "last": page_names[-1]}
        except httpx.HTTPError as exc:
            raise RegistryBackendUnavailable(f"{self._base_url}: {exc}"[:300]) from exc
        return sorted(set(names))

    async def _graphql(
        self, query: str, variables: dict[str, Any], repositories: list[str]
    ) -> dict[str, Any]:
        try:
            async with self._client() as client:
                response = await client.post(
                    SEARCH_PATH,
                    json={"query": query, "variables": variables},
                    headers=self._search_auth(repositories),
                )
        except httpx.HTTPError as exc:
            raise RegistryBackendUnavailable(f"{self._base_url}: {exc}"[:300]) from exc
        if response.status_code != 200:
            raise RegistryBackendError(
                f"{self._base_url}{SEARCH_PATH} answered HTTP {response.status_code}"
            )
        try:
            body = response.json()
        except json.JSONDecodeError as exc:
            raise RegistryBackendError("zot's search answer is not JSON") from exc
        errors = body.get("errors") if isinstance(body, dict) else None
        data = body.get("data") if isinstance(body, dict) else None
        if errors and not data:
            message = errors[0].get("message", "") if isinstance(errors[0], dict) else ""
            raise RegistryBackendError(f"zot's search refused the query: {message}"[:300])
        if not isinstance(data, dict):
            raise RegistryBackendError("zot's search answer has no data")
        return data

    async def list_repositories(self) -> list[RepositorySummary]:
        """Every repository zot knows, with its size, last update and pull count."""
        if self._signer is None:
            # zot without authentication filters nothing: page the search itself.
            return await self._list_repositories_unfiltered()
        found: list[RepositorySummary] = []
        names = await self.catalog()
        for start in range(0, len(names), _PAGE_SIZE):
            batch = names[start : start + _PAGE_SIZE]
            wanted = set(batch)
            data = await self._graphql(_REPO_LIST_QUERY, {"limit": len(batch), "offset": 0}, batch)
            page = data.get("RepoListWithNewestImage") or {}
            found.extend(
                _summary(entry)
                for entry in page.get("Results") or []
                if isinstance(entry, dict) and entry.get("Name") in wanted
            )
        return found

    async def _list_repositories_unfiltered(self) -> list[RepositorySummary]:
        found: list[RepositorySummary] = []
        offset = 0
        while True:
            data = await self._graphql(
                _REPO_LIST_QUERY, {"limit": _PAGE_SIZE, "offset": offset}, []
            )
            page = data.get("RepoListWithNewestImage") or {}
            results = page.get("Results") or []
            found.extend(
                _summary(entry)
                for entry in results
                if isinstance(entry, dict) and entry.get("Name")
            )
            total = _count((page.get("Page") or {}).get("TotalCount"))
            offset += len(results)
            if not results or len(results) < _PAGE_SIZE or (total and offset >= total):
                return found

    async def tag_counts(self, names: list[str]) -> dict[str, int]:
        """How many tags each named repository has, in a few batched queries."""
        counts: dict[str, int] = {}
        for start in range(0, len(names), _TAG_BATCH):
            batch = names[start : start + _TAG_BATCH]
            declarations = ", ".join(f"$r{index}: String!" for index in range(len(batch)))
            fields = " ".join(
                f"r{index}: ImageList(repo: $r{index}) {{ Results {{ Tag }} }}"
                for index in range(len(batch))
            )
            query = f"query ({declarations}) {{ {fields} }}"
            variables = {f"r{index}": name for index, name in enumerate(batch)}
            data = await self._graphql(query, variables, batch)
            for index, name in enumerate(batch):
                results = (data.get(f"r{index}") or {}).get("Results") or []
                counts[name] = len([entry for entry in results if isinstance(entry, dict)])
        return counts

    async def repository(self, name: str) -> RepositoryDetail | None:
        """A repository with its tags, or None when zot has no such repository."""
        data = await self._graphql(_REPO_INFO_QUERY, {"repo": name}, [name])
        info = data.get("ExpandedRepoInfo") or {}
        summary = info.get("Summary") or {}
        images = info.get("Images") or []
        if not summary.get("Name") and not images:
            return None
        tags: list[ImageTag] = []
        for image in images:
            if not isinstance(image, dict) or not image.get("Tag") or not image.get("Digest"):
                continue
            platforms: list[str] = []
            for manifest in image.get("Manifests") or []:
                platform = (manifest or {}).get("Platform") or {}
                os_name, arch = platform.get("Os"), platform.get("Arch")
                if os_name and arch:
                    platforms.append(f"{os_name}/{arch}")
                elif arch:
                    platforms.append(str(arch))
            tags.append(
                ImageTag(
                    tag=str(image["Tag"]),
                    digest=str(image["Digest"]),
                    media_type=image.get("MediaType") or None,
                    size_bytes=_size(image.get("Size")),
                    pushed_at=parse_time(image.get("PushTimestamp")),
                    last_pulled_at=parse_time(image.get("LastPullTimestamp")),
                    pull_count=_count(image.get("DownloadCount")),
                    platforms=sorted(set(platforms)),
                )
            )
        tags.sort(key=lambda entry: (entry.is_cache_key, entry.tag))
        return RepositoryDetail(
            name=str(summary.get("Name") or name),
            size_bytes=_size(summary.get("Size")),
            last_updated=parse_time(summary.get("LastUpdated")),
            pull_count=_count(summary.get("DownloadCount")),
            tags=tags,
        )

    async def delete_reference(self, name: str, reference: str) -> bool:
        """Delete a tag (the tag alone) or a manifest by digest (with every tag of it).

        Returns False when zot has no such reference. Raises
        :class:`RegistryBackendError` when zot refuses the delete, which it
        does for a manifest another one still references.
        """
        try:
            async with self._client() as client:
                response = await client.delete(
                    f"/v2/{name}/manifests/{reference}",
                    headers=self._auth(repository_access(name, "pull", "delete")),
                )
        except httpx.HTTPError as exc:
            raise RegistryBackendUnavailable(f"{self._base_url}: {exc}"[:300]) from exc
        if response.status_code in (200, 202, 204):
            return True
        if response.status_code == 404:
            return False
        raise RegistryBackendError(
            f"zot answered HTTP {response.status_code} to deleting {name}:{reference}"
        )

    # -----------------------------------------------------------------------
    # Import and export: the distribution API
    # -----------------------------------------------------------------------

    def _unreachable(self, exc: Exception) -> RegistryBackendUnavailable:
        return RegistryBackendUnavailable(f"{self._base_url}: {exc}"[:300])

    async def get_manifest(self, name: str, reference: str) -> RegistryManifest | None:
        """A manifest or index by tag or digest, its bytes checked against its digest.

        None when zot has no such reference. The bytes are what zot stores,
        so they hash to the digest every other manifest refers to them by.
        The digest asked for and the one zot names (``Docker-Content-Digest``)
        are each checked with the algorithm they name, SHA-256 or SHA-512;
        the manifest's digest is the one asked for, else the one zot names,
        else the bytes' SHA-256.
        """
        try:
            async with self._client() as client:
                response = await client.get(
                    f"/v2/{name}/manifests/{reference}",
                    headers={
                        "Accept": MANIFEST_ACCEPT,
                        **self._auth(repository_access(name, "pull")),
                    },
                )
        except httpx.HTTPError as exc:
            raise self._unreachable(exc) from exc
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise RegistryBackendError(
                f"zot answered HTTP {response.status_code} to reading {name}:{reference} "
                f"({_zot_error(response)})"
            )
        body = response.content
        if len(body) > MAX_MANIFEST_BYTES:
            raise RegistryBackendError(f"{name}:{reference} is larger than a manifest may be")
        served = response.headers.get("docker-content-digest")
        if served and not matches_digest(body, served):
            raise RegistryBackendError(
                f"zot served {name}:{reference} as {served}, but its bytes do not hash to that"
            )
        if is_digest(reference):
            if not matches_digest(body, reference):
                raise RegistryBackendError(f"zot served other bytes for {name}@{reference}")
            digest = reference
        else:
            digest = served or digest_of(body)
        media_type = response.headers.get("content-type", "").split(";", 1)[0].strip()
        return RegistryManifest(digest=digest, media_type=media_type, body=body)

    async def stream_blob(self, name: str, digest: str) -> AsyncIterator[bytes]:
        """A blob's bytes as zot sends them, never held whole."""
        try:
            async with (
                self._client(_TRANSFER_TIMEOUT) as client,
                client.stream(
                    "GET",
                    f"/v2/{name}/blobs/{digest}",
                    headers=self._auth(repository_access(name, "pull")),
                ) as response,
            ):
                if response.status_code != 200:
                    await response.aread()
                    raise RegistryBackendError(
                        f"zot answered HTTP {response.status_code} to reading blob {digest} of "
                        f"{name} ({_zot_error(response)})"
                    )
                async for chunk in response.aiter_bytes(1024 * 1024):
                    yield chunk
        except httpx.HTTPError as exc:
            raise self._unreachable(exc) from exc

    async def blob_exists(self, name: str, digest: str) -> bool:
        """Whether the repository already holds a blob (a HEAD, so pull)."""
        try:
            async with self._client() as client:
                response = await client.head(
                    f"/v2/{name}/blobs/{digest}",
                    headers=self._auth(repository_access(name, "pull")),
                )
        except httpx.HTTPError as exc:
            raise self._unreachable(exc) from exc
        if response.status_code == 200:
            return True
        if response.status_code == 404:
            return False
        raise RegistryBackendError(
            f"zot answered HTTP {response.status_code} to asking for blob {digest} of {name}"
        )

    async def upload_blob(
        self, name: str, digest: str, size: int, chunks: AsyncIterable[bytes]
    ) -> None:
        """Upload one blob: start an upload session, then one streamed ``PUT`` with its digest.

        zot checks the digest of what arrived against the one named and
        refuses a mismatch; the caller checks it too while it streams.
        """
        access = repository_access(name, "pull", "push")
        try:
            async with self._client(_TRANSFER_TIMEOUT) as client:
                started = await client.post(
                    f"/v2/{name}/blobs/uploads/", headers=self._auth(access)
                )
                if started.status_code != 202 or "location" not in started.headers:
                    raise RegistryBackendError(
                        f"zot answered HTTP {started.status_code} to starting an upload to "
                        f"{name} ({_zot_error(started)})"
                    )
                # The location may be absolute and carry the session's state in
                # its query: keep the path and query, send them to the address
                # the API reaches zot by, and add the digest to the query
                # (httpx's params= would replace it).
                location = httpx.URL(started.headers["location"])
                if location.is_absolute_url:
                    location = httpx.URL(location.raw_path.decode())
                finished = await client.put(
                    location.copy_merge_params({"digest": digest}),
                    content=chunks,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(size),
                        **self._auth(access),
                    },
                )
        except httpx.HTTPError as exc:
            raise self._unreachable(exc) from exc
        if finished.status_code != 201:
            raise RegistryBackendError(
                f"zot answered HTTP {finished.status_code} to uploading blob {digest} to {name} "
                f"({_zot_error(finished)})"
            )

    async def put_manifest(self, name: str, reference: str, media_type: str, body: bytes) -> str:
        """Store a manifest or index under a tag or its digest; returns the digest zot gives it."""
        try:
            async with self._client() as client:
                response = await client.put(
                    f"/v2/{name}/manifests/{reference}",
                    content=body,
                    headers={
                        "Content-Type": media_type,
                        **self._auth(repository_access(name, "pull", "push")),
                    },
                )
        except httpx.HTTPError as exc:
            raise self._unreachable(exc) from exc
        if response.status_code != 201:
            raise RegistryBackendError(
                f"zot answered HTTP {response.status_code} to storing {name}:{reference} "
                f"({_zot_error(response)})"
            )
        return response.headers.get("docker-content-digest") or digest_of(body)
