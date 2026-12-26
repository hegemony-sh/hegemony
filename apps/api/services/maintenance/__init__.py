# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Registry and runner for internal API-owned maintenance jobs, the enabled extensions' included."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.enums import MaintenanceJobHealth, MaintenanceJobStatus
from packages.core.extensions import ExtensionJob, ExtensionJobResult, extension_job_name
from packages.core.settings import Settings, get_settings

from ...audit_context import bind_audit_context, system_audit_context
from ...models import MaintenanceJob

logger = logging.getLogger(__name__)

MaintenanceJobHandler = Callable[[AsyncSession, datetime], Awaitable["JobResult"]]
LeaseSessionFactory = async_sessionmaker[AsyncSession]


def get_rowcount(result: Any) -> int | None:
    """Return a non-negative DML rowcount, or None when the driver reports unknown."""
    value = getattr(result, "rowcount", None)
    if value is None:
        return None
    count = int(value)
    return count if count >= 0 else None


@dataclass(frozen=True)
class JobSpec:
    """Registered maintenance job metadata."""

    name: str
    interval_seconds: int
    handler: MaintenanceJobHandler
    lease_seconds: int
    description: str = ""


@dataclass(frozen=True)
class JobResult:
    """Result returned by a maintenance job handler."""

    scanned: int = 0
    affected: int = 0
    notes: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class JobRunSummary:
    """Summary for a job that was executed."""

    name: str
    status: MaintenanceJobStatus
    scanned: int = 0
    affected: int = 0
    duration_ms: int = 0
    error: str | None = None
    notes: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class JobSkipSummary:
    """Summary for a job that was skipped."""

    name: str
    reason: str
    next_run_at: datetime | None = None


@dataclass(frozen=True)
class MaintenanceTickResult:
    """Maintenance tick result."""

    ran: list[JobRunSummary]
    skipped: list[JobSkipSummary]


@dataclass(frozen=True)
class JobState:
    """Read-only state for a registered maintenance job."""

    name: str
    description: str
    enabled: bool
    interval_seconds: int
    lease_seconds: int
    last_status: MaintenanceJobStatus | None
    last_started_at: datetime | None
    last_finished_at: datetime | None
    next_run_at: datetime | None
    last_duration_ms: int
    last_scanned: int
    last_affected: int
    last_error: str | None
    notes: dict[str, Any]
    is_overdue: bool
    is_running_stale: bool
    health: MaintenanceJobHealth
    # A run asked for with request_job_run that no tick has claimed yet.
    run_requested_at: datetime | None = None


MAINTENANCE_REGISTRY: dict[str, JobSpec] = {}

JOB_DESCRIPTIONS = {
    "run_status_sync": "Reconciles stale non-terminal run rows with Temporal workflow state.",
    "approval_timeouts": "Expires pending approval requests whose configured timeout elapsed.",
    "stale_monitors": "Stops monitor rows whose parent run is already terminal.",
    "run_event_pruning": "Deletes old run events for terminal runs after the retention window.",
    "platform_sync_export": "Exports the platform's configuration to Git for platform sync profiles whose schedule is due.",
    "inventory_provider_sync": "Refreshes external inventory providers whose per-provider sync interval has elapsed, after releasing sync claims whose lease expired.",
    "connection_checks": "Tests the connection of each enabled secret backend and each file repository whose last test is older than HEGEMONY_MAINTENANCE_CONNECTION_CHECK_INTERVAL_SECONDS, and keeps the outcome as its health.",
    "file_repository_backfill": "Ensures every active organization has its internal file repository provisioned and the bundled object store has its buckets.",
    "sandbox_image_pruning": "Reclaims dangling images and build cache on the container sandbox daemon.",
    "audit_log_retention": "Deletes audit log entries older than HEGEMONY_AUDIT_RETENTION_DAYS in bounded batches; no-op while unset.",
    "file_upload_expiry": "Discards resumable file uploads left unfinished for HEGEMONY_FILE_UPLOAD_EXPIRY_HOURS, with the parts they sent to the object store.",
    "internal_idempotency_key_pruning": "Deletes the kept answers of services' internal writes (Idempotency-Key) older than HEGEMONY_INTERNAL_IDEMPOTENCY_RETENTION_HOURS.",
    "inventory_sync_history_retention": "Deletes inventory sync history rows older than HEGEMONY_INVENTORY_SYNC_HISTORY_RETENTION_DAYS in bounded batches, keeping each provider's newest runs and any running row.",
}


