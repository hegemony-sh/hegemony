# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Image import and export: OCI image layout archives in and out of the platform registry.

An **import** pushes the image an uploaded archive holds into the registry
under a chosen ``repository:tag``. The route spools the upload to
``HEGEMONY_REGISTRY_TRANSFER_DIR`` and checks it; a tar has no index, so the
importer lists its members first and then reads each blob from its offset.
Every blob is read and checked against its digest; one the registry does not
hold yet is uploaded with one streamed ``PUT`` on the way. Manifests follow,
an index's children before the index, the top one under the tag.

An **export** is a download: the router streams the archive straight to the
browser (:func:`layout_export` and :func:`stream_export`, with
:mod:`hegemony_registry.services.oci_archive` doing the work).

An import runs as a background job inside the API that accepted it, one
:class:`hegemony_registry.models.ImageTransfer` row each. At most
:data:`MAX_CONCURRENT` run at once per API process; the rest wait as
``queued``. A job renews its row's lease while it waits and works, writes
its progress every :data:`PROGRESS_INTERVAL_SECONDS`, and ends ``succeeded``
or ``failed`` with an ``entity.imported`` audit entry that completes the
``attempt`` entry the route recorded. A job the API stopped in the middle of
is failed by :func:`recover_interrupted_transfers` at the next startup, once
its lease has run out; the API's own shutdown fails its jobs at once.

Jobs run in a fresh context (no request's organization or shared-org read
scope leaks into them), with the starting request's audit context bound, so
their entries name the person who started them. The registry is reached
with tokens the API signs for itself, per repository and request; no Docker
daemon is involved.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
import re
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, cast
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import db as db_module
from apps.api.audit import emit_audit_log
from apps.api.audit_context import AuditContext, bind_audit_context, system_audit_context
from packages.core.enums import AuditAction, AuditOutcome
from packages.core.settings import get_settings

from ..models import ImageTransfer, ImageTransferStatus
from ..permissions import CONTAINER_IMAGE
from ..settings import registry_settings
from .container_images import (
    RegistryBackendError,
    RegistryBackendUnavailable,
    RegistryManifest,
    ZotClient,
)
from .oci_archive import (
    INDEX_TYPES,
    MAX_INDEX_DEPTH,
    ArchiveEntry,
    ArchiveFormatError,
    Descriptor,
    ImagePlan,
    LayoutArchive,
    ManifestBudget,
    ManifestNode,
    archive_size,
    export_entries,
    index_children,
    manifest_blobs,
    new_hasher,
    parse_manifest,
    read_layout,
    write_archive,
)

logger = logging.getLogger(__name__)

#: Transfers one API process runs at once; more wait as ``queued``.
MAX_CONCURRENT = 2
#: How long a job's row stays claimed without a heartbeat.
LEASE_SECONDS = 120
#: How often a job writes its progress (and renews its lease).
PROGRESS_INTERVAL_SECONDS = 2.0
#: Chunk size for reading archives and blobs.
CHUNK_BYTES = 1024 * 1024
#: Work files: ``<prefix><transfer id>.tar`` in the transfer directory.
WORK_FILE_PREFIX = "hegemony-image-"

INTERRUPTED = "Interrupted: the API stopped before the transfer finished. Start it again."

_WORK_FILE_RE = re.compile(rf"^{re.escape(WORK_FILE_PREFIX)}([0-9a-f-]{{36}})\.tar$")
_ACTIVE = (ImageTransferStatus.QUEUED.value, ImageTransferStatus.RUNNING.value)


class TransferError(Exception):
    """A transfer cannot go on; the message is for the person who started it."""


def _now() -> datetime:
    return datetime.now(UTC)


def _sessions() -> Any:
    """A new database session (a test seam: tests hand jobs their own sessions)."""
    return db_module.async_session_factory()


