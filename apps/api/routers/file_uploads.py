# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Resumable uploads into a file repository (the tus protocol, version 1.0.0).

A large file sent in one request starts again from zero when the connection
drops. Here the client sends it in chunks instead, and after a drop asks how
much arrived and goes on from there:

- ``POST /file-repositories/{id}/uploads`` starts an upload (``Upload-Length``,
  ``Upload-Metadata``: filename, folder_path, tags, attributes, file_type,
  content_type) and answers 201 with its ``Location``;
- ``HEAD`` or ``GET .../uploads/{upload_id}`` says how many bytes arrived
  (``Upload-Offset``); GET also answers in JSON, with the stored file once
  the upload is finished;
- ``PATCH .../uploads/{upload_id}`` sends the next chunk, from ``Upload-Offset``;
- ``DELETE .../uploads/{upload_id}`` cancels it.

Each chunk becomes one part of an S3 multipart upload at a staging key, so
every chunk but the last must be at least 5 MiB (the store's smallest part).
A chunk is kept only when all of it arrived: after a drop the client sends
that chunk again. When the last chunk arrives the API hashes the object,
stores it under its usual key exactly as a one-request upload would (same
content returns the file already held, a taken name is refused with 409),
and removes the staging object. The browser only talks to the API: no
cross-origin access to the store and no address of the store it must reach.

Unfinished uploads expire after ``HEGEMONY_FILE_UPLOAD_EXPIRY_HOURS`` without
a chunk; the ``file_upload_expiry`` maintenance job discards them and their
parts.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import tempfile
from datetime import UTC, datetime, timedelta
from typing import Any, BinaryIO, cast
from uuid import UUID, uuid4

from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect

from packages.core.settings import get_settings

from ..audit import get_actor_info
from ..auth import CurrentOrg, CurrentPrincipal
from ..db import get_db
from ..models import (
    FileRepository as FileRepositoryModel,
    FileUpload,
    StoredFile as StoredFileModel,
)
from ..schemas import AUTH_ERROR_RESPONSES, ConflictDetail, FileUploadStatus, StoredFile
from ..services.s3_client import (
    MULTIPART_MAX_PARTS,
    MULTIPART_MIN_PART_BYTES,
    STORE_UNREACHABLE_ERRORS,
    abort_multipart_upload,
    complete_multipart_upload,
    copy_object,
    create_multipart_upload,
    delete_object,
    stream_object,
    upload_part,
)
from ..stored_file_fields import FileFieldError, parse_json_object_field
from .repositories import (
    _OBJECT_KEY_REJECTED_CODES,
    _file_fields_or_422,
    _find_folder_conflict,
    _get_file_repository_in_org,
    _resolve_connection_or_503,
    _store_received_file,
    _validate_object_filename,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/file-repositories", tags=["file-repositories"])

TUS_VERSION = "1.0.0"
TUS_HEADERS = {"Tus-Resumable": TUS_VERSION}
#: The content type every chunk is sent with.
CHUNK_CONTENT_TYPE = "application/offset+octet-stream"
#: Header naming the stored file once an upload is finished.
STORED_FILE_HEADER = "Hegemony-Stored-File-Id"
#: Chunks are spooled to memory up to this size, then to a temporary file.
_SPOOL_IN_MEMORY_BYTES = 16 * 1024 * 1024
#: The largest JSON creation body (tags and attributes) read.
_MAX_CREATION_BODY_BYTES = 1024 * 1024


class UploadCleanupError(RuntimeError):
    """The store kept an upload's parts that should have been discarded."""


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    """A stored time as aware UTC: PostgreSQL returns timestamptz aware,
    SQLite naive."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _expiry(now: datetime) -> datetime:
    return now + timedelta(hours=get_settings().file_upload_expiry_hours)


def staging_prefix(prefix: str) -> str:
    """Where a repository's uploads are staged; the expiry job sweeps it."""
    return f"{prefix.strip('/')}/.uploads/"


def _staging_key(prefix: str, upload_id: UUID) -> str:
    return f"{staging_prefix(prefix)}{upload_id}"


def _require_tus(request: Request) -> None:
    """Refuse (412) a request that does not speak this tus version."""
    if request.headers.get("Tus-Resumable") != TUS_VERSION:
        raise HTTPException(
            status_code=412,
            detail=f"Tus-Resumable: {TUS_VERSION} is required",
            headers={"Tus-Version": TUS_VERSION},
        )


def _decimal(raw: str | None) -> int | None:
    """A header's non-negative ASCII decimal value, or None (``"²".isdigit()``
    is true, yet int() refuses it)."""
    if raw is None or not raw or len(raw) > 20 or not (raw.isascii() and raw.isdigit()):
        return None
    return int(raw)


def _header_int(request: Request, name: str) -> int:
    value = _decimal(request.headers.get(name))
    if value is None:
        raise HTTPException(
            status_code=400, detail=f"{name} must be a non-negative integer", headers=TUS_HEADERS
        )
    return value


def _parse_metadata(raw: str | None) -> dict[str, str]:
    """Upload-Metadata: comma-separated ``key base64(value)`` pairs."""
    metadata: dict[str, str] = {}
    for pair in (raw or "").split(","):
        pair = pair.strip()
        if not pair:
            continue
        key, _, encoded = pair.partition(" ")
        try:
            metadata[key] = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
        except ValueError:  # binascii.Error, UnicodeDecodeError, non-ASCII input
            raise HTTPException(
                status_code=400,
                detail=f"Upload-Metadata value for {key} is not base64 UTF-8",
                headers=TUS_HEADERS,
            ) from None
    return metadata


def _status(upload: FileUpload, stored: StoredFileModel | None) -> FileUploadStatus:
    return FileUploadStatus(
        id=upload.id,
        file_repository_id=upload.file_repository_id,
        filename=upload.filename,
        folder_path=upload.folder_path,
        length=upload.length,
        received=upload.received,
        expires_at=upload.expires_at,
        completed_at=upload.completed_at,
        stored_file=StoredFile.model_validate(stored) if stored is not None else None,
    )


def _offset_headers(upload: FileUpload) -> dict[str, str]:
    headers = {
        **TUS_HEADERS,
        "Upload-Offset": str(upload.received),
        "Upload-Length": str(upload.length),
        "Cache-Control": "no-store",
    }
    if upload.stored_file_id is not None:
        headers[STORED_FILE_HEADER] = str(upload.stored_file_id)
    return headers


def _error_code(exc: ClientError) -> str:
    return str((exc.response.get("Error") or {}).get("Code") or "")


async def _store_call(func: Any, *args: Any, **kwargs: Any) -> Any:
    """Run a blocking object store call off the event loop, errors mapped to HTTP."""
    try:
        return await asyncio.to_thread(func, *args, **kwargs)
    except ClientError as exc:
        code = _error_code(exc)
        if code in _OBJECT_KEY_REJECTED_CODES:
            raise HTTPException(
                status_code=400,
                detail=f"Object store rejected the object key ({code})",
                headers=TUS_HEADERS,
            ) from exc
        raise
    except STORE_UNREACHABLE_ERRORS as exc:
        logger.warning("Object store unreachable during upload: %s", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Object store is unreachable; the chunk was not stored. Try again later.",
            headers=TUS_HEADERS,
        ) from exc


async def _read_json_fields(request: Request) -> dict[str, dict[str, Any] | None]:
    """Tags and attributes from a JSON creation body, if one was sent."""
    if request.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
        return {}
    raw = bytearray()
    async for piece in request.stream():
        raw.extend(piece)
        if len(raw) > _MAX_CREATION_BODY_BYTES:
            raise HTTPException(
                status_code=413,
                detail="The creation body is too large",
                headers=TUS_HEADERS,
            )
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(
            status_code=422, detail="The creation body is not JSON", headers=TUS_HEADERS
        ) from None
    if not isinstance(body, dict) or set(body) - {"tags", "attributes"}:
        raise HTTPException(
            status_code=422,
            detail="The creation body may hold only tags and attributes",
            headers=TUS_HEADERS,
        )
    fields: dict[str, dict[str, Any] | None] = {}
    for name in ("tags", "attributes"):
        if name not in body or body[name] is None:
            continue
        if not isinstance(body[name], dict):
            raise HTTPException(
                status_code=422, detail=f"{name} must be a JSON object", headers=TUS_HEADERS
            )
        fields[name] = body[name]
    return fields


async def _creation_was_lost(db: AsyncSession, upload_id: UUID) -> bool:
    """After a failed commit: True only when the upload's row is surely absent.

    A commit whose answer was lost may still have landed; when the database
    cannot say, the row is taken to exist, so its multipart upload is kept.
    """
    try:
        await db.rollback()
        found = await db.scalar(select(FileUpload.id).where(FileUpload.id == upload_id))
    except Exception:
        return False
    return found is None


async def _abort_untracked(bucket: str, key: str, multipart_upload_id: str, conn: Any) -> None:
    """Abort a multipart upload no row tracks (best effort).

    When the store refuses, the expiry job's sweep of the staging prefix
    aborts it later: it aborts multipart uploads no row names.
    """
    try:
        aborted = await asyncio.to_thread(
            abort_multipart_upload, bucket, key, multipart_upload_id, conn=conn
        )
    except Exception as exc:
        aborted = False
        error = type(exc).__name__
    else:
        error = None
    if not aborted:
        logger.warning(
            "Multipart upload of an unsaved file upload not aborted",
            extra={"action": "file_upload_create", "staging_key": key, "error_type": error},
        )


async def _repository_or_404(
    db: AsyncSession, file_repository_id: UUID, org: Any
) -> FileRepositoryModel:
    # Strict own-org lookup: shared repositories are read-only for tenants.
    file_repository = await _get_file_repository_in_org(db, file_repository_id, org)
    if file_repository is None:
        raise HTTPException(
            status_code=404, detail="File repository not found", headers=TUS_HEADERS
        )
    return file_repository


async def _upload_or_404(
    db: AsyncSession, file_repository_id: UUID, upload_id: UUID, *, lock: bool = False
) -> FileUpload:
    query = select(FileUpload).where(
        FileUpload.id == upload_id, FileUpload.file_repository_id == file_repository_id
    )
    if lock:
        # Reload under the lock: another request may have moved the upload on
        # since this session loaded it.
        query = query.with_for_update().execution_options(populate_existing=True)
    upload = await db.scalar(query)
    # An expired, unfinished upload is gone for the client even before the
    # maintenance job discards it.
    if upload is None or (upload.completed_at is None and _aware(upload.expires_at) < _now()):
        raise HTTPException(status_code=404, detail="Upload not found", headers=TUS_HEADERS)
    return upload


@router.post(
    "/{file_repository_id}/uploads",
    response_model=FileUploadStatus,
    status_code=201,
    responses={
        **AUTH_ERROR_RESPONSES,
        409: {
            "description": "Conflict - another file in the folder has this name",
            "model": ConflictDetail,
        },
        412: {"description": "Tus-Resumable 1.0.0 is required"},
        413: {"description": "The file is larger than the repository allows"},
    },
)
async def create_file_upload(
    file_repository_id: UUID,
    request: Request,
    response: Response,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FileUploadStatus:
    """Start a resumable upload (tus creation).

    ``Upload-Length`` is the file's size in bytes. ``Upload-Metadata`` carries
    ``filename`` (required), ``folder_path``, ``tags`` and ``attributes``
    (JSON objects), ``file_type`` and ``content_type``. Tags and attributes too
    large for a request header may instead come as a JSON body
    (``Content-Type: application/json``, ``{"tags": {...}, "attributes": {...}}``),
    which wins over the header's. A name another file in
    the folder has is refused at once unless that file is the same size (it
    may be the same content, which the finished upload returns as it is).
    """
    _require_tus(request)
    settings = get_settings()
    length = _header_int(request, "Upload-Length")
    if length == 0:
        raise HTTPException(
            status_code=400,
            detail="An empty file has nothing to resume: send it with POST .../files/upload",
            headers=TUS_HEADERS,
        )
    if length > settings.image_repo_max_image_size_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds maximum size of {settings.image_repo_max_image_size_bytes} bytes",
            headers=TUS_HEADERS,
        )
    file_repository = await _repository_or_404(db, file_repository_id, org)

    metadata = _parse_metadata(request.headers.get("Upload-Metadata"))
    filename = _validate_object_filename(metadata.get("filename") or "")
    file_type = metadata.get("file_type") or "file"
    content_type = metadata.get("content_type") or None
    if len(file_type) > 50 or (content_type is not None and len(content_type) > 100):
        raise HTTPException(
            status_code=422, detail="file_type or content_type is too long", headers=TUS_HEADERS
        )
    body_fields = await _read_json_fields(request)
    try:
        tags_value = (
            body_fields["tags"]
            if "tags" in body_fields
            else parse_json_object_field("tags", metadata.get("tags"))
        )
        attributes_value = (
            body_fields["attributes"]
            if "attributes" in body_fields
            else parse_json_object_field("attributes", metadata.get("attributes"))
        )
    except FileFieldError as exc:
        raise HTTPException(status_code=422, detail=str(exc), headers=TUS_HEADERS) from None
    folder, tags, attributes = _file_fields_or_422(
        folder_path=metadata.get("folder_path"), tags=tags_value, attributes=attributes_value
    )

    # Fail early rather than after gigabytes: a file of another size under the
    # name cannot be the same content. The finished upload checks again.
    taken = await _find_folder_conflict(db, file_repository.id, filename, folder)
    if taken is not None and taken.size_bytes != length:
        where = f"folder {folder}" if folder else "the repository root"
        raise HTTPException(
            status_code=409,
            detail=f"A file named {filename} already exists in {where}",
            headers=TUS_HEADERS,
        )

    conn = await _resolve_connection_or_503(db, file_repository)
    upload_id = uuid4()
    staging_key = _staging_key(file_repository.prefix, upload_id)
    multipart_upload_id = await _store_call(
        create_multipart_upload, file_repository.bucket, staging_key, content_type, conn=conn
    )
    now = _now()
    actor_sub, _ = get_actor_info(principal)
    upload = FileUpload(
        id=upload_id,
        file_repository_id=file_repository.id,
        filename=filename,
        file_type=file_type,
        content_type=content_type,
        folder_path=folder,
        tags=tags,
        attributes=attributes,
        length=length,
        received=0,
        staging_key=staging_key,
        multipart_upload_id=multipart_upload_id,
        parts=[],
        created_by=actor_sub,
        created_at=now,
        expires_at=_expiry(now),
    )
    db.add(upload)
    bucket = file_repository.bucket  # a rollback expires the loaded rows
    try:
        await db.commit()
    except Exception:
        # A commit whose answer was lost may have landed: its row then tracks
        # the multipart upload, and the expiry job aborts it with the row.
        if await _creation_was_lost(db, upload_id):
            await _abort_untracked(bucket, staging_key, multipart_upload_id, conn)
        raise
    logger.info(
        json.dumps(
            {
                "action": "file_upload_created",
                "file_repository_id": str(file_repository.id),
                "upload_id": str(upload_id),
                "length": length,
            }
        )
    )
    # Relative to this URL: .../uploads/{upload_id}.
    response.headers.update({**TUS_HEADERS, "Location": f"uploads/{upload_id}"})
    response.headers.update({"Upload-Offset": "0"})
    return _status(upload, None)


@router.get(
    "/{file_repository_id}/uploads/{upload_id}",
    response_model=FileUploadStatus,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_file_upload(
    file_repository_id: UUID,
    upload_id: UUID,
    response: Response,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> FileUploadStatus:
    """How much of an upload arrived; the stored file once it is finished."""
    await _repository_or_404(db, file_repository_id, org)
    upload = await _upload_or_404(db, file_repository_id, upload_id)
    stored = (
        await db.get(StoredFileModel, upload.stored_file_id)
        if upload.stored_file_id is not None
        else None
    )
    response.headers.update(_offset_headers(upload))
    return _status(upload, stored)


@router.head(
    "/{file_repository_id}/uploads/{upload_id}",
    status_code=200,
    include_in_schema=False,
)
async def head_file_upload(
    file_repository_id: UUID,
    upload_id: UUID,
    request: Request,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """tus: the offset to send the next chunk from (``Upload-Offset``)."""
    _require_tus(request)
    await _repository_or_404(db, file_repository_id, org)
    upload = await _upload_or_404(db, file_repository_id, upload_id)
    return Response(status_code=200, headers=_offset_headers(upload))


async def _read_chunk(request: Request, spool: Any, limit: int) -> int | None:
    """Spool the request body; its size, or None when the client went away early."""
    raw_length = request.headers.get("Content-Length")
    declared = _decimal(raw_length)
    if raw_length is not None and declared is None:
        raise HTTPException(
            status_code=400,
            detail="Content-Length must be a non-negative integer",
            headers=TUS_HEADERS,
        )
    size = 0
    try:
        async for piece in request.stream():
            size += len(piece)
            if size > limit:
                raise HTTPException(
                    status_code=413,
                    detail="The chunk goes past the end of the upload (Upload-Length)",
                    headers=TUS_HEADERS,
                )
            spool.write(piece)
    except ClientDisconnect:
        return None
    if declared is not None and declared != size:
        return None
    spool.seek(0)
    return size


def _hash_object(bucket: str, key: str, conn: Any) -> tuple[str, str, int]:
    """SHA-256, MD5 and size of an object, read back from the store."""
    sha256 = hashlib.sha256()
    # MD5 is computed for Cisco device verification, as on a one-request upload.
    md5 = hashlib.md5(usedforsecurity=False)  # nosec B324
    size = 0
    for chunk in stream_object(bucket, key, 8 * 1024 * 1024, conn=conn):
        sha256.update(chunk)
        md5.update(chunk)
        size += len(chunk)
    return sha256.hexdigest(), md5.hexdigest(), size


@router.patch(
    "/{file_repository_id}/uploads/{upload_id}",
    status_code=204,
    responses={
        **AUTH_ERROR_RESPONSES,
        409: {"description": "Upload-Offset is not where the upload is, or the name is taken"},
        412: {"description": "Tus-Resumable 1.0.0 is required"},
        413: {"description": "The chunk goes past Upload-Length"},
        415: {"description": f"The chunk must be sent as {CHUNK_CONTENT_TYPE}"},
    },
)
async def append_file_upload(
    file_repository_id: UUID,
    upload_id: UUID,
    request: Request,
    principal: CurrentPrincipal,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Send the next chunk (tus core). The last one stores the file.

    ``Upload-Offset`` must be the offset the upload is at (``HEAD``). Every
    chunk but the last must be at least 5 MiB. The answer carries the new
    ``Upload-Offset``; after the last chunk also ``Hegemony-Stored-File-Id``.
    An empty chunk at the end of an upload whose file was not stored yet (the
    API stopped, or the store was unreachable, after the last chunk arrived)
    stores it now.
    """
    _require_tus(request)
    if request.headers.get("Content-Type", "").split(";")[0].strip() != CHUNK_CONTENT_TYPE:
        raise HTTPException(
            status_code=415,
            detail=f"Send the chunk as Content-Type: {CHUNK_CONTENT_TYPE}",
            headers=TUS_HEADERS,
        )
    offset = _header_int(request, "Upload-Offset")
    file_repository = await _repository_or_404(db, file_repository_id, org)
    upload = await _upload_or_404(db, file_repository_id, upload_id)
    if offset != upload.received:
        raise HTTPException(
            status_code=409,
            detail=f"The upload is at offset {upload.received}, not {offset}",
            headers=_offset_headers(upload),
        )
    # Read the chunk before taking any lock: a slow client must not hold one
    # (nor a transaction open). The session keeps the loaded rows.
    await db.commit()
    with tempfile.SpooledTemporaryFile(max_size=_SPOOL_IN_MEMORY_BYTES) as body:
        size = await _read_chunk(request, body, upload.length - upload.received)
        if size is None:
            # Part of a chunk is not kept: the client sends it again from here.
            return Response(status_code=400, headers=_offset_headers(upload))
        final = offset + size == upload.length
        if size == 0 and not (final and upload.completed_at is None):
            return Response(status_code=204, headers=_offset_headers(upload))
        if size and not final and size < MULTIPART_MIN_PART_BYTES:
            raise HTTPException(
                status_code=400,
                detail="Every chunk but the last must be at least 5 MiB",
                headers=_offset_headers(upload),
            )
        upload = await _upload_or_404(db, file_repository_id, upload_id, lock=True)
        if offset != upload.received:
            raise HTTPException(
                status_code=409,
                detail=f"The upload is at offset {upload.received}, not {offset}",
                headers=_offset_headers(upload),
            )
        if upload.completed_at is not None:
            # Finished by another request meanwhile.
            return Response(status_code=204, headers=_offset_headers(upload))
        if size and len(upload.parts) >= MULTIPART_MAX_PARTS:
            raise HTTPException(
                status_code=400,
                detail="Too many chunks: send larger ones",
                headers=_offset_headers(upload),
            )
        conn = await _resolve_connection_or_503(db, file_repository)
        if size:
            number = len(upload.parts) + 1
            etag = await _store_call(
                upload_part,
                file_repository.bucket,
                upload.staging_key,
                upload.multipart_upload_id,
                number,
                cast(BinaryIO, body),
                conn=conn,
            )
            upload.parts = [*upload.parts, {"number": number, "etag": etag, "size": size}]
            upload.received = offset + size
        upload.expires_at = _expiry(_now())
    await db.commit()
    if not final:
        return Response(status_code=204, headers=_offset_headers(upload))
    stored = await _finish(db, principal, file_repository, upload, conn)
    return Response(
        status_code=204, headers={**_offset_headers(upload), STORED_FILE_HEADER: str(stored.id)}
    )


async def _finish(
    db: AsyncSession,
    principal: Any,
    file_repository: FileRepositoryModel,
    upload: FileUpload,
    conn: Any,
) -> StoredFile:
    """Join the parts, hash the object and store it as a one-request upload would."""
    bucket = file_repository.bucket
    upload_id = upload.id
    file_repository_id = file_repository.id
    try:
        await _store_call(
            complete_multipart_upload,
            bucket,
            upload.staging_key,
            upload.multipart_upload_id,
            [{"PartNumber": part["number"], "ETag": part["etag"]} for part in upload.parts],
            conn=conn,
        )
    except ClientError as exc:
        # Joined by an earlier try that stopped before storing the file: the
        # staging object is there, go on from it.
        if _error_code(exc) != "NoSuchUpload":
            raise
    try:
        try:
            sha256, md5, size = await _store_call(_hash_object, bucket, upload.staging_key, conn)
        except ValueError as exc:
            # stream_object reports every failure as ValueError.
            if str(exc).startswith("Object not found"):
                raise HTTPException(
                    status_code=410,
                    detail="The upload's data is gone from the store: start the upload again",
                    headers=TUS_HEADERS,
                ) from exc
            logger.warning("Joined upload not read back: %s", type(exc.__cause__).__name__)
            raise HTTPException(
                status_code=503,
                detail="The store could not be read; send an empty chunk later to finish.",
                headers=TUS_HEADERS,
            ) from exc
        if size != upload.length:
            raise HTTPException(
                status_code=500,
                detail=f"The stored upload has {size} bytes, not {upload.length}",
                headers=TUS_HEADERS,
            )

        async def _copy(object_key: str, key_conn: Any) -> None:
            await _store_call(copy_object, bucket, upload.staging_key, object_key, conn=key_conn)

        stored = await _store_received_file(
            db,
            principal,
            file_repository,
            computed_sha256=sha256,
            computed_md5=md5,
            size_bytes=size,
            filename=upload.filename,
            file_type=upload.file_type,
            content_type=upload.content_type,
            file_folder=upload.folder_path,
            file_tags=upload.tags,
            file_attributes=upload.attributes,
            write=_copy,
            via="resumable_upload",
        )
    except HTTPException as exc:
        if exc.status_code == 503:
            # The store is unreachable: all chunks are in, so the client
            # finishes the upload later with an empty chunk.
            raise
        # The upload cannot be stored (a name taken since it started, say):
        # it is discarded, so the client does not resume it.
        staging_key = upload.staging_key
        await db.rollback()
        deleted = await asyncio.to_thread(delete_object, bucket, staging_key, conn=conn)
        gone = await db.get(FileUpload, upload_id)
        if gone is not None:
            if deleted:
                await db.delete(gone)
            else:
                # Expired now, so the expiry job deletes the staging object
                # later; the client already sees the upload as gone.
                gone.expires_at = _now() - timedelta(seconds=1)
            await db.commit()
        raise
    staging_key = upload.staging_key
    done = await db.get(FileUpload, upload_id)
    if done is not None:
        # Recorded before the staging object goes: a request that stops in
        # between leaves the object for a retry (which finds the file by its
        # content) or for the expiry job, never an upload with no result.
        done.stored_file_id = stored.id
        done.completed_at = _now()
        await db.commit()
        upload.stored_file_id = stored.id
    # Refused: the expiry job deletes it with the finished upload's row.
    await asyncio.to_thread(delete_object, bucket, staging_key, conn=conn)
    logger.info(
        json.dumps(
            {
                "action": "file_upload_finished",
                "file_repository_id": str(file_repository_id),
                "upload_id": str(upload_id),
                "file_id": str(stored.id),
            }
        )
    )
    return stored


@router.delete(
    "/{file_repository_id}/uploads/{upload_id}",
    status_code=204,
    responses={
        **AUTH_ERROR_RESPONSES,
        409: {"description": "Every byte arrived: the file is being stored"},
        412: {"description": "Tus-Resumable 1.0.0 is required"},
        503: {"description": "The store did not discard the parts; try again later"},
    },
)
async def delete_file_upload(
    file_repository_id: UUID,
    upload_id: UUID,
    request: Request,
    org: CurrentOrg,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Cancel an upload (tus termination): its parts are discarded.

    A finished upload's file stays; only the record of the upload goes. Once
    every byte arrived the upload cannot be cancelled (409): its file is being
    stored.
    """
    _require_tus(request)
    file_repository = await _repository_or_404(db, file_repository_id, org)
    upload = await _upload_or_404(db, file_repository_id, upload_id, lock=True)
    if upload.completed_at is None and upload.received == upload.length:
        # Every byte arrived: the file is being stored (or will be, by an
        # empty chunk). Cancelling now could race with that, so it is refused;
        # delete the stored file instead, or let the upload expire.
        raise HTTPException(
            status_code=409,
            detail="All of the file arrived and it is being stored; it cannot be cancelled now",
            headers=_offset_headers(upload),
        )
    conn = await _resolve_connection_or_503(db, file_repository)
    try:
        if upload.completed_at is None:
            await discard_upload_parts(file_repository, upload, conn)
        else:
            # Its staging object went when it finished, unless the store
            # refused then; the row is the only record left to retry with.
            await discard_staging_object(file_repository, upload, conn)
    except (UploadCleanupError, *STORE_UNREACHABLE_ERRORS) as exc:
        # Kept, so cancelling again (or expiry) can still remove the parts.
        raise HTTPException(
            status_code=503,
            detail="The store did not discard the upload's parts. Try again later.",
            headers=TUS_HEADERS,
        ) from exc
    await db.delete(upload)
    await db.commit()
    return Response(status_code=204, headers=TUS_HEADERS)


async def discard_upload_parts(
    file_repository: FileRepositoryModel, upload: FileUpload, conn: Any
) -> None:
    """Abort the upload's multipart upload and remove any joined staging object.

    Raises UploadCleanupError when the store refused: the caller keeps the
    upload's row, so a later pass can try again.
    """
    aborted = await asyncio.to_thread(
        abort_multipart_upload,
        file_repository.bucket,
        upload.staging_key,
        upload.multipart_upload_id,
        conn=conn,
    )
    if not aborted:
        raise UploadCleanupError("The store did not abort the multipart upload")
    if upload.received == upload.length:
        # Joined but not stored (the request stopped half-way): remove it.
        await discard_staging_object(file_repository, upload, conn)


async def discard_staging_object(
    file_repository: FileRepositoryModel, upload: FileUpload, conn: Any
) -> None:
    """Delete the upload's joined staging object; deleting a missing one succeeds.

    Raises UploadCleanupError when the store refused.
    """
    deleted = await asyncio.to_thread(
        delete_object, file_repository.bucket, upload.staging_key, conn=conn
    )
    if not deleted:
        raise UploadCleanupError("The store did not delete the staging object")
