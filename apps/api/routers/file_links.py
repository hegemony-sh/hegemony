# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Download links for file-repository files: issuing them to steps, serving them.

A running step asks the internal API for a link to one file
(``services.open_file_download`` in the step SDK) and hands it to a target,
which fetches ``/dl/<token>/<filename>`` with no other credential.
:mod:`apps.api.services.file_links` decides who gets a link and what a link
opens.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..internal_idempotency import no_store
from ..schemas import DateTimeUTC
from ..services import file_links as service
from ..services.file_refs import FileRef, FileRefError, parse_file_ref
from .repositories import stream_stored_file

logger = logging.getLogger(__name__)

internal_router = APIRouter(prefix="/internal", tags=["internal"])
download_router = APIRouter(prefix=service.DOWNLOAD_PATH_PREFIX, tags=["files"])

_FILE_LINK_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"description": "Run, step run or file not found"},
    409: {"description": "The run or the step has ended"},
}


#: Longest repository or path text a request may carry before it is trimmed.
#: :func:`parse_file_ref` applies the exact limits to the trimmed text, so a
#: valid path with a leading slash is not refused here.
_RAW_TEXT_LIMIT = 2048


class FileLinkRequest(BaseModel):
    """A step's request for a download link: the step run calling, the file and for how long.

    The file is named by its id, or by its repository's name and its path
    (``folder/file-name``): one or the other.
    """

    step_run_id: UUID
    file_id: UUID | None = Field(
        default=None, description="The file-repository file the link serves, by id"
    )
    repository: str | None = Field(
        default=None,
        # A loose bound: the exact limits apply once the name is trimmed.
        max_length=_RAW_TEXT_LIMIT,
        description="Name of the file repository holding the file (with path)",
    )
    path: str | None = Field(
        default=None,
        max_length=_RAW_TEXT_LIMIT,
        description="The file's folder and name in the repository, e.g. firmware/image.bin",
    )
    ttl_seconds: int = Field(
        default=service.DEFAULT_TTL_SECONDS,
        ge=service.MIN_TTL_SECONDS,
        le=service.MAX_TTL_SECONDS,
        description="How long a download may be started through the link",
    )

    @model_validator(mode="after")
    def _one_way_to_name_the_file(self) -> FileLinkRequest:
        by_ref = self.repository is not None or self.path is not None
        if by_ref and self.file_id is not None:
            raise ValueError("name the file by file_id or by repository and path, not both")
        if not by_ref and self.file_id is None:
            raise ValueError("name the file by file_id or by repository and path")
        if by_ref and (not self.repository or not self.path):
            raise ValueError("repository and path go together")
        return self

    def file_ref(self) -> FileRef | None:
        """The reference the request names the file by, or None for an id."""
        if self.file_id is not None:
            return None
        return parse_file_ref({"repository": self.repository, "path": self.path})


class FileLinkResponse(BaseModel):
    """A download link issued to a step.

    ``path`` is the download route with the token and the file name. ``url``
    is where the target downloads the file: the repository's direct download
    address when it names one (``direct`` is then true), else ``path`` on the
    address targets reach the API at, or null when the deployment names none
    (``HEGEMONY_API_EXTERNAL_URL``).
    """

    token_id: UUID
    path: str
    url: str | None
    file_id: UUID
    filename: str
    size_bytes: int
    sha256: str
    md5: str | None
    expires_at: DateTimeUTC
    repository: str = Field(description="Name of the file repository holding the file")
    repository_id: UUID | None = None
    file_path: str = Field(
        description=(
            "The file's folder and name, as a file reference names it "
            "(``path`` is the download route's path). Empty when the repository "
            "name and this path would name another file (or more than one) for "
            "the run's organization, so that a later step does not take them "
            "as a reference to this one"
        ),
    )
    folder: str = Field(description="The file's folder; empty for the repository root")
    content_type: str | None = None
    sha512: str | None = None
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "The file's attributes, under their name from before tags and attributes; "
            "older workers read only this"
        ),
    )
    tags: dict[str, str] = Field(default_factory=dict, description="The file's key=value tags")
    attributes: dict[str, Any] = Field(default_factory=dict, description="The file's attributes")
    direct: bool = Field(
        default=False,
        description=(
            "True when url is the repository's direct download address: served "
            "without the API and without a login"
        ),
    )


@internal_router.post(
    "/runs/{run_id}/file-links",
    dependencies=[Depends(no_store)],  # the answer holds a credential
    response_model=FileLinkResponse,
    responses=_FILE_LINK_RESPONSES,
)
async def open_file_link(
    run_id: UUID, payload: FileLinkRequest, db: AsyncSession = Depends(get_db)
) -> FileLinkResponse:
    """Issue a running step a download link for one file its organization may read."""
    try:
        ref = payload.file_ref()
    except FileRefError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        link = await service.open_link(
            db,
            run_id,
            payload.step_run_id,
            payload.file_id,
            ref=ref,
            ttl_seconds=payload.ttl_seconds,
        )
    except service.FileLinkError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return FileLinkResponse(
        token_id=link.token_id,
        path=link.path,
        url=link.url,
        file_id=link.file_id,
        filename=link.filename,
        size_bytes=link.size_bytes,
        sha256=link.sha256,
        md5=link.md5,
        expires_at=link.expires_at,
        repository=link.repository,
        repository_id=link.repository_id,
        file_path=link.file_path,
        folder=link.folder,
        content_type=link.content_type,
        sha512=link.sha512,
        metadata=link.metadata or {},
        tags=link.tags or {},
        attributes=link.attributes or {},
        direct=link.direct,
    )


@internal_router.delete(
    "/runs/{run_id}/file-links/{token_id}",
    status_code=204,
    responses={204: {"description": "Revoked (or already revoked, or not a link of this run)"}},
)
async def close_file_link(
    run_id: UUID, token_id: UUID, db: AsyncSession = Depends(get_db)
) -> Response:
    """End a download link once the step is done with it. Idempotent."""
    await service.close_link(db, run_id, token_id)
    return Response(status_code=204)


@download_router.get(
    "/{token}/{filename}",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"application/octet-stream": {}}, "description": "The file's bytes"},
        404: {"description": "The link does not work (unknown, expired, revoked, wrong name)"},
    },
)
async def download_by_link(
    token: str,
    filename: str,
    # Function scope: the session is closed when this function returns, before
    # the body is streamed. A software image can take an hour to download, and
    # the stream itself reads the object store only, so it must not hold a
    # database connection for that long.
    db: AsyncSession = Depends(get_db, scope="function"),
) -> StreamingResponse:
    """Stream the file a download link opens. The token in the path is the only credential.

    No query string and no redirect, for HTTP clients that handle neither (a
    network device's ``copy http://...``). Every failure answers the same 404,
    a file whose object is missing or whose repository cannot be reached
    included: the caller is anonymous, and the reason is in the log.
    """
    stored = await service.resolve_download(db, token, filename)
    if stored is None:
        raise HTTPException(status_code=404, detail="Not found")
    try:
        response = await stream_stored_file(stored, db)
    except HTTPException as exc:
        logger.warning(
            "File %s cannot be served through a download link: HTTP %s: %s",
            stored.id,
            exc.status_code,
            exc.detail,
            extra={"file_id": str(stored.id), "status_code": exc.status_code},
        )
        raise HTTPException(status_code=404, detail="Not found") from exc
    # The token decides each request: a cache in between must not answer for it
    # once the link is revoked or expired.
    response.headers["Cache-Control"] = "private, no-store"
    return response