def register(spec: JobSpec) -> None:
    """Register a maintenance job spec."""
    if spec.name in MAINTENANCE_REGISTRY:
        raise ValueError(f"Maintenance job already registered: {spec.name}")
    MAINTENANCE_REGISTRY[spec.name] = spec


def build_default_registry(settings: Settings | None = None) -> dict[str, JobSpec]:
    """Build default job registry using current settings."""
    from .jobs.approval_timeouts import run as approval_timeouts
    from .jobs.audit_log_retention import run as audit_log_retention
    from .jobs.connection_checks import (
        POLL_SECONDS as CONNECTION_CHECK_POLL_SECONDS,
        run as connection_checks,
    )
    from .jobs.file_repository_backfill import run as file_repository_backfill
    from .jobs.file_upload_expiry import run as file_upload_expiry
    from .jobs.internal_idempotency_key_pruning import run as internal_idempotency_key_pruning
    from .jobs.inventory_provider_sync import run as inventory_provider_sync
    from .jobs.inventory_sync_history_retention import run as inventory_sync_history_retention
    from .jobs.platform_sync_export import run as platform_sync_export
    from .jobs.run_event_pruning import run as run_event_pruning
    from .jobs.run_status_sync import run as run_status_sync
    from .jobs.sandbox_image_pruning import run as sandbox_image_pruning
    from .jobs.stale_monitors import run as stale_monitors

    settings = settings or get_settings()
    lease_seconds = settings.maintenance_job_lease_seconds
    return {
        "run_status_sync": JobSpec(
            name="run_status_sync",
            interval_seconds=settings.maintenance_run_status_sync_interval_seconds,
            handler=run_status_sync,
            lease_seconds=lease_seconds,
            description=JOB_DESCRIPTIONS["run_status_sync"],
        ),
        "approval_timeouts": JobSpec(
            name="approval_timeouts",
            interval_seconds=settings.maintenance_approval_timeouts_interval_seconds,
            handler=approval_timeouts,
            lease_seconds=lease_seconds,
            description=JOB_DESCRIPTIONS["approval_timeouts"],
        ),
        "stale_monitors": JobSpec(
            name="stale_monitors",
            interval_seconds=settings.maintenance_stale_monitors_interval_seconds,
            handler=stale_monitors,
            lease_seconds=lease_seconds,
            description=JOB_DESCRIPTIONS["stale_monitors"],
        ),
        "run_event_pruning": JobSpec(
            name="run_event_pruning",
            interval_seconds=settings.maintenance_run_event_pruning_interval_seconds,
            handler=run_event_pruning,
            lease_seconds=lease_seconds,
            description=JOB_DESCRIPTIONS["run_event_pruning"],
        ),
        "platform_sync_export": JobSpec(
            name="platform_sync_export",
            interval_seconds=settings.maintenance_platform_sync_export_interval_seconds,
            handler=platform_sync_export,
            lease_seconds=lease_seconds,
            description=JOB_DESCRIPTIONS["platform_sync_export"],
        ),
        "inventory_provider_sync": JobSpec(
            name="inventory_provider_sync",
            interval_seconds=settings.maintenance_inventory_provider_sync_interval_seconds,
            handler=inventory_provider_sync,
            lease_seconds=lease_seconds,
            description=JOB_DESCRIPTIONS["inventory_provider_sync"],
        ),
        "connection_checks": JobSpec(
            name="connection_checks",
            # The setting is how often one connection is tested. The job looks
            # for due ones more often, so a new or edited one is not left
            # untested for a whole interval.
            interval_seconds=min(
                settings.maintenance_connection_check_interval_seconds,
                CONNECTION_CHECK_POLL_SECONDS,
            ),
            handler=connection_checks,
            lease_seconds=lease_seconds,
            description=JOB_DESCRIPTIONS["connection_checks"],
        ),
        "file_repository_backfill": JobSpec(
            name="file_repository_backfill",
            interval_seconds=settings.maintenance_file_repository_backfill_interval_seconds,
            handler=file_repository_backfill,
            lease_seconds=lease_seconds,
            description=JOB_DESCRIPTIONS["file_repository_backfill"],
        ),
        "sandbox_image_pruning": JobSpec(
            name="sandbox_image_pruning",
            interval_seconds=settings.maintenance_sandbox_image_pruning_interval_seconds,
            handler=sandbox_image_pruning,
            lease_seconds=lease_seconds,
            description=JOB_DESCRIPTIONS["sandbox_image_pruning"],
        ),
        "file_upload_expiry": JobSpec(
            name="file_upload_expiry",
            interval_seconds=settings.maintenance_file_upload_expiry_interval_seconds,
            handler=file_upload_expiry,
            lease_seconds=lease_seconds,
            description=JOB_DESCRIPTIONS["file_upload_expiry"],
        ),
        "internal_idempotency_key_pruning": JobSpec(
            name="internal_idempotency_key_pruning",
            interval_seconds=settings.maintenance_internal_idempotency_key_pruning_interval_seconds,
            handler=internal_idempotency_key_pruning,
            lease_seconds=lease_seconds,
            description=JOB_DESCRIPTIONS["internal_idempotency_key_pruning"],
        ),
        "audit_log_retention": JobSpec(
            name="audit_log_retention",
            interval_seconds=settings.maintenance_audit_log_retention_interval_seconds,
            handler=audit_log_retention,
            lease_seconds=lease_seconds,
            description=JOB_DESCRIPTIONS["audit_log_retention"],
        ),
        "inventory_sync_history_retention": JobSpec(
            name="inventory_sync_history_retention",
            interval_seconds=(
                settings.maintenance_inventory_sync_history_retention_interval_seconds
            ),
            handler=inventory_sync_history_retention,
            lease_seconds=lease_seconds,
            description=JOB_DESCRIPTIONS["inventory_sync_history_retention"],
        ),
    }