def work_dir() -> Path:
    """Where work files go: ``HEGEMONY_REGISTRY_TRANSFER_DIR``, or the system's temporary directory."""
    configured = registry_settings().transfer_dir.strip()
    path = Path(configured) if configured else Path(tempfile.gettempdir())
    path.mkdir(parents=True, exist_ok=True)
    return path


def work_file(transfer_id: UUID) -> Path:
    """The work file of one transfer: its upload, spooled."""
    return work_dir() / f"{WORK_FILE_PREFIX}{transfer_id}.tar"


def open_binary(path: Path, mode: str) -> BinaryIO:
    """A work file opened for binary reading (``rb``) or writing (``wb``)."""
    return cast(BinaryIO, open(path, mode))  # noqa: SIM115 - the caller closes it


def remove_work_file(path: Path | None) -> None:
    """Delete a work file, if it is still there."""
    if path is not None:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()


# ---------------------------------------------------------------------------
# The uploaded archive (import)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LocalArchive:
    """An archive on the API's disk: an upload, spooled."""

    path: Path
    size: int

    def open(self) -> BinaryIO:
        """The file, buffered."""
        return open_binary(self.path, "rb")

    async def iter_range(self, offset: int, length: int) -> AsyncIterator[bytes]:
        """Read in chunks in a worker thread, so the event loop never waits on the disk."""
        handle = await asyncio.to_thread(open_binary, self.path, "rb")
        try:
            await asyncio.to_thread(handle.seek, offset)
            remaining = length
            while remaining > 0:
                chunk = await asyncio.to_thread(handle.read, min(CHUNK_BYTES, remaining))
                if not chunk:
                    raise TransferError("The archive ended early; it is truncated.")
                remaining -= len(chunk)
                yield chunk
        finally:
            await asyncio.to_thread(handle.close)


def read_archive(source: LocalArchive, tag: str) -> LayoutArchive:
    """Read an archive's layout (blocking: run it in a worker thread)."""
    with source.open() as handle:
        return read_layout(handle, tag=tag)


# ---------------------------------------------------------------------------
# Progress
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Progress:
    """What a running job has done so far, written to its row by the heartbeat."""

    bytes_total: int | None = None
    bytes_done: int = 0
    blobs_total: int = 0
    blobs_done: int = 0
    blobs_skipped: int = 0
    digest: str | None = None
    media_type: str | None = None
    notes: list[str] = field(default_factory=list)

    def add_bytes(self, count: int) -> None:
        """Count bytes moved."""
        self.bytes_done += count

    def columns(self) -> dict[str, Any]:
        """The row's progress columns (the total only once it is known)."""
        columns: dict[str, Any] = {
            "bytes_done": self.bytes_done,
            "blobs_total": self.blobs_total,
            "blobs_done": self.blobs_done,
            "blobs_skipped": self.blobs_skipped,
        }
        if self.bytes_total is not None:
            columns["bytes_total"] = self.bytes_total
        return columns


async def _verified(
    chunks: AsyncIterator[bytes], blob: Descriptor, progress: Progress
) -> AsyncIterator[bytes]:
    """Pass a blob's bytes on, refusing (before the last chunk) bytes that are not the blob."""
    hasher = new_hasher(blob.digest)
    received = 0
    pending: bytes | None = None
    async for chunk in chunks:
        if pending is not None:
            yield pending
        hasher.update(chunk)
        received += len(chunk)
        progress.add_bytes(len(chunk))
        pending = chunk
    actual = f"{blob.digest.split(':', 1)[0]}:{hasher.hexdigest()}"
    if received != blob.size or actual != blob.digest:
        raise TransferError(
            f"Blob {blob.digest} in the archive does not match its digest (its {received} "
            f"bytes hash to {actual}); the archive is damaged."
        )
    if pending is not None:
        yield pending


# ---------------------------------------------------------------------------
# The work itself
# ---------------------------------------------------------------------------


