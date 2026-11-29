# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Retention page: the image cleanup's rules, what they would remove, and Run now.

Everyone who may browse images reads the rules from their organization
(``GET /images/retention``): they apply to every namespace, theirs
included. Platform admins change them, preview what the cleanup would delete
across every namespace, and ask for a run now, through the routes under
``/platform/images``. The cleanup itself is the extension's maintenance job
(:mod:`hegemony_registry.jobs`); Run now has the next maintenance tick run
it, within ``HEGEMONY_MAINTENANCE_TICK_INTERVAL_SECONDS``.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.audit import emit_audit_log, get_actor_info
from apps.api.auth import CurrentOrg, CurrentPrincipal
from apps.api.db import get_db
from apps.api.schemas import AUTH_ERROR_RESPONSES, ErrorDetail
from apps.api.services.maintenance import (
    JobState,
    extension_job_specs,
    list_job_states,
    request_job_run,
)
from packages.core.enums import AuditAction, AuditOutcome, MaintenanceJobStatus
from packages.core.settings import get_settings

from ..jobs import IMAGE_RETENTION_JOB_NAME
from ..permissions import CONTAINER_IMAGE_RETENTION
from ..services.container_images import RegistryBackendError, RegistryBackendUnavailable
from ..services.retention import (
    MAX_DAYS,
    MAX_KEEP,
    RULE_CACHE,
    RetentionError,
    RetentionRules,
    current_rules,
    default_rules,
    digests_runs_still_need,
    plan_cleanup,
    save_rules,
    saved_policy,
    zot_client,
)
from ..settings import registry_settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/images", tags=["images"])
platform_router = APIRouter(prefix="/platform/images", tags=["images"])

#: Rows the preview lists at most; its totals count every one.
PREVIEW_LIMIT = 1000

_ERRORS = {
    502: {"description": "The registry answered with an error", "model": ErrorDetail},
    503: {"description": "The registry is not reachable", "model": ErrorDetail},
    **AUTH_ERROR_RESPONSES,
}


# ---------------------------------------------------------------------------
# Shapes
# ---------------------------------------------------------------------------


class RetentionRulesBody(BaseModel):
    """The four numbers of the Retention page."""

    model_config = ConfigDict(extra="forbid")

    cache_unused_days: int = Field(
        ge=0,
        le=MAX_DAYS,
        description="Delete a cached copy nobody pulled or pushed for this many days; 0: never.",
    )
    cache_keep_newest: int = Field(
        ge=0,
        le=MAX_KEEP,
        description="The most recently used copies of each image that are always kept.",
    )
    run_tags_max_age_days: int = Field(
        ge=0,
        le=MAX_DAYS,
        description="Delete a build's run tag (run-…) pushed this many days ago; 0: never.",
    )
    run_tags_keep_newest: int = Field(
        ge=0,
        le=MAX_KEEP,
        description="The most recently pushed run tags of each image that are always kept.",
    )


class RetentionRead(RetentionRulesBody):
    """The rules, in numbers and in words, and the cleanup's last and next run."""

    model_config = ConfigDict(extra="ignore")

    scope: str = Field(description="`platform`: the rules apply to every namespace.")
    saved: bool = Field(description="Whether a platform admin saved them; else the defaults.")
    cached_copies: str = Field(description="The cached-copy rule, in words.")
    build_tags: str = Field(description="The run-tag rule, in words.")
    other_images: str = Field(description="What happens to every other image, in words.")
    rules_source: str = Field(
        description="Who set the rules: the defaults, or the platform admin who saved them."
    )
    updated_at: datetime | None = None
    updated_by: str | None = None
    last_cleanup: str = Field(
        description="The last cleanup in words: not run yet, running, succeeded or failed."
    )
    last_cleanup_started_at: datetime | None = None
    last_cleanup_finished_at: datetime | None = None
    last_removed_images: int | None = Field(
        default=None, description="Images the last cleanup deleted."
    )
    last_removed_tags: int | None = Field(
        default=None, description="Tags the last cleanup deleted, those of deleted images included."
    )
    last_freed_bytes: int | None = Field(
        default=None,
        description="At most this much was freed: layers other images share stay.",
    )
    last_failed_deletes: int | None = Field(
        default=None, description="Deletes the registry refused in the last cleanup."
    )
    last_kept_for_runs: int | None = Field(
        default=None,
        description="Images the last cleanup kept because a run that has not finished names them.",
    )
    last_kept_recently_pulled: int | None = Field(
        default=None,
        description="Images the last cleanup kept because something pulled them within a day.",
    )
    schedule: str = Field(
        description="When the cleanup runs, in words: daily, or never while maintenance is off."
    )
    next_cleanup_at: datetime | None = Field(
        default=None,
        description="When the next cleanup is due; none while maintenance is off.",
    )
    run_requested_at: datetime | None = Field(
        default=None, description="When Run now was pressed, until the cleanup starts."
    )
    can_manage: bool = Field(
        description="Whether the caller may change the rules (platform admin)."
    )


