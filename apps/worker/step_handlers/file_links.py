# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A step's download links to file-repository files: ``open_file_download``, ``open_source_links``.

The worker issues no link itself. The call goes to the internal API, which
checks that the step is running and that its run's organization may read the
file, issues the link and audits it (:mod:`apps.api.services.file_links`).
Here the worker:

- refuses a call outside a step;
- registers the link's token for redaction before the handler sees the link,
  so a target that echoes the address it was told to fetch leaks nothing into
  the step's output, events or artifacts;
- revokes the link when the handler leaves the context (best effort: an
  unused link expires on its own, and the run's end ends it anyway);
- retries both calls on a transient failure (429, 5xx, a dropped connection),
  four attempts with a growing pause, like the worker's other API calls;
- turns the API's answer into the errors the step SDK names: ``LookupError``
  (no such file for this organization), ``ValueError`` (a malformed request),
  ``RuntimeError`` (the API cannot be reached, or the step or run has ended).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx

from packages.core.settings import get_settings

from ..step_run_context import StepRunBinding, current_step_run


@dataclass(frozen=True, slots=True)
class FileDownload:
    """What a handler gets: the step SDK's ``FileDownload``, field for field.

    The worker's own class rather than the SDK's, so that the worker also
    starts with a step SDK from before download links (no handler asks for a
    link then). Handlers read the fields and never check the type.
    """

    file_id: str
    filename: str
    size_bytes: int
    sha256: str
    url: str = field(repr=False)
    worker_url: str = field(repr=False)
    expires_at: str
    md5: str | None = None
    # Where the file is: its repository's name and id, its path there
    # (``folder/file-name``, as a file reference names it) and its folder
    # ("" for the root).
    repository: str = ""
    repository_id: str = ""
    path: str = ""
    folder: str = ""
    content_type: str | None = None
    sha512: str | None = None
    # The file's attributes, under their older name: handlers built for a
    # step SDK before 1.1 read only this.
    metadata: dict[str, Any] = field(default_factory=dict)
    # The file's key=value tags and its attributes (step SDK 1.1). An API
    # older than tags sends neither; its ``metadata`` stands for the attributes.
    tags: dict[str, str] = field(default_factory=dict)
    attributes: dict[str, Any] = field(default_factory=dict)


logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 30.0


def _bound_step() -> StepRunBinding:
    bound = current_step_run()
    if bound is None:
        raise RuntimeError("download links are only available while a step runs")
    return bound


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:300] or f"HTTP {response.status_code}"
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, list):
        problems = []
        for item in detail:
            if isinstance(item, dict):
                where = ".".join(str(part) for part in item.get("loc") or [])
                problems.append(f"{where}: {item.get('msg') or 'invalid'}")
        return "; ".join(problems) or f"HTTP {response.status_code}"
    return str(detail) if detail else f"HTTP {response.status_code}"


def _link_token(path: str) -> str:
    """The token segment of a download path (``/dl/<token>/<filename>``)."""
    parts = path.split("/")
    if len(parts) < 4 or not parts[2]:
        raise RuntimeError("the API answered the link request without a download path")
    return parts[2]


def _file_request(file_id: str | None, repository: str | None, path: str | None) -> dict[str, str]:
    """The part of the link request that names the file: its id, or repository and path."""
    by_ref = repository is not None or path is not None
    if by_ref and file_id is not None:
        raise ValueError("name the file by file_id or by repository and path, not both")
    if by_ref:
        if not isinstance(repository, str) or not repository.strip():
            raise ValueError("repository must be the name of a file repository")
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path must be the file's folder and name in the repository")
        # The path as given: a stored file name may end in a space.
        return {"repository": repository.strip(), "path": path}
    if file_id is None:
        raise ValueError("name the file by file_id or by repository and path")
    try:
        file_uuid = UUID(str(file_id).strip())
    except ValueError as exc:
        raise ValueError("file_id must be the id (a UUID) of a file-repository file") from exc
    return {"file_id": str(file_uuid)}