def _extension_job_handler(installed: Any, job: ExtensionJob) -> MaintenanceJobHandler:
    """A maintenance handler that runs an extension's job with the extension's context."""

    async def handler(db: AsyncSession, now: datetime) -> JobResult:
        from ..extensions import extension_context

        result = await job.run(extension_context(installed, get_settings()), db, now)
        if not isinstance(result, ExtensionJobResult):
            raise TypeError(
                f"The {installed.id} extension's job {job.name} returned "
                f"{type(result).__name__}, not an ExtensionJobResult"
            )
        return JobResult(
            scanned=int(result.scanned), affected=int(result.affected), notes=dict(result.notes)
        )

    return handler


async def extension_job_specs(
    db: AsyncSession, settings: Settings | None = None
) -> dict[str, JobSpec]:
    """The jobs of the extensions enabled now, under their listed names (``<id>:<job>``).

    A disabled extension's jobs are not listed and never run; its rows in
    ``maintenance_jobs`` stay, so turning it on again keeps their history.
    """
    from ..extensions import enabled_extensions

    settings = settings or get_settings()
    specs: dict[str, JobSpec] = {}
    for installed in await enabled_extensions(db):
        for job in installed.extension.jobs:
            name = extension_job_name(installed.id, job.name)
            specs[name] = JobSpec(
                name=name,
                interval_seconds=job.interval_seconds,
                handler=_extension_job_handler(installed, job),
                lease_seconds=settings.maintenance_job_lease_seconds,
                description=job.description,
            )
    return specs


async def _current_registry(db: AsyncSession) -> dict[str, JobSpec]:
    """The platform's jobs, then the enabled extensions' jobs."""
    return {**(MAINTENANCE_REGISTRY or build_default_registry()), **await extension_job_specs(db)}


async def request_job_run(db: AsyncSession, name: str, *, now: datetime | None = None) -> None:
    """Ask for a run of the job ``name`` at the next maintenance tick, whatever its interval.

    A job running now runs again after it finishes. The request stays until a
    tick claims a run, so it survives an API restart; it does not commit.
    """
    now = _as_utc(now or datetime.now(UTC))
    await _ensure_job_row(db, name, now)
    await db.execute(
        update(MaintenanceJob)
        .where(MaintenanceJob.name == name)
        .values(run_requested_at=now, updated_at=now)
    )


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