class RetentionPreviewItem(BaseModel):
    """One image or tag the cleanup would delete."""

    repository: str
    reference: str = Field(description="The digest (the whole image) or the tag that goes.")
    digest: str
    tags: str = Field(description="The tags that go, comma-separated.")
    rule: str = Field(description="`cached copy` or `run tag`.")
    deletes: str = Field(
        description="`image` (its every tag goes, so it goes) or `tag` (it stays under another)."
    )
    last_used_at: datetime | None
    frees_bytes: int = Field(description="The image's size when it goes; 0 for a tag alone.")


class RetentionPreview(BaseModel):
    """What the cleanup would delete now under the saved rules."""

    images: int = Field(description="Images it would delete.")
    tags: int = Field(description="Tags it would delete, those of deleted images included.")
    frees_bytes: int = Field(description="At most this much: layers other images share stay.")
    repositories_scanned: int
    kept_for_runs: int
    kept_recently_pulled: int
    kept_without_times: int
    truncated: bool = Field(description=f"Whether more than {PREVIEW_LIMIT} rows were left out.")
    items: list[RetentionPreviewItem]


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def describe_cached_copies(rules: RetentionRules) -> str:
    """The cached-copy rule in words."""
    if rules.cache_unused_days == 0:
        return "Never deleted automatically."
    kept = (
        "Each image's newest copy always stays."
        if rules.cache_keep_newest == 1
        else f"Each image's newest {rules.cache_keep_newest} copies always stay."
        if rules.cache_keep_newest
        else "No copy is kept regardless."
    )
    return (
        "A copy nobody pulled or pushed for "
        f"{_count(rules.cache_unused_days, 'day', 'days')} is deleted. {kept}"
    )


def describe_build_tags(rules: RetentionRules) -> str:
    """The run-tag rule in words."""
    if rules.run_tags_max_age_days == 0:
        return "Never deleted automatically."
    kept = (
        "Each image's newest run tag always stays."
        if rules.run_tags_keep_newest == 1
        else f"Each image's newest {rules.run_tags_keep_newest} run tags always stay."
        if rules.run_tags_keep_newest
        else "No run tag is kept regardless."
    )
    return (
        "Run tags (run-…) pushed more than "
        f"{_count(rules.run_tags_max_age_days, 'day', 'days')} ago are deleted, and an image "
        f"with them once it has no other tag. {kept} Tags people set are never deleted."
    )


OTHER_IMAGES = (
    "Organization and global images are never deleted automatically; delete them on "
    "their repository pages."
)


def _last_cleanup(state: JobState | None, now: datetime) -> str:
    if state is None or state.last_status is None:
        return "Not run yet"
    if state.last_status == MaintenanceJobStatus.RUNNING:
        return "Stopped without finishing" if state.is_running_stale else "Running"
    if state.last_status == MaintenanceJobStatus.FAILED:
        return f"Failed: {state.last_error or 'no reason recorded'}"
    return "Succeeded"


def _note(state: JobState | None, key: str) -> int | None:
    if state is None or state.last_status != MaintenanceJobStatus.SUCCESS:
        return None
    value = state.notes.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def _job_state(db: AsyncSession, now: datetime) -> JobState | None:
    spec = (await extension_job_specs(db)).get(IMAGE_RETENTION_JOB_NAME)
    if spec is None:
        return None
    states = await list_job_states(db, now=now, registry={spec.name: spec})
    return states[0] if states else None


async def _read(db: AsyncSession, can_manage: bool) -> RetentionRead:
    now = datetime.now(UTC)
    settings = registry_settings()
    row = await saved_policy(db)
    rules = await current_rules(db, settings)
    state = await _job_state(db, now)
    next_at = state.next_run_at if state is not None else None
    if state is not None and state.enabled and state.last_finished_at is None:
        # Never run: due at the next tick.
        next_at = now
    if state is not None and state.run_requested_at is not None and state.enabled:
        next_at = now
    return RetentionRead(
        **asdict(rules),
        scope="platform",
        saved=row is not None,
        cached_copies=describe_cached_copies(rules),
        build_tags=describe_build_tags(rules),
        other_images=OTHER_IMAGES,
        rules_source=(
            f"Saved by {row.updated_by or 'a platform admin'}"
            if row is not None
            else "Defaults (no platform admin saved rules yet)"
        ),
        updated_at=row.updated_at if row is not None else None,
        updated_by=row.updated_by if row is not None else None,
        last_cleanup=_last_cleanup(state, now),
        last_cleanup_started_at=state.last_started_at if state else None,
        last_cleanup_finished_at=state.last_finished_at if state else None,
        last_removed_images=_note(state, "removed_images"),
        last_removed_tags=_note(state, "removed_tags"),
        last_freed_bytes=_note(state, "freed_bytes_at_most"),
        last_failed_deletes=_note(state, "failed"),
        last_kept_for_runs=_note(state, "kept_for_runs"),
        last_kept_recently_pulled=_note(state, "kept_recently_pulled"),
        schedule=(
            "Daily, at the first maintenance tick a day after the last cleanup finished"
            if state is not None and state.enabled
            else "Never: maintenance is turned off (HEGEMONY_MAINTENANCE_ENABLED)"
        ),
        next_cleanup_at=next_at,
        run_requested_at=state.run_requested_at if state else None,
        can_manage=can_manage,
    )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/retention", response_model=RetentionRead, responses=AUTH_ERROR_RESPONSES)