@asynccontextmanager
async def open_file_download(
    file_id: str | None = None,
    *,
    repository: str | None = None,
    path: str | None = None,
    ttl_seconds: int = 600,
) -> AsyncIterator[FileDownload]:
    """A short-lived download link to one file-repository file for this step.

    The file is named by its id (``file_id``) or by its repository's name and
    its path there (``repository`` and ``path``), as a file reference names it.
    """
    async with _issue_link(file_id, repository=repository, path=path, ttl_seconds=ttl_seconds) as (
        download,
        _link_path,
    ):
        yield download


@asynccontextmanager
async def _issue_link(
    file_id: str | None = None,
    *,
    repository: str | None = None,
    path: str | None = None,
    ttl_seconds: int = 600,
) -> AsyncIterator[tuple[FileDownload, str]]:
    """Issue a link (see :func:`open_file_download`); yield it with its download path."""
    from ..api_utils import (
        _delete_with_transient_retries,
        _post_json_with_transient_retries,
        internal_auth,
    )
    from ..secret_registry import register_step_secrets

    bound = _bound_step()
    file_request = _file_request(file_id, repository, path)
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
        raise ValueError("ttl_seconds must be a whole number of seconds")

    settings = get_settings()
    api_base = settings.api_base_url.rstrip("/")
    links = f"/internal/runs/{bound.run_id}/file-links"
    async with httpx.AsyncClient(
        base_url=api_base, auth=internal_auth(), timeout=_TIMEOUT_SECONDS
    ) as client:
        # The client sets a current service token on every request, retries
        # and the revocation at the step's end included; nothing extra here.
        headers: dict[str, str] = {}
        try:
            # Retried on a transient failure (429, 5xx, a dropped connection),
            # as the worker's other calls to the API are. A retry after an
            # answer that was lost on the way can leave a link nobody holds:
            # it opens one file and expires on its own.
            response = await _post_json_with_transient_retries(
                client,
                links,
                headers=headers,
                payload={
                    "step_run_id": bound.step_run_id,
                    **file_request,
                    "ttl_seconds": ttl_seconds,
                },
                timeout=_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            raise RuntimeError(
                f"the download link could not be requested: {str(exc) or type(exc).__name__}"
            ) from exc
        if response.status_code != 200:
            detail = _detail(response)
            if response.status_code == 404 and "file" in detail.lower():
                raise LookupError(detail)
            if response.status_code in (400, 422):
                raise ValueError(detail)
            raise RuntimeError(f"the download link was refused: {detail}")
        try:
            grant: Any = response.json()
            link_path = str(grant["path"])
            # Before anything else can fail or log: the token is the credential.
            register_step_secrets(_link_token(link_path))
            token_id = str(UUID(str(grant["token_id"])))
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("the API answered the link request with an unexpected body") from exc

        async def _revoke() -> None:
            try:
                revoked = await _delete_with_transient_retries(
                    client, f"{links}/{token_id}", headers=headers, timeout=_TIMEOUT_SECONDS
                )
                problem = (
                    None
                    if revoked.is_success
                    else f"HTTP {revoked.status_code}: {_detail(revoked)}"
                )
            except httpx.HTTPError as exc:
                # A failed service login is a failed revocation, not a failed step.
                problem = str(exc) or type(exc).__name__
            if problem is not None:
                # It expires on its own, and the run's end ends it anyway.
                # Semgrep FP: logs a connection error or the API's status and
                # detail, never the token.
                logger.warning(  # nosemgrep: python-logger-credential-disclosure
                    "Could not revoke a download link early (run_id=%s, step_id=%s): %s",
                    bound.run_id,
                    bound.step_id,
                    problem,
                )

        try:
            download = FileDownload(
                file_id=str(grant["file_id"]),
                filename=str(grant["filename"]),
                size_bytes=int(grant["size_bytes"]),
                sha256=str(grant["sha256"]),
                md5=str(grant["md5"]) if grant.get("md5") else None,
                url=str(grant["url"]) if grant.get("url") else "",
                worker_url=f"{api_base}{link_path}",
                expires_at=str(grant["expires_at"]),
                repository=str(grant.get("repository") or ""),
                repository_id=str(grant.get("repository_id") or ""),
                path=str(grant.get("file_path") or grant["filename"]),
                folder=str(grant.get("folder") or ""),
                content_type=str(grant["content_type"]) if grant.get("content_type") else None,
                sha512=str(grant["sha512"]) if grant.get("sha512") else None,
                metadata=dict(grant.get("metadata") or {}),
                tags={str(key): str(value) for key, value in (grant.get("tags") or {}).items()},
                attributes=dict(
                    grant["attributes"]
                    if grant.get("attributes") is not None
                    else grant.get("metadata") or {}
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            # The link exists by now: end it rather than leave it to expire.
            await _revoke()
            raise RuntimeError("the API answered the link request with an unexpected body") from exc
        # Semgrep FP: logs the token's row id, never the token.
        logger.info(  # nosemgrep: python-logger-credential-disclosure
            "Step %s of run %s got download link %s for file %s (%s)",
            bound.step_id,
            bound.run_id,
            token_id,
            download.file_id,
            download.filename,
        )
        try:
            yield download, link_path
        finally:
            await _revoke()


@dataclass(frozen=True, slots=True)
class SourceLink:
    """A download link a step's container fetches one pinned source file by."""

    file_id: str
    #: The file's path in its source (relative to the source's folder).
    path: str
    url: str = field(repr=False)
    size_bytes: int
    sha256: str
    expires_at: str


@dataclass(frozen=True, slots=True)
class SourceLinks:
    """The links for a file-repository source's files, as its container reaches them.

    ``extra_hosts`` maps the API's host name to its address, for a container
    that cannot resolve the platform's service names (``--add-host``).
    """

    links: list[SourceLink]
    extra_hosts: dict[str, str] = field(default_factory=dict)


def _pinned_file(entry: Any) -> tuple[str, str, str]:
    """``(file id, path, sha256)`` of one pinned file, as the run's sources list it."""
    if not isinstance(entry, dict):
        raise ValueError("each pinned file must be an object with id, path and sha256")
    try:
        file_id = str(UUID(str(entry.get("id"))))
    except ValueError as exc:
        raise ValueError("a pinned file's id must be a file-repository file id") from exc
    path = entry.get("path")
    sha256 = entry.get("sha256")
    if not isinstance(path, str) or not path or not isinstance(sha256, str) or not sha256:
        raise ValueError("a pinned file needs its path and sha256")
    return file_id, path, sha256


@asynccontextmanager
async def open_source_links(
    files: list[dict[str, Any]], *, ttl_seconds: int = 3600
) -> AsyncIterator[SourceLinks]:
    """Download links for a file-repository source's pinned files, for the step's container.

    ``files`` are the pinned files of one source as ``fetch_run_sources``
    lists them (``id``, ``path``, ``sha256``). Each link is issued, audited
    and registered for redaction as :func:`open_file_download`'s is, and
    revoked when the context exits. Its address is on the API as step
    containers reach it (``HEGEMONY_SANDBOX_API_BASE_URL``), the endpoint the
    worker opens in the container's egress policy for a step that takes a
    source by link, never the repository's direct download address. A file
    whose SHA-256 differs from the pinned one (deleted, or replaced since the
    run started) fails the call: the run must not read files other than the
    ones it pinned.
    """
    from .state_backend import _extra_hosts, _host_and_port, sandbox_api_base_url

    pinned = [_pinned_file(entry) for entry in files]
    base = sandbox_api_base_url()
    host, _port = _host_and_port(base)
    async with AsyncExitStack() as stack:
        links: list[SourceLink] = []
        for file_id, path, sha256 in pinned:
            try:
                download, link_path = await stack.enter_async_context(
                    _issue_link(file_id, ttl_seconds=ttl_seconds)
                )
            except LookupError as exc:
                raise RuntimeError(
                    f"pinned file {path!r} is no longer in its repository: {exc}"
                ) from exc
            if download.sha256 != sha256:
                raise RuntimeError(
                    f"pinned file {path!r} changed since the run started "
                    f"(SHA-256 {download.sha256[:12]}, pinned {sha256[:12]})"
                )
            links.append(
                SourceLink(
                    file_id=file_id,
                    path=path,
                    url=f"{base}{link_path}",
                    size_bytes=download.size_bytes,
                    sha256=download.sha256,
                    expires_at=download.expires_at,
                )
            )
        yield SourceLinks(links=links, extra_hosts=await _extra_hosts(host))
