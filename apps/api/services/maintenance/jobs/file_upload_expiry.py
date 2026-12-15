# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Maintenance job that discards expired resumable file uploads.

An upload no chunk reached for ``HEGEMONY_FILE_UPLOAD_EXPIRY_HOURS`` is
abandoned: its multipart upload is aborted in the object store, so its parts
stop taking space, and its row goes. A finished upload's row only records
which file it stored; it goes after the same time. An upload whose store
cannot be reached stays for the next pass. Nothing is committed here; the
maintenance runner commits the pass.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.settings import get_settings

from ....models import FileRepository, FileUpload
from ...s3_client import delete_object
from ...storage.connections import resolve_repository_connection
from .. import JobResult

logger = logging.getLogger(__name__)

#: Uploads handled per pass; the rest wait for the next one.
BATCH_SIZE = 200


async def run(db: AsyncSession, now: datetime) -> JobResult:
    """Abort and delete expired unfinished uploads; delete old finished ones."""
    from ....routers.file_uploads import UploadCleanupError, discard_upload_parts

    # The columns are timestamptz: compare with an aware UTC time.
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    hours = get_settings().file_upload_expiry_hours
    rows = (
        await db.execute(
            select(FileUpload, FileRepository)
            .join(FileRepository, FileRepository.id == FileUpload.file_repository_id)
            .where(
                or_(
                    FileUpload.completed_at.is_(None) & (FileUpload.expires_at < now),
                    FileUpload.completed_at < now - timedelta(hours=hours),
                )
            )
            .order_by(FileUpload.expires_at.asc())
            .limit(BATCH_SIZE)
            # A PATCH holding an upload's row is renewing it: skip it. A
            # PATCH that comes after waits, then finds the upload gone.
            .with_for_update(of=FileUpload, skip_locked=True)
        )
    ).all()
    discarded = 0
    kept = 0
    for upload, file_repository in rows:
        try:
            conn = await resolve_repository_connection(db, file_repository)
            if upload.completed_at is None:
                await discard_upload_parts(file_repository, upload, conn)
            else:
                # Its staging object was deleted when it finished, unless the
                # store refused then: deleting a missing object succeeds.
                deleted = await asyncio.to_thread(
                    delete_object, file_repository.bucket, upload.staging_key, conn=conn
                )
                if not deleted:
                    raise UploadCleanupError("The store did not delete the staging object")
        except Exception as exc:
            # Kept for the next pass: its parts are still in the store. Moved
            # to the back of the queue (still expired), so uploads behind it
            # are not starved by one that keeps failing.
            logger.warning(
                "Expired file upload not discarded",
                extra={
                    "action": "file_upload_expiry",
                    "upload_id": str(upload.id),
                    "file_repository_id": str(file_repository.id),
                    "error_type": type(exc).__name__,
                },
            )
            upload.expires_at = now
            kept += 1
            continue
        if upload.completed_at is None:
            discarded += 1
        await db.delete(upload)
    return JobResult(
        scanned=len(rows),
        affected=len(rows) - kept,
        notes={"expiry_hours": hours, "unfinished_discarded": discarded, "kept": kept},
    )
