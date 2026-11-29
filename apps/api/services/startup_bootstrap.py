# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""One-shot instance bootstrap from mounted Configuration Exchange YAML."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType

from ..audit import emit_audit_log
from ..models import ConfigExchangeRun, InventoryProviderConfig
from ..schemas_config_exchange import ConfigExchangePlanCounts, ImportRequest
from ..services.inventory.sync import (
    SyncConflictError,
    SyncProviderNotFoundError,
    run_provider_sync,
)
from ..services.sync.platform.errors import PlatformSyncError
from ..services.sync.serialization.adapters.flow import (
    PendingDefaultTargets,
    resolve_late_default_targets,
)
from ..services.sync.serialization.adapters.secret import (
    SecretBackendSyncAction,
    run_secret_backend_syncs,
)
from ..services.sync.serialization.layouts.single_yaml import import_single_yaml
from ..tenancy import UNSCOPED, current_org_id

logger = logging.getLogger(__name__)

BOOTSTRAP_ACTOR = "instance-bootstrap"
BOOTSTRAP_TRANSPORT = "inline"
BOOTSTRAP_LAYOUT = "single_yaml"
_BOOTSTRAP_LOCK_KEY = 0x48_45_47_45_4D_4F_4E_59

_process_bootstrap_lock = asyncio.Lock()

_SUMMARY_SECTIONS = (
    "secrets",
    "sites",
    "devices",
    "flows",
    "notification_destinations",
    "flow_subscriptions",
    "variables",
    "schedules",
    "webhooks",
    "flow_attachments",
    "git_repositories",
    "inventory_providers",
    "secret_backends",
    "file_repositories",
    "permission_overrides",
    "permission_action_overrides",
    "permission_step_up_overrides",
    "platform_settings",
)


@dataclass(frozen=True)
class BootstrapFile:
    """Loaded instance bootstrap bundle."""

    path: Path
    content: str

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def size_bytes(self) -> int:
        return len(self.content.encode("utf-8"))


@dataclass(frozen=True)
class StartupBootstrapResult:
    """Outcome of an instance bootstrap attempt."""

    status: str
    message: str
    files: list[str] = field(default_factory=list)
    content_sha256: str | None = None


def discover_bootstrap_files(bootstrap_dir: str | Path) -> list[Path]:
    """Return bootstrap YAML files in deterministic lexical order."""
    path = Path(bootstrap_dir)
    if not path.exists():
        return []
    if not path.is_dir():
        raise NotADirectoryError(f"Bootstrap path is not a directory: {path}")
    files = {*path.glob("*.yaml"), *path.glob("*.yml")}
    return sorted(files, key=lambda p: p.name)


def _load_bootstrap_files(paths: list[Path]) -> list[BootstrapFile]:
    bundles: list[BootstrapFile] = []
    for path in paths:
        content = path.read_text(encoding="utf-8")
        if not content.strip():
            raise ValueError(f"Bootstrap YAML file is empty: {path}")
        bundles.append(BootstrapFile(path=path, content=content))
    return bundles