async def _ensure_job_row(db: AsyncSession, name: str, now: datetime) -> None:
    """Create a job state row if missing without failing on races."""
    bind = db.get_bind()
    dialect_name = bind.dialect.name if bind is not None else "postgresql"
    if dialect_name == "sqlite":
        stmt = text(
            "INSERT OR IGNORE INTO maintenance_jobs (name, last_notes_json, updated_at) "
            "VALUES (:name, :last_notes_json, :updated_at)"
        )
        params = {"name": name, "last_notes_json": "{}", "updated_at": now}
    else:
        stmt = text(
            "INSERT INTO maintenance_jobs (name, last_notes_json, updated_at) "
            "VALUES (:name, '{}'::jsonb, :updated_at) ON CONFLICT (name) DO NOTHING"
        )
        params = {"name": name, "updated_at": now}
    await db.execute(stmt, params)
    await db.flush()


def _next_run_at(row: MaintenanceJob | None, spec: JobSpec) -> datetime | None:
    if row is None or row.last_finished_at is None or spec.interval_seconds <= 0:
        return None
    return _as_utc(row.last_finished_at) + timedelta(seconds=spec.interval_seconds)


def _is_running_stale(row: MaintenanceJob | None, now: datetime) -> bool:
    if row is None or row.last_status != MaintenanceJobStatus.RUNNING:
        return False
    lease_expires_at = _as_utc(row.lease_expires_at) if row.lease_expires_at else None
    return lease_expires_at is not None and lease_expires_at <= now


def _derive_job_health(
    row: MaintenanceJob | None,
    *,
    enabled: bool,
    is_overdue: bool,
    is_running_stale: bool,
) -> MaintenanceJobHealth:
    if not enabled:
        return MaintenanceJobHealth.DISABLED
    if is_running_stale:
        return MaintenanceJobHealth.STALE_RUNNING
    if row is not None and row.last_status == MaintenanceJobStatus.RUNNING:
        return MaintenanceJobHealth.RUNNING
    if row is None or row.last_status is None or row.last_finished_at is None:
        return MaintenanceJobHealth.NEVER_RUN
    if row.last_status == MaintenanceJobStatus.FAILED:
        return MaintenanceJobHealth.FAILED
    if is_overdue:
        return MaintenanceJobHealth.OVERDUE
    return MaintenanceJobHealth.HEALTHY


def _skip_reason(row: MaintenanceJob | None, spec: JobSpec, now: datetime) -> str:
    if row is None:
        return "claim_conflict"
    if row.last_status == MaintenanceJobStatus.RUNNING:
        lease_expires_at = _as_utc(row.lease_expires_at) if row.lease_expires_at else None
        if lease_expires_at is None or lease_expires_at > now:
            return "running"
    next_run_at = _next_run_at(row, spec)
    if next_run_at and next_run_at > now and row.run_requested_at is None:
        return "not_due"
    return "claim_conflict"


async def _claim_job(db: AsyncSession, spec: JobSpec, now: datetime) -> JobSkipSummary | None:
    """Atomically claim a due job or return the skip reason."""
    if spec.interval_seconds <= 0:
        return JobSkipSummary(name=spec.name, reason="disabled")

    await _ensure_job_row(db, spec.name, now)
    due_cutoff = now - timedelta(seconds=spec.interval_seconds)
    lease_until = now + timedelta(seconds=spec.lease_seconds)

    not_running = or_(
        MaintenanceJob.last_status.is_(None),
        MaintenanceJob.last_status != MaintenanceJobStatus.RUNNING,
    )
    due = or_(
        MaintenanceJob.last_finished_at.is_(None),
        MaintenanceJob.last_finished_at <= due_cutoff,
        MaintenanceJob.run_requested_at.is_not(None),
    )
    stale_running = and_(
        MaintenanceJob.last_status == MaintenanceJobStatus.RUNNING,
        MaintenanceJob.lease_expires_at.is_not(None),
        MaintenanceJob.lease_expires_at <= now,
    )

    result = await db.execute(
        update(MaintenanceJob)
        .where(MaintenanceJob.name == spec.name)
        .where(or_(stale_running, and_(not_running, due)))
        .values(
            last_status=MaintenanceJobStatus.RUNNING,
            last_started_at=now,
            last_error=None,
            lease_expires_at=lease_until,
            run_requested_at=None,
            updated_at=now,
        )
    )
    await db.commit()

    if get_rowcount(result) == 1:
        return None

    row = await db.get(MaintenanceJob, spec.name)
    return JobSkipSummary(
        name=spec.name,
        reason=_skip_reason(row, spec, now),
        next_run_at=_next_run_at(row, spec),
    )