async def push_archive(
    client: ZotClient,
    name: str,
    tag: str,
    source: LocalArchive,
    layout: LayoutArchive,
    progress: Progress,
) -> None:
    """Push the image of an archive into ``name`` under ``tag``.

    Every blob is read from the archive and checked against its digest. One
    the repository already holds (a ``HEAD`` each) is not uploaded again,
    but still checked, so a damaged archive never imports; the others are
    uploaded one at a time. Then every manifest, an index's children first
    and by digest, the top one under the tag.
    """
    plan = layout.plan
    progress.notes.extend(plan.notes)
    progress.blobs_total = len(plan.blobs)
    progress.bytes_total = plan.total_bytes
    for blob in plan.blobs:
        member = layout.member(blob)
        chunks = _verified(source.iter_range(member.offset, member.size), blob, progress)
        if await client.blob_exists(name, blob.digest):
            async for _chunk in chunks:
                pass
            progress.blobs_skipped += 1
        else:
            await client.upload_blob(name, blob.digest, blob.size, chunks)
        progress.blobs_done += 1
    for node in plan.manifests:
        reference = tag if node is plan.root else node.descriptor.digest
        await client.put_manifest(name, reference, node.descriptor.media_type, node.body)
        progress.add_bytes(node.descriptor.size)
    progress.digest = plan.root.descriptor.digest
    progress.media_type = plan.root.descriptor.media_type


async def plan_from_registry(client: ZotClient, name: str, tag: str) -> ImagePlan | None:
    """The manifest graph of ``name:tag`` as the registry holds it; None without such a tag.

    An index's children are read too, each checked against its digest and
    size. One the registry lacks is an error: an export is the whole image.
    The graph is held to the limits an import has (:class:`ManifestBudget`).
    """
    top = await client.get_manifest(name, tag)
    if top is None:
        return None
    budget = ManifestBudget()

    def take(size: int, where: str) -> None:
        try:
            budget.take(size, where)
        except ArchiveFormatError as exc:
            raise TransferError(str(exc)) from exc

    take(len(top.body), f"{name}:{tag}")

    async def load(manifest: RegistryManifest, hint: Descriptor, depth: int) -> ManifestNode:
        where = f"{name}@{manifest.digest}"
        try:
            media_type, data = parse_manifest(
                manifest.body, hint.media_type or manifest.media_type, where
            )
        except ArchiveFormatError as exc:
            raise TransferError(str(exc)) from exc
        descriptor = Descriptor(
            media_type, manifest.digest, len(manifest.body), hint.annotations, hint.platform
        )
        if descriptor.media_type in INDEX_TYPES:
            if depth >= MAX_INDEX_DEPTH:
                raise TransferError(f"{where} nests indexes deeper than {MAX_INDEX_DEPTH}")
            children: list[ManifestNode] = []
            for child in _parse(index_children, data, where):
                # Counted before it is read: a crafted index lists one manifest many times.
                take(child.size, f"{name}@{child.digest}")
                found = await client.get_manifest(name, child.digest)
                if found is None:
                    raise TransferError(
                        f"The registry lacks manifest {child.digest} ({child.platform_label}), "
                        f"which the image index of {name}:{tag} lists."
                    )
                if len(found.body) != child.size:
                    raise TransferError(f"Manifest {child.digest} is not the size its index says.")
                children.append(await load(found, child, depth + 1))
            return ManifestNode(descriptor=descriptor, body=manifest.body, children=tuple(children))
        blobs = tuple(_parse(manifest_blobs, data, where))
        return ManifestNode(descriptor=descriptor, body=manifest.body, blobs=blobs)

    root_hint = Descriptor(top.media_type, top.digest, len(top.body))
    return ImagePlan(root=await load(top, root_hint, 0))


def _parse(
    reader: Callable[[dict[str, Any], str], list[Descriptor]], data: dict[str, Any], where: str
) -> list[Descriptor]:
    try:
        return reader(data, where)
    except ArchiveFormatError as exc:
        raise TransferError(str(exc)) from exc


