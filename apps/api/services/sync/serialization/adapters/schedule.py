# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Platform-sync adapter for schedules."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.enums import PlatformSyncResourceFamily, ScheduleStatus, ScheduleType

from .....models import FlowDefinition, Schedule
from ....schedules import compute_next_run_at
from ...platform.errors import PlatformSyncError
from .base import AdapterExportItem, PlatformSyncAdapter
from .common import (
    _coerce_datetime,
    _coerce_int,
    _coerce_optional_str,
    _coerce_string_dict,
    _slug,
)
from .portable_refs import (
    as_uuid,
    device_ids_by_ref,
    device_refs_by_id,
    parse_device_ref,
)


class SchedulePayload(BaseModel):
    """Internal payload shape for a schedule, including its runtime state.

    Wider than the portable contract on purpose: status, last and next run, and the
    resolved flow version are read on import but never exported.
    """

    model_config = ConfigDict(extra="forbid", from_attributes=True)

    name: str
    flow_name: str | None = None
    flow: str | None = None
    flow_definition_version: int | None = None
    schedule_type: ScheduleType | str = ScheduleType.RECURRING
    status: ScheduleStatus | str | None = None
    run_at: datetime | str | None = None
    cron_expression: str | None = None
    interval_seconds: int | None = None
    timezone: str = "UTC"
    related_targets: dict[str, Any] | None = None
    related_targets_json: dict[str, Any] | None = None
    params: dict[str, Any] | None = None
    params_json: dict[str, Any] | None = None
    last_run_at: datetime | str | None = None
    next_run_at: datetime | str | None = None
    enabled: bool | None = None


logger = logging.getLogger(__name__)


def _target_lists(related_targets: object) -> list[list[Any]]:
    """Return the per-role device lists of a ``related_targets`` map, to edit in place."""
    if not isinstance(related_targets, dict):
        return []
    return [devices for devices in related_targets.values() if isinstance(devices, list)]


def _copy_targets(related_targets: dict[str, Any]) -> dict[str, Any]:
    return {
        role: list(devices) if isinstance(devices, list) else devices
        for role, devices in related_targets.items()
    }


async def _related_targets_ids_to_names(
    db: AsyncSession, related_targets: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Export: return ``related_targets`` with device UUIDs rewritten to device references.

    The database holds device ids, which mean nothing on another instance or
    in another organization; on the wire a schedule names each target as
    ``{inventory, name}``, as a flow's preselected targets do (a device name
    is unique only within one inventory). An id with no live device in the
    active org is left as it is: there is no name to write. The stored map is
    not touched.
    """
    if not related_targets:
        return related_targets
    copied = _copy_targets(related_targets)
    ref_by_id = await device_refs_by_id(
        db, (value for devices in _target_lists(copied) for value in devices)
    )
    for devices in _target_lists(copied):
        devices[:] = [
            ref_by_id[str(parsed)].as_payload()
            if (parsed := as_uuid(value)) is not None and str(parsed) in ref_by_id
            else value
            for value in devices
        ]
    return copied


async def _related_targets_names_to_ids(
    db: AsyncSession,
    related_targets: dict[str, Any],
    *,
    planned_local: set[str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Import: return ``related_targets`` with device references rewritten to device UUIDs.

    Each target is a ``{inventory, name}`` reference, or a bare name from a
    bundle written before references carried the inventory; they resolve
    against the active org's devices, which a bundle applies before its
    schedules. A value that is already a UUID is kept, so bundles written
    before names were exported import as they did. A reference that matches no
    device, or more than one, is dropped, because a run only accepts device
    ids, and its label is returned so the caller can say so.
    """
    related_targets = _copy_targets(related_targets)
    refs = {
        ref
        for devices in _target_lists(related_targets)
        for value in devices
        if (ref := None if as_uuid(value) is not None else parse_device_ref(value)) is not None
    }
    if not refs:
        return related_targets, []
    id_by_ref = await device_ids_by_ref(db, refs, planned_local=planned_local)
    for devices in _target_lists(related_targets):
        kept: list[Any] = []
        for value in devices:
            if as_uuid(value) is not None:
                kept.append(value)
            elif (ref := parse_device_ref(value)) is not None and ref in id_by_ref:
                kept.append(id_by_ref[ref])
        devices[:] = kept
    return related_targets, sorted(ref.label for ref in refs - set(id_by_ref))


async def unresolved_schedule_targets(
    db: AsyncSession,
    schedule_name: str,
    related_targets: object,
    *,
    planned_devices: set[str] | None = None,
) -> list[str]:
    """What an import of these ``related_targets`` would warn about, for a preview.

    ``planned_devices`` are local devices the same bundle adds before its
    schedules: they count as present, as they will be when the import gets
    to the schedule, so a bare name they share with a live device is
    ambiguous here as it will be there.
    """
    if not isinstance(related_targets, dict) or not related_targets:
        return []
    targets = cast(dict[str, Any], related_targets)
    _resolved, missing = await _related_targets_names_to_ids(
        db, targets, planned_local=planned_devices
    )
    return [_missing_targets_warning(schedule_name, missing)] if missing else []