def _content_sha256(bundles: list[BootstrapFile]) -> str:
    digest = hashlib.sha256()
    for bundle in bundles:
        digest.update(bundle.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(bundle.content.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def _summarize_import_result(result: Any) -> tuple[ConfigExchangePlanCounts, dict[str, Any]]:
    """Aggregate per-section counts from an ImportResult."""
    counts = ConfigExchangePlanCounts()
    summary: dict[str, Any] = {}
    for name in _SUMMARY_SECTIONS:
        section = getattr(result, name, None)
        if section is None:
            continue
        created = int(getattr(section, "created", 0) or 0)
        updated = int(getattr(section, "updated", 0) or 0)
        skipped = int(getattr(section, "skipped", 0) or 0)
        errors = len(getattr(section, "errors", []) or [])
        counts.created += created
        counts.updated += updated
        counts.skipped += skipped
        counts.errors += errors
        summary[name] = {
            "created": created,
            "updated": updated,
            "skipped": skipped,
            "errors": errors,
        }
    return counts, summary


def _merge_counts(
    total: ConfigExchangePlanCounts,
    addition: ConfigExchangePlanCounts,
) -> ConfigExchangePlanCounts:
    total.created += addition.created
    total.updated += addition.updated
    total.skipped += addition.skipped
    total.errors += addition.errors
    return total


def _merge_summary(target: dict[str, Any], addition: dict[str, Any]) -> dict[str, Any]:
    for section_name, section_counts in addition.items():
        current = target.setdefault(
            section_name,
            {"created": 0, "updated": 0, "skipped": 0, "errors": 0},
        )
        for key in ("created", "updated", "skipped", "errors"):
            current[key] = int(current.get(key, 0) or 0) + int(section_counts.get(key, 0) or 0)
    return target


def _collect_errors(result: Any) -> list[str]:
    errors: list[str] = []
    for name in _SUMMARY_SECTIONS:
        section = getattr(result, name, None)
        if section is None:
            continue
        errors.extend(str(error) for error in (getattr(section, "errors", []) or []))
    return errors


async def _run_secret_backend_post_commit_actions(
    db: AsyncSession,
    result: Any,
    actions: list[SecretBackendSyncAction],
) -> None:
    """Commit metadata first, then sync imported secret values to external backends.

    Skipped entirely when the import failed: bootstrap is all-or-nothing, and
    committing here would persist the partial import that the failure path is
    about to roll back.
    """
    if not actions or not result.success:
        return

    await db.commit()

    errors: list[str] = []
    for action in actions:
        try:
            await run_secret_backend_syncs(db, [action])
            await db.commit()
        except PlatformSyncError as exc:
            await db.rollback()
            errors.append(f"secret '{action.secret_name}': {exc.detail}")

    if not errors:
        return

    result.success = False
    result.secrets.errors.extend(errors)
    result.warnings.insert(
        0,
        "Secret backend sync failed after the database commit; metadata is durable, "
        "but some imported secret values require operator reconciliation.",
    )


async def _sync_bootstrap_inventory_providers(
    db: AsyncSession,
    *,
    attempted: set[str],
    warnings: list[str],
    retry: Sequence[str] | None = None,
) -> list[str]:
    """Materialize inventory from enabled providers imported so far.

    Called after each bundle import so a provider declared in an earlier bundle
    has its sites and devices present in inventory before a later bundle's flows
    are imported — letting a flow's preselected default targets resolve to real
    device ids at import time (a git inventory provider is the canonical case:
    its lab devices must exist before the flows that target them).

    Only enabled providers that have never completed a sync are attempted, each
    at most once per bootstrap. The work is best-effort: a sync failure
    (unreachable source of record, plugin error) is recorded as a warning and
    never fails bootstrap — the provider simply stays unsynced, exactly as it
    would today.

    Returns the ids whose sync did not finish ``ok``. ``retry`` names providers
    to sync again instead of selecting new ones: the final pass over that list
    is what lets a provider whose token ref points at a secret a *later* bundle
    defines come up synced at the end of bootstrap, rather than failing once
    and waiting for the first maintenance tick.
    """
    if retry is None:
        # Bootstrap runs under the default org (see main.py), but a provider may
        # belong to any org. Read the candidate list unscoped — like the periodic
        # inventory-sync maintenance job — and let ``run_provider_sync`` activate
        # each provider's own org for the tenancy guard.
        scope_token = current_org_id.set(UNSCOPED)
        try:
            provider_ids = (
                (
                    await db.execute(
                        select(InventoryProviderConfig.id)
                        .where(InventoryProviderConfig.deleted_at.is_(None))
                        .where(InventoryProviderConfig.enabled.is_(True))
                        .where(InventoryProviderConfig.last_sync_at.is_(None))
                        .order_by(InventoryProviderConfig.id.asc())
                    )
                )
                .scalars()
                .all()
            )
        finally:
            current_org_id.reset(scope_token)
        pending = [str(pid) for pid in provider_ids if str(pid) not in attempted]
    else:
        pending = list(retry)
    if not pending:
        return []

    # Durably persist the bundle(s) imported so far before materializing
    # inventory, so a best-effort sync failure below cannot roll back an
    # already-imported bundle.
    await db.commit()

    failed: list[str] = []
    for provider_id in pending:
        attempted.add(provider_id)
        try:
            result = await run_provider_sync(db, provider_id=provider_id, trigger_source="startup")
        except (SyncConflictError, SyncProviderNotFoundError) as exc:
            warnings.append(f"inventory provider {provider_id}: sync skipped ({exc})")
            continue
        except Exception as exc:  # noqa: BLE001 - bootstrap inventory sync is best-effort
            await db.rollback()
            warnings.append(f"inventory provider {provider_id}: sync failed ({exc})")
            logger.exception(
                "Instance bootstrap inventory provider sync failed",
                extra={"provider_id": provider_id},
            )
            failed.append(provider_id)
            continue

        logger.info(
            "Instance bootstrap synced inventory provider %s: status=%s added=%d updated=%d",
            provider_id,
            result.status,
            result.counts.items_added,
            result.counts.items_updated,
        )
        if result.status != "ok":
            warnings.append(
                f"inventory provider {provider_id}: sync finished with status {result.status}"
            )
            failed.append(provider_id)
    return failed


async def _resolve_bootstrap_default_targets(
    db: AsyncSession,
    *,
    pending: PendingDefaultTargets,
    warnings: list[str],
) -> None:
    """Resolve flow default targets that named devices inventory lacked at import.

    A flow is imported before the provider syncs that follow its bundle (and
    before the final retry pass), so a default target naming a device that only
    such a sync brings in is left out of the flow, with an import warning. Once
    every provider has had its last try, each of those fields is resolved again
    from the names in the bundle, under the org scope the flow was imported
    with. A field that gains devices is committed as a new flow version; names
    still missing stay out, because run creation only accepts device ids in a
    default, and each one is reported again as a warning.

    Best-effort like the provider syncs: a flow that cannot be resolved is a
    warning, never a bootstrap failure.
    """
    # Durably persist everything imported so far first, so a failure below
    # cannot roll back an already-imported bundle.
    await db.commit()

    for (org_id, flow_name), fields in pending.items():
        scope_token = current_org_id.set(org_id)
        try:
            checked = await resolve_late_default_targets(
                db, flow_name, fields, created_by=BOOTSTRAP_ACTOR
            )
            await db.commit()
        except Exception as exc:  # noqa: BLE001 - bootstrap resolution is best-effort
            await db.rollback()
            warnings.append(f"Flow '{flow_name}': resolving default targets again failed ({exc})")
            logger.exception(
                "Instance bootstrap default target resolution failed",
                extra={"flow_name": flow_name},
            )
            continue
        finally:
            current_org_id.reset(scope_token)

        missing_at_import = {gap.field_id: gap.missing for gap in fields}
        for gap in checked:
            resolved = [
                name for name in missing_at_import.get(gap.field_id, ()) if name not in gap.missing
            ]
            if resolved:
                logger.info(
                    "Instance bootstrap resolved default targets of field %r in flow %r: %s",
                    gap.field_id,
                    flow_name,
                    ", ".join(resolved),
                )
                warnings.append(
                    f"Flow '{flow_name}': default targets of field '{gap.field_id}' "
                    f"resolved after the inventory sync: {', '.join(resolved)}"
                )
            if gap.missing:
                warnings.append(
                    f"Flow '{flow_name}': default targets of field '{gap.field_id}' "
                    "still name devices that do not exist after the final inventory "
                    f"sync: {', '.join(gap.missing)}"
                )


def _bind_dialect_name(db: AsyncSession) -> str:
    bind = db.get_bind()
    return getattr(getattr(bind, "dialect", None), "name", "")


@asynccontextmanager
async def _bootstrap_lock(db: AsyncSession) -> AsyncGenerator[None, None]:
    """Serialize bootstrap work across API processes when PostgreSQL is available.

    The lock must be acquired and released on the *same* dedicated connection,
    held open for the entire bootstrap scope. `run_startup_bootstrap` calls
    `db.commit()`/`db.rollback()` multiple times while the lock is held, and an
    `AsyncSession`'s underlying connection can be returned to the pool on
    commit. Acquiring the session-scoped `pg_advisory_lock` via `db.execute()`
    would risk the matching `pg_advisory_unlock` running on a different pooled
    connection, stranding the lock and hanging all future bootstrap attempts.

    The dedicated connection comes from its own single-connection engine
    (rather than the app's main pool) so bootstrap never needs two
    simultaneous checkouts from the same pool: an undersized
    `HEGEMONY_DB_POOL_SIZE`/`HEGEMONY_DB_MAX_OVERFLOW` configuration could
    otherwise make the lock connection wait forever behind the session's own
    (still-open) connection.
    """
    if _bind_dialect_name(db) == "postgresql":
        # `db` is always bound to an `Engine` in this codebase (sessions come from
        # `async_session_factory`, which is bound to the app's `AsyncEngine`).
        bind = cast(Engine, db.get_bind())
        lock_engine = create_async_engine(bind.url, pool_size=1, max_overflow=0)
        try:
            async with lock_engine.connect() as lock_conn:
                await lock_conn.execute(
                    text("SELECT pg_advisory_lock(:lock_key)"),
                    {"lock_key": _BOOTSTRAP_LOCK_KEY},
                )
                try:
                    yield
                finally:
                    await lock_conn.execute(
                        text("SELECT pg_advisory_unlock(:lock_key)"),
                        {"lock_key": _BOOTSTRAP_LOCK_KEY},
                    )
        finally:
            await lock_engine.dispose()
        return

    async with _process_bootstrap_lock:
        yield


async def _has_successful_bootstrap_marker(db: AsyncSession) -> bool:
    rows = (
        (
            await db.execute(
                select(ConfigExchangeRun).where(
                    ConfigExchangeRun.operation == "import",
                    ConfigExchangeRun.layout == BOOTSTRAP_LAYOUT,
                    ConfigExchangeRun.transport == BOOTSTRAP_TRANSPORT,
                    ConfigExchangeRun.actor == BOOTSTRAP_ACTOR,
                    ConfigExchangeRun.status.in_(["success", "noop"]),
                )
            )
        )
        .scalars()
        .all()
    )
    return any((row.counts_json or {}).get("bootstrap") is True for row in rows)


async def _record_bootstrap_run(
    db: AsyncSession,
    *,
    started_at: datetime,
    status: str,
    counts: ConfigExchangePlanCounts,
    summary: dict[str, Any],
    files: list[dict[str, Any]],
    content_sha256: str | None,
    warnings: list[str],
    errors: list[str],
) -> str:
    finished_at = datetime.now(UTC)
    duration_ms = max(0, int((finished_at - started_at).total_seconds() * 1000))
    correlation_id = str(uuid4())
    # The bootstrap import is a config-exchange import with no request
    # behind it; its audit entry mirrors the route's top-level entry so the
    # audit log shows what the instance was seeded with, and by what.
    await emit_audit_log(
        db,
        "config_exchange.import",
        AuditAction.IMPORT,
        AuditOutcome.SUCCESS if status in {"success", "noop"} else AuditOutcome.FAILURE,
        AuditResourceType.CONFIG_EXCHANGE,
        correlation_id,
        actor_sub=BOOTSTRAP_ACTOR,
        actor_username=BOOTSTRAP_ACTOR,
        extra_details={
            "correlation_id": correlation_id,
            "layout": BOOTSTRAP_LAYOUT,
            "transport": BOOTSTRAP_TRANSPORT,
            "status": status,
            "counts": counts.model_dump(mode="json"),
            "summary": summary,
            "files": files,
            "content_sha256": content_sha256,
            "warnings": warnings,
            "errors": errors,
        },
        org_id=None,
    )
    db.add(
        ConfigExchangeRun(
            correlation_id=correlation_id,
            operation="import",
            layout=BOOTSTRAP_LAYOUT,
            transport=BOOTSTRAP_TRANSPORT,
            actor=BOOTSTRAP_ACTOR,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=duration_ms,
            counts_json={
                **counts.model_dump(mode="json"),
                "bootstrap": True,
                "content_sha256": content_sha256,
                "files": files,
                "summary": summary,
                "warnings": warnings,
                "errors": errors,
            },
        )
    )
    return correlation_id


async def run_startup_bootstrap(
    db: AsyncSession | None,
    *,
    bootstrap_dir: str | Path,
    enable_schedules: bool = False,
) -> StartupBootstrapResult:
    """Import mounted bootstrap YAML once for the current database."""
    paths = discover_bootstrap_files(bootstrap_dir)
    if not paths:
        return StartupBootstrapResult(
            status="empty",
            message=f"No instance bootstrap YAML files found in {bootstrap_dir}",
        )

    if db is None:
        raise TypeError("db is required when instance bootstrap YAML files are present")

    file_names = [path.name for path in paths]
    path_metadata = [{"name": path.name} for path in paths]

    async with _bootstrap_lock(db):
        if await _has_successful_bootstrap_marker(db):
            return StartupBootstrapResult(
                status="skipped",
                message="Instance bootstrap already applied for this database",
                files=file_names,
            )

        started_at = datetime.now(UTC)
        aggregate_counts = ConfigExchangePlanCounts()
        aggregate_summary: dict[str, Any] = {}
        warnings: list[str] = []
        errors: list[str] = []
        bundles: list[BootstrapFile] = []
        content_sha256: str | None = None
        synced_provider_ids: set[str] = set()
        failed_provider_ids: list[str] = []
        pending_default_targets: PendingDefaultTargets = {}

        try:
            bundles = _load_bootstrap_files(paths)
            content_sha256 = _content_sha256(bundles)
            file_metadata = [
                {"name": bundle.name, "bytes": bundle.size_bytes} for bundle in bundles
            ]

            for bundle in bundles:
                post_commit_actions: list[SecretBackendSyncAction] = []
                result = await import_single_yaml(
                    ImportRequest(yaml_content=bundle.content, dry_run=False),
                    db,
                    created_by=BOOTSTRAP_ACTOR,
                    post_commit_actions=post_commit_actions,
                    force_schedule_disabled=not enable_schedules,
                    pending_default_targets=pending_default_targets,
                    # The bundles are mounted by whoever deploys the instance,
                    # who is at least an admin: container host-access options
                    # in a flow are imported as an admin's would be.
                    allow_host_access=True,
                )
                await _run_secret_backend_post_commit_actions(db, result, post_commit_actions)

                if result.success:
                    failed_provider_ids.extend(
                        await _sync_bootstrap_inventory_providers(
                            db, attempted=synced_provider_ids, warnings=warnings
                        )
                    )

                counts, summary = _summarize_import_result(result)
                _merge_counts(aggregate_counts, counts)
                _merge_summary(aggregate_summary, summary)
                warnings.extend(str(warning) for warning in (result.warnings or []))

                if not result.success:
                    bundle_errors = _collect_errors(result)
                    if not bundle_errors:
                        bundle_errors = [str(warning) for warning in (result.warnings or [])] or [
                            "Import result reported failure without details"
                        ]
                    errors.extend(f"{bundle.name}: {error}" for error in bundle_errors)

            if errors or aggregate_counts.errors:
                raise RuntimeError(
                    "Instance bootstrap import failed with "
                    f"{aggregate_counts.errors or len(errors)} error(s): {errors}"
                )

            # One more pass over the providers that failed after their own
            # bundle: everything is imported now, so a secret or backend a later
            # bundle defined is in place.
            if failed_provider_ids:
                await _sync_bootstrap_inventory_providers(
                    db,
                    attempted=synced_provider_ids,
                    warnings=warnings,
                    retry=list(dict.fromkeys(failed_provider_ids)),
                )

            # Flows whose default targets named devices a provider had not
            # brought in yet: resolve them now that every provider has synced.
            if pending_default_targets:
                await _resolve_bootstrap_default_targets(
                    db, pending=pending_default_targets, warnings=warnings
                )

            status = "success" if aggregate_counts.created + aggregate_counts.updated else "noop"
            await _record_bootstrap_run(
                db,
                started_at=started_at,
                status=status,
                counts=aggregate_counts,
                summary=aggregate_summary,
                files=file_metadata,
                content_sha256=content_sha256,
                warnings=warnings,
                errors=[],
            )
            await db.commit()
            logger.info(
                "Instance bootstrap imported %d file(s): created=%d updated=%d skipped=%d",
                len(bundles),
                aggregate_counts.created,
                aggregate_counts.updated,
                aggregate_counts.skipped,
            )
            return StartupBootstrapResult(
                status="applied",
                message="Instance bootstrap applied",
                files=file_names,
                content_sha256=content_sha256,
            )
        except Exception as exc:
            # Recording the failed run is best-effort: if the database is the
            # problem, the bookkeeping writes below would otherwise replace the
            # original import error as the startup failure.
            try:
                await db.rollback()
                await _record_bootstrap_run(
                    db,
                    started_at=started_at,
                    status="failed",
                    counts=aggregate_counts,
                    summary=aggregate_summary,
                    files=(
                        [{"name": bundle.name, "bytes": bundle.size_bytes} for bundle in bundles]
                        if bundles
                        else path_metadata
                    ),
                    content_sha256=content_sha256,
                    warnings=warnings,
                    errors=errors or [str(exc)],
                )
                await db.commit()
            except Exception:
                logger.exception(
                    "Failed to record failed instance bootstrap run; "
                    "raising the original import error"
                )
            raise RuntimeError(f"Instance bootstrap import failed: {exc}") from exc


__all__ = [
    "BOOTSTRAP_ACTOR",
    "StartupBootstrapResult",
    "discover_bootstrap_files",
    "run_startup_bootstrap",
]