def image_reference(name: str, tag: str) -> str:
    """The image's full name as steps pull it, which ``docker load`` names the image after."""
    return f"{get_settings().registry_host}/{name}:{tag}"


@dataclass(frozen=True, slots=True)
class ExportArchive:
    """An export, laid out: its members and its exact size."""

    plan: ImagePlan
    entries: list[ArchiveEntry]
    size: int


async def layout_export(client: ZotClient, name: str, tag: str) -> ExportArchive | None:
    """Plan an export of ``name:tag``; None when the registry has no such tag."""
    plan = await plan_from_registry(client, name, tag)
    if plan is None:
        return None
    entries = export_entries(plan, reference=image_reference(name, tag), tag=tag)
    return ExportArchive(plan=plan, entries=entries, size=archive_size(entries))


def stream_export(client: ZotClient, name: str, export: ExportArchive) -> AsyncIterator[bytes]:
    """The archive's bytes, every blob streamed from the registry and checked on the way."""
    return write_archive(export.entries, lambda blob: client.stream_blob(name, blob.digest))


# ---------------------------------------------------------------------------
# Running jobs
# ---------------------------------------------------------------------------

_tasks: dict[UUID, asyncio.Task[None]] = {}
_slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _slot() -> asyncio.Semaphore:
    """The per-process limit on running transfers (one semaphore per event loop)."""
    global _slots
    loop = asyncio.get_running_loop()
    if _slots is None or _slots[0] is not loop:
        _slots = (loop, asyncio.Semaphore(MAX_CONCURRENT))
    return _slots[1]


Job = Callable[[Progress], Awaitable[None]]


def spawn(
    transfer_id: UUID,
    job: Job,
    *,
    audit: AuditContext | None,
    cleanup: Path | None = None,
    progress: Progress | None = None,
) -> None:
    """Run a job in the background, in a fresh context with the starter's audit context.

    ``progress`` carries what the route already knows (an upload's totals),
    so the first heartbeat does not write zeros over it.
    """
    task = asyncio.get_running_loop().create_task(
        _run(transfer_id, job, audit=audit, cleanup=cleanup, progress=progress or Progress()),
        name=f"image-transfer-{transfer_id}",
        context=contextvars.Context(),
    )
    _tasks[transfer_id] = task
    task.add_done_callback(lambda _task: _tasks.pop(transfer_id, None))


async def wait_idle() -> None:
    """Wait until no transfer runs in this process (tests, and shutdown)."""
    while _tasks:
        await asyncio.gather(*list(_tasks.values()), return_exceptions=True)


async def shutdown() -> None:
    """Stop this process's transfers: each is failed as interrupted and its files removed."""
    for task in list(_tasks.values()):
        task.cancel()
    await wait_idle()


def running_transfer_ids() -> set[UUID]:
    """The transfers this process runs (or holds queued) right now."""
    return set(_tasks)


async def _run(
    transfer_id: UUID,
    job: Job,
    *,
    audit: AuditContext | None,
    cleanup: Path | None,
    progress: Progress,
) -> None:
    with bind_audit_context(audit):
        heartbeat = asyncio.create_task(_heartbeat(transfer_id, progress))
        error: str | None = None
        try:
            async with _slot():
                await _mark_running(transfer_id)
                await job(progress)
        except asyncio.CancelledError:
            error = INTERRUPTED
            raise
        except TransferError as exc:
            error = str(exc)
        except RegistryBackendUnavailable as exc:
            error = f"The platform registry is not reachable: {exc}"
        except RegistryBackendError as exc:
            error = f"The platform registry refused the transfer: {exc}"
        except Exception as exc:  # pragma: no cover - logged, and the row says so
            logger.exception("Image transfer %s failed", transfer_id)
            error = f"Unexpected error: {type(exc).__name__}: {exc}"[:1000]
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
            remove_work_file(cleanup)
            # Shielded: a cancelled job (the API stopping) still records its end.
            await asyncio.shield(_finish(transfer_id, progress, error))