def _missing_targets_warning(schedule_name: str, missing: list[str]) -> str:
    return (
        f"Schedule '{schedule_name}': targets name devices that do not exist, or that "
        f"match more than one device: {', '.join(missing)}; the schedule was imported "
        "without them."
    )


class ScheduleAdapter(PlatformSyncAdapter):
    """Exports and applies schedules, narrowing exports to the portable bundle shape."""

    family = PlatformSyncResourceFamily.SCHEDULE

    def payload_model(self) -> type[BaseModel]:
        """Return :class:`SchedulePayload`, the import-side payload contract."""
        return SchedulePayload

    def export_payload_model(self) -> type[BaseModel]:
        """Return the narrower :class:`ScheduleBundle` as the export contract."""
        # SchedulePayload includes runtime fields (status, last_run_at,
        # next_run_at, params_json, flow_definition_version) that aren't
        # part of the portable schedule contract; the bundle is.
        from .....schemas_config_exchange import ScheduleBundle

        return ScheduleBundle

    @staticmethod
    def _coerce_schedule_type(value: object, *, schedule_name: str) -> ScheduleType:
        raw = str(value or ScheduleType.RECURRING.value)
        try:
            return ScheduleType(raw)
        except ValueError as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Schedule '{schedule_name}' has invalid schedule_type '{raw}'",
            ) from exc

    @staticmethod
    def _coerce_status(value: object, *, schedule_name: str) -> ScheduleStatus:
        raw = str(value or ScheduleStatus.ACTIVE.value)
        try:
            return ScheduleStatus(raw)
        except ValueError as exc:
            raise PlatformSyncError(
                "BUNDLE_INVALID",
                detail=f"Schedule '{schedule_name}' has invalid status '{raw}'",
            ) from exc

    @staticmethod
    def _validate_cadence(
        *,
        schedule_name: str,
        schedule_type: ScheduleType,
        run_at: datetime | None,
        cron_expression: str | None,
        interval_seconds: int | None,
    ) -> None:
        if schedule_type == ScheduleType.ONE_TIME:
            if run_at is None:
                raise PlatformSyncError(
                    "BUNDLE_INVALID",
                    detail=f"One-time schedule '{schedule_name}' must include run_at",
                )
            if cron_expression is not None or interval_seconds is not None:
                raise PlatformSyncError(
                    "BUNDLE_INVALID",
                    detail=(
                        f"One-time schedule '{schedule_name}' must not include "
                        "cron_expression or interval_seconds"
                    ),
                )
            return

        if schedule_type == ScheduleType.RECURRING:
            if run_at is not None:
                raise PlatformSyncError(
                    "BUNDLE_INVALID",
                    detail=f"Recurring schedule '{schedule_name}' must not include run_at",
                )
            if cron_expression is None and interval_seconds is None:
                raise PlatformSyncError(
                    "BUNDLE_INVALID",
                    detail=(
                        f"Recurring schedule '{schedule_name}' must include either "
                        "cron_expression or interval_seconds"
                    ),
                )
            if interval_seconds is not None and interval_seconds < 60:
                raise PlatformSyncError(
                    "BUNDLE_INVALID",
                    detail=(
                        f"Recurring schedule '{schedule_name}' interval_seconds must be at least 60"
                    ),
                )
            return

        raise PlatformSyncError(
            "BUNDLE_INVALID",
            detail=f"Schedule '{schedule_name}' has unsupported schedule_type '{schedule_type}'",
        )

    @staticmethod
    def _coalesced_mapping(
        payload: dict[str, object], primary: str, alias: str
    ) -> dict[str, object]:
        value = payload.get(primary) if payload.get(primary) is not None else payload.get(alias)
        return _coerce_string_dict(value)

    async def export_items(self, db: AsyncSession) -> list[AdapterExportItem]:
        """Export every non-deleted schedule, ordered by name.

        ``last_run_at``/``next_run_at`` are deliberately left out of the
        payload: they change on every run and would churn git backups without
        being portable config.
        """
        rows = (
            (
                await db.execute(
                    select(Schedule)
                    .where(Schedule.deleted_at.is_(None))
                    .order_by(Schedule.name.asc())
                )
            )
            .scalars()
            .all()
        )
        related_targets_by_id = {
            row.id: await _related_targets_ids_to_names(db, row.related_targets_json)
            for row in rows
        }
        return [
            AdapterExportItem(
                family=self.family,
                natural_key=row.name,
                relative_path=f"schedules/{_slug(row.name)}.yaml",
                payload={
                    "name": row.name,
                    "flow_name": row.flow_name,
                    "flow_definition_version": row.flow_definition_version,
                    "schedule_type": row.schedule_type.value
                    if isinstance(row.schedule_type, ScheduleType)
                    else str(row.schedule_type),
                    "status": row.status.value
                    if isinstance(row.status, ScheduleStatus)
                    else str(row.status),
                    "run_at": row.run_at.isoformat() if isinstance(row.run_at, datetime) else None,
                    "cron_expression": row.cron_expression,
                    "interval_seconds": row.interval_seconds,
                    "timezone": row.timezone,
                    # Devices by name, not by the id the row holds.
                    "related_targets_json": related_targets_by_id[row.id],
                    "params_json": row.params_json,
                    # Runtime fields (last_run_at/next_run_at) are intentionally
                    # excluded: they change on every run and create version-control
                    # churn in git backups without representing portable config.
                },
            )
            for row in rows
        ]

    async def load_live_payloads(self, db: AsyncSession) -> dict[str, dict[str, object]]:
        """Return the :meth:`export_items` payloads keyed by schedule name, for diffing."""
        items = await self.export_items(db)
        return {item.natural_key: item.payload for item in items}

    async def apply_upsert(
        self,
        db: AsyncSession,
        natural_key: str,
        payload: dict[str, object],
        *,
        reference_warnings: list[str] | None = None,
    ) -> None:
        """Create or update the schedule named by ``payload``/``natural_key``.

        Resolves the referenced flow by name (pinned to
        ``flow_definition_version`` when given, latest otherwise), maps the
        boolean ``enabled`` shorthand onto status when no explicit status is
        present, and validates the cadence for the schedule type. On update,
        ``next_run_at`` is recomputed when the cadence or status changed (or
        it was never set), while an explicit payload value — including null —
        stays authoritative. Target devices that match no device are left
        out, and the warning saying so is appended to ``reference_warnings``
        when given.

        Raises:
            PlatformSyncError: ``OPERATOR_ACTION_REQUIRED`` when the
                referenced flow (or version) does not exist; ``BUNDLE_INVALID``
                for an unknown schedule type or status, or an inconsistent
                cadence.
        """
        name = str(payload.get("name") or natural_key)
        existing = (
            await db.execute(
                select(Schedule).where(Schedule.name == name, Schedule.deleted_at.is_(None))
            )
        ).scalar_one_or_none()

        flow_field_provided = "flow_name" in payload or "flow" in payload
        flow_name = str(payload.get("flow_name") or payload.get("flow") or "").strip()
        requested_flow_definition_version = (
            _coerce_int(payload.get("flow_definition_version"), 0)
            if "flow_definition_version" in payload
            else 0
        ) or None
        lookup_flow_name = flow_name
        if (
            not flow_field_provided
            and requested_flow_definition_version is not None
            and existing is not None
        ):
            lookup_flow_name = existing.flow_name or ""
        flow = None
        if lookup_flow_name:
            query = select(FlowDefinition).where(
                FlowDefinition.name == lookup_flow_name,
                FlowDefinition.deleted_at.is_(None),
            )
            if requested_flow_definition_version is not None:
                query = query.where(FlowDefinition.version == requested_flow_definition_version)
            else:
                query = query.order_by(
                    FlowDefinition.version.desc(), FlowDefinition.created_at.desc()
                ).limit(1)
            flow = (await db.execute(query)).scalar_one_or_none()
            if flow is None:
                version_suffix = (
                    f" version {requested_flow_definition_version}"
                    if requested_flow_definition_version is not None
                    else ""
                )
                raise PlatformSyncError(
                    "OPERATOR_ACTION_REQUIRED",
                    detail=(
                        f"Schedule '{name}' references flow '{lookup_flow_name}'"
                        f"{version_suffix} not found"
                    ),
                )

        schedule_type = self._coerce_schedule_type(payload.get("schedule_type"), schedule_name=name)
        # The payload's boolean `enabled` (bundle authoring shorthand) maps to
        # status when no explicit status is given — it was silently ignored
        # before, importing `enabled: false` schedules as ACTIVE.
        raw_status = payload.get("status")
        if raw_status is None and payload.get("enabled") is not None:
            raw_status = (
                ScheduleStatus.ACTIVE.value
                if payload.get("enabled")
                else ScheduleStatus.DISABLED.value
            )
        status = self._coerce_status(raw_status, schedule_name=name)
        run_at = _coerce_datetime(payload.get("run_at"))
        cron_expression = _coerce_optional_str(payload.get("cron_expression"))
        interval_seconds = _coerce_int(payload.get("interval_seconds"), 0) or None
        self._validate_cadence(
            schedule_name=name,
            schedule_type=schedule_type,
            run_at=run_at,
            cron_expression=cron_expression,
            interval_seconds=interval_seconds,
        )
        related_targets_json = self._coalesced_mapping(
            payload, "related_targets_json", "related_targets"
        )
        related_targets_json, missing_devices = await _related_targets_names_to_ids(
            db, related_targets_json
        )
        if missing_devices:
            warning = _missing_targets_warning(name, missing_devices)
            logger.warning("%s", warning)
            if reference_warnings is not None:
                reference_warnings.append(warning)
        params_json = self._coalesced_mapping(payload, "params_json", "params")

        if existing is None:
            flow_version = (
                requested_flow_definition_version
                or (flow.committed_version if flow and flow.committed_version is not None else None)
                or (flow.version if flow else 1)
            )
            db.add(
                Schedule(
                    id=uuid4(),
                    name=name,
                    flow_id=flow.id if flow else None,
                    flow_name=flow.name if flow else flow_name,
                    flow_definition_version=flow_version,
                    schedule_type=schedule_type,
                    status=status,
                    run_at=run_at,
                    cron_expression=cron_expression,
                    interval_seconds=interval_seconds,
                    timezone=str(payload.get("timezone") or "UTC"),
                    related_targets_json=related_targets_json,
                    params_json=params_json,
                    last_run_at=_coerce_datetime(payload.get("last_run_at")),
                    next_run_at=self._effective_next_run_at(
                        payload,
                        status=status,
                        schedule_type=schedule_type,
                        run_at=run_at,
                        cron_expression=cron_expression,
                        interval_seconds=interval_seconds,
                    ),
                )
            )
            return

        # Snapshot BEFORE the assignments below overwrite them: a cadence
        # change or a status transition invalidates the previously computed
        # next_run_at — disabled->active recomputes for the cadence, and
        # active->disabled clears it (a paused schedule must not advertise a
        # next fire from the old timetable).
        def _norm(value: datetime | None) -> datetime | None:
            # DB reads can be naive (SQLite) while payload datetimes are
            # tz-aware; compare in UTC so an unchanged run_at stays "unchanged".
            if value is None:
                return None
            return (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone(UTC)

        cadence_changed = (
            existing.schedule_type != schedule_type
            or _norm(existing.run_at) != _norm(run_at)
            or existing.cron_expression != cron_expression
            or existing.interval_seconds != interval_seconds
        )
        status_changed = existing.status != status
        if flow is not None:
            existing.flow_id = flow.id
            existing.flow_name = flow.name
            existing.flow_definition_version = (
                requested_flow_definition_version or flow.committed_version or flow.version
            )
        elif flow_field_provided and flow_name:
            existing.flow_id = None
            existing.flow_name = flow_name
            existing.flow_definition_version = requested_flow_definition_version or 1
        existing.schedule_type = schedule_type
        existing.status = status
        existing.run_at = run_at
        existing.cron_expression = cron_expression
        existing.interval_seconds = interval_seconds
        existing.timezone = str(payload.get("timezone") or existing.timezone or "UTC")
        if (
            payload.get("related_targets_json") is not None
            or payload.get("related_targets") is not None
        ):
            existing.related_targets_json = related_targets_json
        if payload.get("params_json") is not None or payload.get("params") is not None:
            existing.params_json = params_json
        if "last_run_at" in payload:
            existing.last_run_at = _coerce_datetime(payload.get("last_run_at"))
        if "next_run_at" in payload:
            # Explicit value — including an explicit null (clear) — is
            # authoritative; only an OMITTED key falls through to recompute.
            existing.next_run_at = _coerce_datetime(payload.get("next_run_at"))
        elif existing.next_run_at is None or cadence_changed or status_changed:
            existing.next_run_at = self._effective_next_run_at(
                payload,
                status=status,
                schedule_type=schedule_type,
                run_at=run_at,
                cron_expression=cron_expression,
                interval_seconds=interval_seconds,
            )
        existing.updated_at = datetime.now(UTC)

    @staticmethod
    def _effective_next_run_at(
        payload: dict[str, Any],
        *,
        status: ScheduleStatus,
        schedule_type: ScheduleType,
        run_at: datetime | None,
        cron_expression: str | None,
        interval_seconds: int | None,
    ) -> datetime | None:
        """next_run_at for an imported schedule.

        Bundles deliberately omit runtime fields, but the due-schedules poller
        skips NULL next_run_at — so an imported ACTIVE schedule would never
        fire (and the UI shows no next run). Compute it from the cadence
        unless the payload carries an explicit value.
        """
        explicit = _coerce_datetime(payload.get("next_run_at"))
        if explicit is not None or status != ScheduleStatus.ACTIVE:
            return explicit
        return compute_next_run_at(
            schedule_type,
            run_at=run_at,
            cron_expression=cron_expression,
            interval_seconds=interval_seconds,
        )