async def get_image_retention(org: CurrentOrg, db: AsyncSession = Depends(get_db)) -> RetentionRead:
    """The image cleanup's rules, which apply to every namespace, and its last and next run."""
    return await _read(db, can_manage=org.is_platform_admin)


@platform_router.put("/retention", response_model=RetentionRead, responses=AUTH_ERROR_RESPONSES)
async def update_image_retention(
    body: RetentionRulesBody,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> RetentionRead:
    """Save the image cleanup's rules for every namespace; the next cleanup applies them."""
    rules = RetentionRules(**body.model_dump())
    actor_sub, actor_username = get_actor_info(principal)
    _row, before = await save_rules(db, rules, actor_sub=actor_sub, actor_username=actor_username)
    await emit_audit_log(
        db=db,
        event_type="entity.updated",
        action=AuditAction.UPDATE,
        outcome=AuditOutcome.SUCCESS,
        resource_type=CONTAINER_IMAGE_RETENTION,
        resource_id="platform",
        resource_name="Container image retention",
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state=(
            {**asdict(before), "saved": True}
            if before is not None
            else {**asdict(default_rules(registry_settings())), "saved": False}
        ),
        after_state={**asdict(rules), "saved": True},
        org_id=None,
    )
    await db.commit()
    return await _read(db, can_manage=True)


@platform_router.get("/retention/preview", response_model=RetentionPreview, responses=_ERRORS)
async def preview_image_retention(db: AsyncSession = Depends(get_db)) -> RetentionPreview:
    """What the cleanup would delete now under the saved rules, across every namespace.

    Nothing is deleted. An image a run that has not finished names, or that
    was pulled within a day, is left out, as the cleanup leaves it.
    """
    settings = registry_settings()
    try:
        client = zot_client(settings)
    except RetentionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    rules = await current_rules(db, settings)
    protected = await digests_runs_still_need(db)
    try:
        plan = await plan_cleanup(client, rules, datetime.now(UTC), protected)
    except RegistryBackendUnavailable as exc:
        logger.warning("Platform registry not reachable: %s", exc)
        raise HTTPException(
            status_code=503, detail="The platform registry is not reachable"
        ) from exc
    except RegistryBackendError as exc:
        logger.warning("Platform registry answered with an error: %s", exc)
        raise HTTPException(
            status_code=502, detail=f"The platform registry answered with an error: {exc}"
        ) from exc
    return RetentionPreview(
        images=plan.images,
        tags=plan.tags,
        frees_bytes=plan.frees_bytes,
        repositories_scanned=plan.repositories_scanned,
        kept_for_runs=plan.kept_for_runs,
        kept_recently_pulled=plan.kept_recently_pulled,
        kept_without_times=plan.kept_without_times,
        truncated=len(plan.removals) > PREVIEW_LIMIT,
        items=[
            RetentionPreviewItem(
                repository=removal.repository,
                reference=removal.reference,
                digest=removal.digest,
                tags=", ".join(removal.tags),
                rule="cached copy" if removal.rule == RULE_CACHE else "run tag",
                deletes="image" if removal.deletes_image else "tag",
                last_used_at=removal.last_used_at,
                frees_bytes=removal.frees_bytes,
            )
            for removal in plan.removals[:PREVIEW_LIMIT]
        ],
    )


@platform_router.post(
    "/retention/run", response_model=RetentionRead, responses=AUTH_ERROR_RESPONSES
)
async def run_image_retention(
    principal: CurrentPrincipal, db: AsyncSession = Depends(get_db)
) -> RetentionRead:
    """Have the next maintenance tick run the cleanup, whatever its schedule.

    The cleanup runs in the background, within
    ``HEGEMONY_MAINTENANCE_TICK_INTERVAL_SECONDS``; the answer shows the
    request until it starts. With maintenance turned off nothing runs it.
    """
    if not get_settings().maintenance_enabled:
        raise HTTPException(
            status_code=409,
            detail="Maintenance is turned off (HEGEMONY_MAINTENANCE_ENABLED), so nothing runs "
            "the cleanup",
        )
    now = datetime.now(UTC)
    await request_job_run(db, IMAGE_RETENTION_JOB_NAME, now=now)
    actor_sub, actor_username = get_actor_info(principal)
    await emit_audit_log(
        db=db,
        event_type="registry.cleanup_requested",
        action=AuditAction.TRIGGER,
        outcome=AuditOutcome.SUCCESS,
        resource_type=CONTAINER_IMAGE_RETENTION,
        resource_id="platform",
        resource_name="Container image retention",
        actor_sub=actor_sub,
        actor_username=actor_username,
        after_state={"job": IMAGE_RETENTION_JOB_NAME, "requested_at": now.isoformat()},
        org_id=None,
    )
    await db.commit()
    return await _read(db, can_manage=True)