async def _finish_job(
    db: AsyncSession,
    *,
    spec: JobSpec,
    status: MaintenanceJobStatus,
    finished_at: datetime,
    duration_ms: int,
    result: JobResult | None,
    error: str | None,
) -> None:
    await db.execute(
        update(MaintenanceJob)
        .where(MaintenanceJob.name == spec.name)
        .values(
            last_status=status,
            last_finished_at=finished_at,
            last_duration_ms=duration_ms,
            last_scanned=result.scanned if result else 0,
            last_affected=result.affected if result else 0,
            last_error=error,
            last_notes_json=result.notes if result else {},
            lease_expires_at=None,
            updated_at=finished_at,
        )
    )
    await db.commit()


def _lease_session_factory_for(db: AsyncSession) -> LeaseSessionFactory:
    """Create independent sessions bound to the same engine as the handler session."""
    bind = db.bind
    if bind is not None:
        return async_sessionmaker(bind, expire_on_commit=False, class_=AsyncSession)

    from ...db import async_session_factory

    return async_session_factory


def _lease_renew_interval_seconds(spec: JobSpec) -> float:
    """Renew long-running leases often enough while avoiding chatty updates."""
    return max(1.0, min(60.0, spec.lease_seconds / 2))


async def _renew_job_lease_once(
    session_factory: LeaseSessionFactory,
    spec: JobSpec,
    claimed_at: datetime,
    *,
    now: datetime | None = None,
) -> bool:
    """Extend the active lease for a claimed job using an independent DB session."""
    renewed_at = _as_utc(now or datetime.now(UTC))
    lease_until = renewed_at + timedelta(seconds=spec.lease_seconds)

    async with session_factory() as lease_db:
        result = await lease_db.execute(
            update(MaintenanceJob)
            .where(MaintenanceJob.name == spec.name)
            .where(MaintenanceJob.last_status == MaintenanceJobStatus.RUNNING)
            .where(MaintenanceJob.last_started_at == claimed_at)
            .values(lease_expires_at=lease_until, updated_at=renewed_at)
        )
        await lease_db.commit()

    return get_rowcount(result) == 1


async def _renew_job_lease_periodically(
    session_factory: LeaseSessionFactory,
    spec: JobSpec,
    claimed_at: datetime,
) -> None:
    """Keep a claimed maintenance job lease alive until its handler finishes."""
    interval_seconds = _lease_renew_interval_seconds(spec)
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            renewed = await _renew_job_lease_once(session_factory, spec, claimed_at)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Cancelled mid-write, the session can fail to close, and that
            # error replaces the cancellation. Renewing on would leave the job
            # waiting for this task forever.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise asyncio.CancelledError from None
            logger.exception(
                "Failed to renew maintenance job lease: %s",
                spec.name,
                extra={"action": "maintenance_job_lease_renew_failed", "job": spec.name},
            )
            continue

        if not renewed:
            logger.warning(
                "Stopping maintenance lease renewal because claim no longer matches: %s",
                spec.name,
                extra={"action": "maintenance_job_lease_renew_stopped", "job": spec.name},
            )
            return