async def _heartbeat(transfer_id: UUID, progress: Progress) -> None:
    while True:
        try:
            async with _sessions() as db:
                await db.execute(
                    update(ImageTransfer)
                    .where(ImageTransfer.id == transfer_id, ImageTransfer.status.in_(_ACTIVE))
                    .values(
                        **progress.columns(),
                        lease_expires_at=_now() + timedelta(seconds=LEASE_SECONDS),
                        updated_at=_now(),
                    )
                )
                await db.commit()
        except asyncio.CancelledError:
            raise
        except Exception:
            # Cancelled mid-write, the session can fail to close, and that
            # error replaces the cancellation. Beating on would leave the job
            # waiting for this task forever, and the API's shutdown with it.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError from None
            logger.warning("Image transfer %s: progress not written", transfer_id, exc_info=True)
        await asyncio.sleep(PROGRESS_INTERVAL_SECONDS)


async def _mark_running(transfer_id: UUID) -> None:
    async with _sessions() as db:
        await db.execute(
            update(ImageTransfer)
            .where(ImageTransfer.id == transfer_id)
            .values(
                status=ImageTransferStatus.RUNNING.value,
                started_at=_now(),
                updated_at=_now(),
                lease_expires_at=_now() + timedelta(seconds=LEASE_SECONDS),
            )
        )
        await db.commit()


def transfer_audit_state(transfer: ImageTransfer) -> dict[str, Any]:
    """What an audit entry records about a transfer."""
    return {
        "transfer_id": str(transfer.id),
        "status": transfer.status,
        "repository": transfer.repository,
        "tag": transfer.tag,
        "archive_name": transfer.archive_name,
        "archive_bytes": transfer.archive_bytes,
        "digest": transfer.digest,
        "media_type": transfer.media_type,
        "bytes_total": transfer.bytes_total,
        "blobs_total": transfer.blobs_total,
        "blobs_skipped": transfer.blobs_skipped,
        "notes": list(transfer.notes or []),
        "error": transfer.error,
    }


async def _finish(transfer_id: UUID, progress: Progress, error: str | None) -> None:
    """Record a job's end on its row, with the audit entry that completes the route's attempt.

    When that cannot be recorded (a database error, say), the transfer is
    recorded failed with the reason instead, so it does not read ``running``
    until its lease runs out.
    """
    try:
        await _record_end(transfer_id, progress, error)
    except Exception as exc:
        logger.exception("Image transfer %s: its end was not recorded", transfer_id)
        error = error or f"The transfer's end could not be recorded: {type(exc).__name__}: {exc}"
        try:
            await _record_end(transfer_id, progress, error[:1000])
        except Exception:  # pragma: no cover - the lease runs out and startup fails the row
            logger.exception("Image transfer %s: its failure was not recorded either", transfer_id)
    logger.info(
        "Image transfer %s %s%s",
        transfer_id,
        "succeeded" if error is None else "failed",
        f": {error}" if error else "",
    )


async def _record_end(transfer_id: UUID, progress: Progress, error: str | None) -> None:
    """Write a job's end and its audit entry in one transaction."""
    async with _sessions() as db:
        transfer = await db.get(ImageTransfer, transfer_id)
        if transfer is None:  # pragma: no cover - the row went with its organization
            return
        now = _now()
        for column, value in progress.columns().items():
            setattr(transfer, column, value)
        transfer.notes = list(progress.notes)
        transfer.digest = progress.digest or transfer.digest
        transfer.media_type = progress.media_type or transfer.media_type
        transfer.finished_at = now
        transfer.updated_at = now
        transfer.lease_expires_at = None
        if error is None:
            transfer.status = ImageTransferStatus.SUCCEEDED.value
            transfer.error = None
            transfer.bytes_done = transfer.bytes_total or transfer.bytes_done
        else:
            transfer.status = ImageTransferStatus.FAILED.value
            transfer.error = error[:4000]
        await emit_audit_log(
            db=db,
            event_type="entity.imported",
            action=AuditAction.IMPORT,
            outcome=AuditOutcome.SUCCESS if error is None else AuditOutcome.FAILURE,
            resource_type=CONTAINER_IMAGE,
            resource_id=transfer.repository,
            resource_name=f"{transfer.repository}:{transfer.tag}",
            after_state=transfer_audit_state(transfer),
            org_id=transfer.org_id,
        )
        await db.commit()


