# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Inventory syncs that steps start (the step SDK's ``services.sync_inventory``).

A handler that declares ``syncs_inventory`` (``inventory.sync``) asks for a
sync of one of its run organization's inventory providers, so a flow can see
a device the source created moments ago. The worker forwards the call to the
internal API, which calls this module. It decides whether the call is allowed
and carries it out:

- Only a step whose handler declares ``syncs_inventory`` and whose step run is
  running may call, and only while its run has not ended.
- The provider is named by its id or by its name, and only the run
  organization's own providers are found: a shared flow running for an
  organization syncs that organization's providers, never another's.
- Starting a sync is an admin action and flows are written by editors, so
  the provider must be enabled and an admin must have switched on
  ``step_sync_enabled`` for it.
- With ``max_age_seconds``, nothing runs when the provider's last sync
  succeeded no longer ago than that (status ``fresh``): a loop or a busy flow
  does not sync the same source over and over.
- When another sync of the provider is running, nothing runs either (status
  ``busy``); the step decides whether to wait and ask again.
- A sync is recorded with ``trigger_source = 'flow'`` and audited with the
  run and step as the actor, like the manual sync route.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import StepStatus
from packages.core.step_handlers.registry import syncs_inventory

from ..audit import emit_audit_log
from ..models import InventoryProviderConfig, Run, StepRun
from .inventory.cache import get_preview_cache
from .inventory.sync import (
    SyncConflictError,
    SyncProviderDisabledError,
    SyncProviderNotFoundError,
    SyncResult,
    run_provider_sync,
)
from .run_tokens import run_step_ref
from .statuses import TERMINAL_RUN_STATUSES

logger = logging.getLogger(__name__)

#: The longest ``max_age_seconds`` a step may ask for: a week, as the sync interval.
MAX_AGE_SECONDS = 86400 * 7

StepSyncStatus = Literal["ok", "partial", "error", "fresh", "busy"]


class StepInventoryError(Exception):
    """A refused call, with the HTTP status the internal API answers.

    403 refused, 404 unknown run, step run or provider, 409 the run or step
    has ended or the provider is disabled, 422 an ambiguous provider name.
    """

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class StepSyncOutcome:
    """What a step's sync request did.

    ``result`` is the sync that ran (``ok``, ``partial`` or ``error``), or
    None when none ran (``fresh``, ``busy``). ``last_sync_at`` is when the
    provider's last sync ended, after this call.
    """

    provider_id: str
    provider_name: str
    provider_type: str
    status: StepSyncStatus
    result: SyncResult | None
    last_sync_at: datetime | None


async def _running_step(db: AsyncSession, run_id: UUID, step_run_id: UUID) -> tuple[Run, StepRun]:
    run = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
    if run is None:
        raise StepInventoryError(404, "Run not found")
    if run.status in TERMINAL_RUN_STATUSES:
        raise StepInventoryError(409, "The run has ended")
    step_run = (
        await db.execute(select(StepRun).where(StepRun.id == step_run_id, StepRun.run_id == run_id))
    ).scalar_one_or_none()
    if step_run is None:
        raise StepInventoryError(404, "Step run not found in this run")
    if step_run.status != StepStatus.RUNNING:
        raise StepInventoryError(409, "The step is not running")
    if not syncs_inventory(step_run.handler):
        raise StepInventoryError(
            403, f"Handler {step_run.handler} does not declare that it syncs inventory"
        )
    return run, step_run


async def _provider(db: AsyncSession, run: Run, provider: str) -> InventoryProviderConfig:
    """The run organization's live provider with this id or name."""
    rows = list(
        (
            await db.execute(
                select(InventoryProviderConfig)
                .where(
                    InventoryProviderConfig.org_id == run.org_id,
                    InventoryProviderConfig.deleted_at.is_(None),
                    or_(
                        InventoryProviderConfig.id == provider,
                        InventoryProviderConfig.name == provider,
                    ),
                )
                .order_by(InventoryProviderConfig.id)
            )
        )
        .scalars()
        .all()
    )
    by_id = [row for row in rows if row.id == provider]
    if by_id:
        return by_id[0]
    if not rows:
        raise StepInventoryError(
            404, f"No inventory provider {provider!r} in the run's organization"
        )
    if len(rows) > 1:
        ids = ", ".join(row.id for row in rows)
        raise StepInventoryError(
            422, f"Several providers are named {provider!r} ({ids}); name one by its id"
        )
    return rows[0]