async def _run_claimed_job(db: AsyncSession, spec: JobSpec, now: datetime) -> JobRunSummary:
    start = time.monotonic()
    job_result: JobResult | None = None
    error: str | None = None
    status = MaintenanceJobStatus.SUCCESS
    lease_renewal_task = asyncio.create_task(
        _renew_job_lease_periodically(_lease_session_factory_for(db), spec, now),
        name=f"maintenance-lease-renewal-{spec.name}",
    )

    try:
        logger.info(
            "Maintenance job starting: %s",
            spec.name,
            extra={"action": "maintenance_job_start", "job": spec.name},
        )
        async with bind_audit_context(system_audit_context("maintenance")):
            job_result = await spec.handler(db, now)
    except Exception as exc:
        await db.rollback()
        status = MaintenanceJobStatus.FAILED
        error = str(exc)[:2000]
        logger.exception(
            "Maintenance job failed: %s",
            spec.name,
            extra={"action": "maintenance_job_failed", "job": spec.name},
        )
    finally:
        lease_renewal_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await lease_renewal_task

    finished_at = datetime.now(UTC)
    duration_ms = int((time.monotonic() - start) * 1000)
    await _finish_job(
        db,
        spec=spec,
        status=status,
        finished_at=finished_at,
        duration_ms=duration_ms,
        result=job_result,
        error=error,
    )

    scanned = job_result.scanned if job_result else 0
    affected = job_result.affected if job_result else 0
    notes = job_result.notes if job_result else {}
    logger.info(
        "Maintenance job finished: %s status=%s scanned=%d affected=%d duration_ms=%d",
        spec.name,
        status.value,
        scanned,
        affected,
        duration_ms,
        extra={
            "action": "maintenance_job_finished",
            "job": spec.name,
            "status": status.value,
            "scanned": scanned,
            "affected": affected,
            "duration_ms": duration_ms,
        },
    )
    return JobRunSummary(
        name=spec.name,
        status=status,
        scanned=scanned,
        affected=affected,
        duration_ms=duration_ms,
        error=error,
        notes=notes,
    )


async def run_due_jobs(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    registry: Mapping[str, JobSpec] | None = None,
) -> MaintenanceTickResult:
    """Run all due maintenance jobs and return a tick summary."""
    now = now or datetime.now(UTC)
    now = _as_utc(now)
    registry = registry if registry is not None else await _current_registry(db)

    ran: list[JobRunSummary] = []
    skipped: list[JobSkipSummary] = []

    for spec in registry.values():
        skip = await _claim_job(db, spec, now)
        if skip is not None:
            skipped.append(skip)
            continue
        ran.append(await _run_claimed_job(db, spec, now))

    return MaintenanceTickResult(ran=ran, skipped=skipped)


async def list_job_states(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    registry: Mapping[str, JobSpec] | None = None,
    maintenance_enabled: bool | None = None,
) -> list[JobState]:
    """Return registered maintenance jobs with persisted and derived state."""
    now = _as_utc(now or datetime.now(UTC))
    registry = registry if registry is not None else await _current_registry(db)
    if maintenance_enabled is None:
        maintenance_enabled = get_settings().maintenance_enabled

    names = list(registry.keys())
    rows_by_name: dict[str, MaintenanceJob] = {}
    if names:
        result = await db.execute(select(MaintenanceJob).where(MaintenanceJob.name.in_(names)))
        rows_by_name = {row.name: row for row in result.scalars().all()}

    states: list[JobState] = []
    for spec in registry.values():
        row = rows_by_name.get(spec.name)
        enabled = bool(maintenance_enabled and spec.interval_seconds > 0)
        next_run_at = _next_run_at(row, spec) if enabled else None
        is_running_stale = _is_running_stale(row, now)
        is_running = row is not None and row.last_status == MaintenanceJobStatus.RUNNING
        is_overdue = bool(
            enabled and next_run_at is not None and next_run_at <= now and not is_running
        )
        health = _derive_job_health(
            row,
            enabled=enabled,
            is_overdue=is_overdue,
            is_running_stale=is_running_stale,
        )
        notes = (
            row.last_notes_json if row is not None and isinstance(row.last_notes_json, dict) else {}
        )
        states.append(
            JobState(
                name=spec.name,
                description=spec.description or JOB_DESCRIPTIONS.get(spec.name, ""),
                enabled=enabled,
                interval_seconds=spec.interval_seconds,
                lease_seconds=spec.lease_seconds,
                last_status=row.last_status if row else None,
                last_started_at=_as_utc(row.last_started_at)
                if row and row.last_started_at
                else None,
                last_finished_at=(
                    _as_utc(row.last_finished_at) if row and row.last_finished_at else None
                ),
                next_run_at=next_run_at,
                last_duration_ms=row.last_duration_ms or 0 if row else 0,
                last_scanned=row.last_scanned or 0 if row else 0,
                last_affected=row.last_affected or 0 if row else 0,
                last_error=row.last_error if row else None,
                notes=notes,
                is_overdue=is_overdue,
                is_running_stale=is_running_stale,
                health=health,
                run_requested_at=(
                    _as_utc(row.run_requested_at) if row and row.run_requested_at else None
                ),
            )
        )

    return states