# ---------------------------------------------------------------------------
# Reading and recovering rows
# ---------------------------------------------------------------------------


def effective_status(
    transfer: ImageTransfer, now: datetime | None = None
) -> tuple[str, str | None]:
    """The status and error a transfer is shown with.

    A row still ``queued`` or ``running`` whose lease ran out belongs to an
    API that stopped: it is shown failed, as the next startup will record.
    """
    lease = transfer.lease_expires_at
    if lease is not None and lease.tzinfo is None:
        lease = lease.replace(tzinfo=UTC)
    if transfer.status in _ACTIVE and lease is not None and lease < (now or _now()):
        return ImageTransferStatus.FAILED.value, INTERRUPTED
    return transfer.status, transfer.error


async def recover_interrupted_transfers(now: datetime | None = None) -> int:
    """Fail the transfers an API stopped in the middle of; remove work files nobody runs.

    A row counts as interrupted when it is still ``queued`` or ``running``
    and its lease has run out (or it never had one): another API instance
    may be running a row whose lease is live. Each gets the ``failure``
    audit entry its job never wrote. Returns how many rows were failed.
    """
    moment = now or _now()
    failed = 0
    async with bind_audit_context(system_audit_context("image_transfer")), _sessions() as db:
        rows = (
            (
                await db.execute(
                    select(ImageTransfer).where(
                        ImageTransfer.status.in_(_ACTIVE),
                        (ImageTransfer.lease_expires_at.is_(None))
                        | (ImageTransfer.lease_expires_at < moment),
                    )
                )
            )
            .scalars()
            .all()
        )
        for transfer in rows:
            transfer.status = ImageTransferStatus.FAILED.value
            transfer.error = INTERRUPTED
            transfer.finished_at = moment
            transfer.updated_at = moment
            transfer.lease_expires_at = None
            await emit_audit_log(
                db=db,
                event_type="entity.imported",
                action=AuditAction.IMPORT,
                outcome=AuditOutcome.FAILURE,
                resource_type=CONTAINER_IMAGE,
                resource_id=transfer.repository,
                resource_name=f"{transfer.repository}:{transfer.tag}",
                after_state=transfer_audit_state(transfer),
                extra_details={"started_by": transfer.created_by},
                org_id=transfer.org_id,
            )
            failed += 1
        await db.commit()
        live = set(
            (await db.execute(select(ImageTransfer.id).where(ImageTransfer.status.in_(_ACTIVE))))
            .scalars()
            .all()
        )
    _remove_orphaned_work_files(live | running_transfer_ids())
    if failed:
        logger.warning("Marked %d interrupted image transfer(s) failed", failed)
    return failed


def _remove_orphaned_work_files(live: set[UUID]) -> None:
    try:
        directory = work_dir()
        names = os.listdir(directory)
    except OSError as exc:  # pragma: no cover - an unusable directory fails the next transfer
        logger.warning("Image transfer directory not readable: %s", exc)
        return
    for name in names:
        match = _WORK_FILE_RE.match(name)
        if match and UUID(match.group(1)) not in live:
            remove_work_file(directory / name)


async def get_transfer(db: AsyncSession, transfer_id: UUID) -> ImageTransfer | None:
    """One transfer row (scoping is the caller's)."""
    return await db.get(ImageTransfer, transfer_id)