def _is_fresh(row: InventoryProviderConfig, max_age_seconds: int | None, now: datetime) -> bool:
    if max_age_seconds is None or row.last_sync_status != "ok" or row.last_sync_at is None:
        return False
    last = row.last_sync_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    return now - last <= timedelta(seconds=max_age_seconds)


async def sync_provider(
    db: AsyncSession,
    run_id: UUID,
    step_run_id: UUID,
    provider: str,
    *,
    max_age_seconds: int | None = None,
) -> StepSyncOutcome:
    """Sync ``provider`` for a running step, unless it is fresh enough or busy."""
    run, step_run = await _running_step(db, run_id, step_run_id)
    row = await _provider(db, run, provider)
    if not row.enabled:
        raise StepInventoryError(
            409, f"Inventory provider {row.id} is disabled; an admin must enable it first"
        )
    if not row.step_sync_enabled:
        raise StepInventoryError(
            403,
            f"Flows may not sync inventory provider {row.id}: an admin turns this on in the "
            "provider's settings ('Flows may sync this provider')",
        )
    provider_id, provider_name, provider_type = row.id, row.name, row.provider_type
    # Read before the sync: a failed one rolls the session back, which expires
    # these rows, and an expired row cannot load itself again in async code.
    org_id, step_id = run.org_id, step_run.step_id

    def outcome(status: StepSyncStatus, result: SyncResult | None) -> StepSyncOutcome:
        return StepSyncOutcome(
            provider_id=provider_id,
            provider_name=provider_name,
            provider_type=provider_type,
            status=status,
            result=result,
            last_sync_at=row.last_sync_at,
        )

    if _is_fresh(row, max_age_seconds, datetime.now(UTC)):
        return outcome("fresh", None)

    try:
        result = await run_provider_sync(db, provider_id=provider_id, trigger_source="flow")
    except SyncProviderDisabledError as exc:
        raise StepInventoryError(
            409, f"Inventory provider {provider_id} is disabled; an admin must enable it first"
        ) from exc
    except SyncProviderNotFoundError as exc:
        raise StepInventoryError(404, f"Inventory provider {provider_id} no longer exists") from exc
    except SyncConflictError:
        await db.refresh(row)
        return outcome("busy", None)

    actor = run_step_ref(run_id, step_id)
    await emit_audit_log(
        db=db,
        event_type="entity.synced",
        action="sync",
        outcome="success" if result.status == "ok" else "failure",
        resource_type="inventory_provider_config",
        resource_id=provider_id,
        resource_name=provider_name,
        actor_sub=f"run:{run_id}",
        actor_username=actor,
        org_id=org_id,
        after_state={
            "status": result.status,
            "trigger_source": "flow",
            "items_added": result.counts.items_added,
            "items_updated": result.counts.items_updated,
            "items_stale": result.counts.items_stale,
            "items_restored": result.counts.items_restored,
            "sites_added": result.counts.sites_added,
            "sites_updated": result.counts.sites_updated,
            "sites_stale": result.counts.sites_stale,
            "sites_restored": result.counts.sites_restored,
            "devices_maintenance_changed": result.counts.devices_maintenance_changed,
            "devices_maintenance_by_state": result.counts.devices_maintenance_by_state,
            "duration_ms": result.duration_ms,
            "error": result.error_message,
        },
    )
    await db.commit()
    get_preview_cache().invalidate_provider(provider_id)
    await db.refresh(row)
    logger.info(
        "Step %s of run %s synced inventory provider %s: %s",
        step_id,
        run_id,
        provider_id,
        result.status,
    )
    # A sync this call ran has ended, so "running" cannot come back; were it
    # to, the step must not read it as success.
    status: StepSyncStatus = result.status if result.status in ("ok", "partial") else "error"
    return outcome(status, result)
