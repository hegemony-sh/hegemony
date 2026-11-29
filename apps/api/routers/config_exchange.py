# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Configuration Exchange façade router (techspec §0, §9).

Single entry point for all CX dispatches. RBAC is enforced by the central
``RBACMiddleware`` (see ``apps/api/auth/actions.yaml`` and ``routes.yaml``).
What a bundle changes is checked here: a plan, import or apply that would
change the organization directory, the permission overrides or the platform
settings needs the rights of the direct routes that make those changes, or
the platform admin role (see :func:`_ensure_access_changes_permitted`), and
the import holds each such write to the same rights as it makes it. An
import or apply also needs the fresh sign-in those routes need.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from packages.core.enums import (
    AuditOutcome,
    ConfigExchangeActorKind,
    ConfigExchangeLayout,
    ConfigExchangeOperation,
    ConfigExchangePlanStatus,
)
from packages.core.settings import get_settings

from ..audit import emit_audit_log
from ..audit_context import current_audit_context
from ..auth import Principal, invalidate_org_caches, is_platform_admin
from ..auth.access_audit import record_access_denied
from ..auth.permissions import (
    extract_path_param,
    lookup_permission,
    refresh_permission_overrides_cache,
)
from ..auth.step_up import step_up_challenge, step_up_refusal
from ..db import async_session_factory, get_db
from ..models import ConfigExchangeRun, Organization, OrgMembership, User
from ..schemas import AUTH_ERROR_RESPONSES
from ..schemas_config_exchange import (
    ConfigExchangeApplyResponse,
    ConfigExchangeOperationListResponse,
    ConfigExchangeOperationRecord,
    ConfigExchangeOperationRequest,
    ConfigExchangePlanCounts,
    ConfigExchangePlanResponse,
    ConfigExchangeSchemaResponse,
    ConfigExchangeTransferFlow,
    ConfigExchangeTransferFlowsResponse,
    ConfigExchangeTransferItem,
    ConfigExchangeTransferRequest,
    ConfigExchangeTransferResponse,
    EntityDiff,
    ImportRequest,
    ImportResult,
    ImportSummary,
    ResourceFamiliesResponse,
    ResourceFamilyInfo,
)
from ..services.config_exchange_template import build_yaml_schema_template
from ..services.config_exchange_transfer import build_transfer_bundle, list_transfer_flows
from ..services.sync.operations import plans as plan_store, projection
from ..services.sync.operations.capabilities import is_supported
from ..services.sync.operations.errors import (
    AccessChangeNotPermittedError,
    ConfigExchangeError,
    DestructiveConfirmationRequiredError,
    InvalidPayloadError,
    PayloadTooLargeError,
    PlanHasConflictsError,
    StepUpRequiredError,
    UnsupportedLayoutTransportError,
)
from ..services.sync.platform.errors import PlatformSyncError
from ..services.sync.serialization.adapters import get_supported_families
from ..services.sync.serialization.adapters.secret import (
    SecretBackendSyncAction,
    run_secret_backend_syncs,
)
from ..services.sync.serialization.layouts.single_yaml import (
    MayChangeAccess,
    access_change_routes,
    export_single_yaml,
    import_single_yaml,
    secret_backend_change_routes,
)
from ..tenancy import Unscoped, current_org_id

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/config-exchange", tags=["config-exchange"])

# Human-readable labels for configurable resource families. Sourced here (not in
# the enum) so the enum stays framework/UI agnostic.
_RESOURCE_FAMILY_LABELS: dict[str, str] = {
    "flow": "Flows",
    "site": "Sites",
    "device": "Devices",
    "secret": "Secrets",
    "secret_backend": "Secret Backends",
    "variable": "Variables",
    "schedule": "Schedules",
    "notification_destination": "Notification Destinations",
    "flow_notification_subscription": "Flow Notification Subscriptions",
    "webhook_endpoint": "Webhook Endpoints",
    "file_repository": "File Repositories",
    "git_repository": "Git Repositories",
    "permission_override": "Permission Overrides",
    "permission_action_override": "Permission Action Overrides",
    "permission_step_up_override": "Permission Step-up Overrides",
    "platform_setting": "Platform Settings",
    "inventory_provider_config": "Inventory Providers",
}


def _resource_family_label(value: str) -> str:
    return _RESOURCE_FAMILY_LABELS.get(value, value.replace("_", " ").title())


# ============================================================
# Schema template for UI instructions
# ============================================================

# Generated from the envelope contract and the authored section specs; see
# apps/api/services/config_exchange_template.py.
YAML_SCHEMA_TEMPLATE = build_yaml_schema_template()


@dataclass
class DispatchContext:
    """Per-request context passed to local dispatch helpers."""

    correlation_id: str
    actor: str | None
    actor_kind: ConfigExchangeActorKind
    actor_sub: str | None = None
    actor_username: str | None = None
    client_ip: str | None = None
    user_agent: str | None = None
    # Saving container host-access options is admin-only; so is importing
    # them. Mirrors _ensure_run_container_host_access_authorized.
    actor_is_admin: bool = False
    # The authenticated caller; access changes in a bundle are checked against it.
    principal: Principal | None = None
    # How the caller authenticated (``request.state.auth_method``); decides
    # whether it can give the fresh sign-in some changes need.
    auth_method: str | None = None


_AUDIT_RESOURCE_TYPES_BY_SUMMARY: dict[str, str] = {
    "secrets": "secret",
    "sites": "site",
    "devices": "device",
    "flows": "flow",
    "notification_destinations": "notification_destination",
    "flow_subscriptions": "flow_notification_subscription",
    "variables": "variable",
    "schedules": "schedule",
    "webhooks": "webhook_endpoint",
    "flow_attachments": "flow_attachment",
    "git_repositories": "git_repository",
    "inventory_providers": "inventory_provider_config",
    "permission_overrides": "permission_override",
    "permission_action_overrides": "permission_action_override",
    "permission_step_up_overrides": "permission_step_up_override",
    "platform_settings": "platform_setting",
}

_PERMISSION_SECTIONS = (
    "permission_overrides",
    "permission_action_overrides",
    "permission_step_up_overrides",
)

# Platform-wide sections: their audit entries belong to no organization.
_PLATFORM_SECTIONS = (*_PERMISSION_SECTIONS, "platform_settings")

_AUDIT_EVENT_SUFFIX_BY_CHANGE_ACTION = {
    "create": "created",
    "update": "updated",
    "delete": "deleted",
}


def _ambient_org_id() -> UUID | None:
    """The request's resolved org, or None outside an org-bound context."""
    active = current_org_id.get()
    return None if isinstance(active, Unscoped) else active


async def _actor_user_id(db: AsyncSession, sub: str | None) -> UUID | None:
    """Local ``users.id`` for a principal's Keycloak ``sub``, if one exists.

    ``users.id`` is its own key, not the ``sub``. Service accounts and users
    who never signed in have no row, so the plan keeps no actor link.
    """
    if not sub:
        return None
    return await db.scalar(select(User.id).where(User.sub == sub))


async def _effective_org_id(db: AsyncSession, result: Any) -> UUID | None:
    """Org an import/plan/apply actually targeted: bundle org, else ambient."""
    slug = getattr(result, "organization", None)
    if slug:
        resolved = await db.scalar(select(Organization.id).where(Organization.slug == slug))
        if resolved is not None:
            return resolved
    return _ambient_org_id()


def _invalidate_org_caches_if_changed(result: Any) -> None:
    """Drop org/membership TTL caches after an import touched the directory.

    Skipped counts still mean the section was processed — memberships and IdP
    mappings can change without the org row itself changing, so any processed
    directory invalidates (the caches are cheap to refill).
    """
    orgs = getattr(result, "organizations", None)
    if orgs is not None and (orgs.created or orgs.updated or orgs.skipped):
        invalidate_org_caches()


async def _refresh_permission_cache_if_changed(result: Any) -> None:
    """Swap in a fresh override snapshot when an import touched either override family.

    The middleware otherwise keeps enforcing the previous snapshot until the
    periodic refresh; an import that reallocates an action or pins a route must
    take effect at once, exactly like a change made on the Permissions page.
    Best-effort: the import has already been committed, so a failed refresh
    leaves the previous snapshot in force (every committed restriction stays
    enforced) until the periodic refresh picks the change up.
    """
    touched = False
    for section in _PERMISSION_SECTIONS:
        summary = getattr(result, section, None)
        if summary is not None and (summary.created or summary.updated or summary.diffs):
            touched = True
    if not touched:
        return
    try:
        refreshed = await refresh_permission_overrides_cache(async_session_factory)
    except Exception:  # noqa: BLE001 - never fail a committed import on a cache refresh
        refreshed = False
    if not refreshed:
        logger.warning(
            "Permission cache refresh failed after a configuration import; "
            "the previous snapshot stays in force until the periodic refresh"
        )


async def _apply_platform_settings_if_changed(db: AsyncSession, result: Any) -> None:
    """Commit the import, then apply imported platform settings to this process.

    Called after the import's audit entries are written, so the commit stores
    them together with the changes.

    Committing first means the values applied here are the ones stored: a
    rolled-back import never reaches the running settings, and the periodic
    refresh, which takes the same lock, cannot put older values back after
    this one. Other replicas, the workers and the scheduler pick them up on
    their next refresh. Best-effort: a failed apply leaves the periodic
    refresh to apply them.
    """
    summary = getattr(result, "platform_settings", None)
    if summary is None or not (summary.created or summary.updated):
        return
    from ..services.platform_configuration import refresh_overrides

    await db.commit()
    try:
        await refresh_overrides(async_session_factory)
    except Exception:  # noqa: BLE001 - never fail a committed import on a refresh
        logger.warning(
            "Applying imported platform settings failed; the periodic refresh applies them"
        )


async def _record_config_exchange_run(
    db: AsyncSession,
    *,
    operation: str,
    transport: str,
    actor: str | None,
    correlation_id: str | None,
    started_at: datetime,
    status: str,
    counts: dict[str, Any] | None = None,
    layout: str = "single_yaml",
    org_id: UUID | None = None,
) -> None:
    """Persist one Configuration Exchange audit row; swallow persistence failures."""
    finished = datetime.now(UTC)
    duration_ms = max(0, int((finished - started_at).total_seconds() * 1000))
    try:
        bind = db.bind
        if isinstance(bind, AsyncConnection):
            bind = bind.engine
        session_factory = (
            async_sessionmaker(bind, expire_on_commit=False)
            if bind is not None
            else async_session_factory
        )
        async with session_factory() as audit_db, audit_db.begin():
            row = ConfigExchangeRun(
                org_id=org_id,
                correlation_id=correlation_id,
                operation=operation,
                layout=layout,
                transport=transport,
                actor=actor,
                status=status,
                started_at=started_at,
                finished_at=finished,
                duration_ms=duration_ms,
                counts_json=counts or {},
            )
            audit_db.add(row)
    except Exception:  # noqa: BLE001 — audit insert must not break responses
        logger.exception(
            "config_exchange_run_record_failed",
            extra={
                "operation": operation,
                "transport": transport,
                "correlation_id": correlation_id,
            },
        )


def _state_from_diff(diff: EntityDiff, *, before: bool) -> dict[str, Any] | None:
    """Build a compact before/after snapshot from a CX entity diff."""
    if diff.action == "create" and not before:
        return {"name": diff.name}
    if diff.action == "delete" and before:
        return {"name": diff.name}
    if diff.action != "update" or not diff.field_changes:
        return None

    state = {change.field: change.old if before else change.new for change in diff.field_changes}
    state["name"] = diff.name
    return state


async def _emit_config_exchange_audit_logs(
    db: AsyncSession,
    *,
    operation: str,
    transport: str,
    layout: str,
    ctx: DispatchContext,
    status: str,
    counts: ConfigExchangePlanCounts,
    summary: dict[str, Any],
    diffs: dict[str, list[EntityDiff | dict[str, Any]]],
    warnings: list[str] | None = None,
    org_id: UUID | None = None,
) -> None:
    """Emit visible audit-log entries for a synchronous CX import/apply operation.

    ``config_exchange_runs`` is the operations projection, but the user-facing
    audit log should still show that an import/apply happened and which resource
    natural keys were created, updated, or deleted by it.

    ``org_id`` is the organization the import bound its resource sections to;
    each change to one of its resources records it. The operation entry, which
    also reports the platform sections (organization directory, permission
    overrides), and the permission override changes carry no organization.
    """
    operation_outcome = (
        AuditOutcome.SUCCESS if status in {"success", "noop"} else AuditOutcome.FAILURE
    )
    actor_sub = ctx.actor_sub
    actor_username = ctx.actor_username or ctx.actor

    await emit_audit_log(
        db,
        event_type=f"config_exchange.{operation}",
        action=operation,
        outcome=operation_outcome,
        resource_type="config_exchange",
        resource_id=ctx.correlation_id,
        actor_sub=actor_sub,
        actor_username=actor_username,
        client_ip=ctx.client_ip,
        user_agent=ctx.user_agent,
        extra_details={
            "correlation_id": ctx.correlation_id,
            "layout": layout,
            "transport": transport,
            "status": status,
            "counts": counts.model_dump(mode="json"),
            "summary": summary,
            "warnings": warnings or [],
        },
    )

    for section_name, section_diffs in diffs.items():
        resource_type = _AUDIT_RESOURCE_TYPES_BY_SUMMARY.get(section_name)
        if resource_type is None:
            continue
        for raw_diff in section_diffs:
            diff = (
                raw_diff
                if isinstance(raw_diff, EntityDiff)
                else EntityDiff.model_validate(raw_diff)
            )
            event_suffix = _AUDIT_EVENT_SUFFIX_BY_CHANGE_ACTION.get(diff.action)
            if event_suffix is None:
                continue
            await emit_audit_log(
                db,
                event_type=f"entity.{event_suffix}",
                action=diff.action,
                outcome="success",
                resource_type=resource_type,
                resource_id=diff.name,
                actor_sub=actor_sub,
                actor_username=actor_username,
                before_state=_state_from_diff(diff, before=True),
                after_state=_state_from_diff(diff, before=False),
                client_ip=ctx.client_ip,
                user_agent=ctx.user_agent,
                extra_details={
                    "source": "config_exchange",
                    "operation": operation,
                    "correlation_id": ctx.correlation_id,
                    "layout": layout,
                    "transport": transport,
                    "diff": diff.model_dump(mode="json"),
                },
                org_id=None if section_name in _PLATFORM_SECTIONS else org_id,
            )


# Every per-section summary field of ``ImportResult``, in field order, so a new
# section is counted (and its errors shown) without being listed here.
_IMPORT_RESULT_SECTIONS: tuple[str, ...] = tuple(
    name for name, value in ImportResult(success=True) if isinstance(value, ImportSummary)
)


def _import_result_sections(result: Any) -> list[str]:
    """The section names of ``result`` that hold a per-section summary."""
    return [name for name in _IMPORT_RESULT_SECTIONS if getattr(result, name, None) is not None]


def _import_errors(result: Any) -> list[str]:
    """Every item error of an ``ImportResult``, so the caller can say what failed."""
    return [
        str(error)
        for name in _import_result_sections(result)
        for error in (getattr(getattr(result, name), "errors", None) or [])
    ]


def _import_warnings(result: Any) -> list[str]:
    """The import's own warnings, then each section's (an unknown member, say)."""
    return [
        *(str(warning) for warning in (getattr(result, "warnings", None) or [])),
        *(
            str(warning)
            for name in _import_result_sections(result)
            for warning in (getattr(getattr(result, name), "warnings", None) or [])
        ),
    ]


def _summarize_import_result(
    result: Any,
) -> tuple[ConfigExchangePlanCounts, dict[str, Any], dict[str, Any]]:
    """Aggregate per-section counts + diffs from an ``ImportResult``."""
    counts = ConfigExchangePlanCounts()
    summary: dict[str, Any] = {}
    diffs: dict[str, Any] = {}
    for name in _import_result_sections(result):
        section = getattr(result, name, None)
        if section is None:
            continue
        c = getattr(section, "created", 0)
        u = getattr(section, "updated", 0)
        s = getattr(section, "skipped", 0)
        e = len(getattr(section, "errors", []) or [])
        counts.created += c
        counts.updated += u
        counts.skipped += s
        counts.errors += e
        summary[name] = {"created": c, "updated": u, "skipped": s, "errors": e}
        section_diffs = getattr(section, "diffs", None)
        if section_diffs:
            diffs[name] = [
                d.model_dump(mode="json") if hasattr(d, "model_dump") else dict(d)
                for d in section_diffs
            ]
    return counts, summary, diffs


async def _run_secret_backend_post_commit_actions(
    db: AsyncSession,
    result: Any,
    actions: list[SecretBackendSyncAction],
) -> None:
    """Commit metadata first, then sync imported secret values to external backends."""
    if not actions:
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


def _ensure_supported(req: ConfigExchangeOperationRequest) -> None:
    if not is_supported(req.layout, req.transport, req.operation):
        raise UnsupportedLayoutTransportError(
            f"Combination not supported: operation={req.operation.value} "
            f"layout={req.layout.value} transport={req.transport.value}",
            detail={
                "operation": req.operation.value,
                "layout": req.layout.value,
                "transport": req.transport.value,
            },
        )


async def _caller_passes_route(
    db: AsyncSession, principal: Principal, method: str, path: str
) -> bool:
    """Whether a caller who is not a platform admin may call ``method path`` directly.

    Applies the route's effective policy, overrides included, the way
    ``RBACMiddleware`` does for a platform-scoped route (every route
    :func:`access_change_routes` names is one): the ``admin`` role counts only
    for a platform admin, and a target-org policy reads the caller's
    membership in the organization the path names.
    """
    rule = lookup_permission(method, path)
    if rule is None:
        return False
    if rule.policy == "authenticated":
        return True
    if rule.policy == "roles":
        return bool((set(principal.all_roles) - {"admin"}) & rule.required_roles)
    if rule.policy == "target_org_roles":
        org_ref = extract_path_param(rule.path_pattern, path, "org_ref")
        role = await db.scalar(
            select(OrgMembership.role)
            .join(User, User.id == OrgMembership.user_id)
            .join(Organization, Organization.id == OrgMembership.org_id)
            .where(User.sub == principal.sub, Organization.slug == org_ref)
        )
        return role is not None and (not rule.required_roles or role in rule.required_roles)
    return False


def _caller_is_platform_admin(ctx: DispatchContext) -> bool:
    """Whether the caller is a platform admin (not an org-bound ``admin`` token).

    Decides whether a bundle's file catalog may name objects outside the
    organization's part of the platform bucket. ``actor_is_admin`` (the
    ``admin`` role) is not enough: an organization-bound token with the
    ``admin`` scope carries that role without being a platform admin.
    """
    return ctx.principal is not None and is_platform_admin(ctx.principal)


def _access_change_check(db: AsyncSession, ctx: DispatchContext) -> MayChangeAccess | None:
    """Whether the caller may call a direct access route; None for a platform admin.

    Passed to the import as ``may_change_access``, so each access write it
    makes is held to the caller's rights at the moment it is made.
    """
    principal = ctx.principal
    if principal is not None and is_platform_admin(principal):
        return None

    async def may_change_access(method: str, path: str) -> bool:
        return principal is not None and await _caller_passes_route(db, principal, method, path)

    return may_change_access


async def _ensure_access_changes_permitted(
    db: AsyncSession, ctx: DispatchContext, yaml_content: str, *, writes: bool = True
) -> None:
    """Refuse a bundle whose access changes the caller could not make directly.

    Organizations, memberships, IdP mappings, permission overrides and
    platform settings are changed through their own routes (``org:manage``,
    ``org_member:manage``, ``org_idp_mapping:manage``, ``permission:manage``,
    ``platform_configuration:manage``). A bundle that changes any of them
    needs the rights of each of those routes, or the platform admin role,
    before anything is planned or applied. The import then asks again before
    each write (see :func:`_access_change_check`).

    When ``writes`` (an import or an apply, not a preview), the caller also
    needs the fresh sign-in any of those routes needs, and the one the
    secret-backend routes need for the backends the bundle adds or changes,
    the platform admin included: :class:`StepUpRequiredError` (401 with the RFC 9470 challenge)
    when signing in again would do, :class:`AccessChangeNotPermittedError`
    when the caller is a token or service account that cannot.
    """
    routes = await access_change_routes(db, yaml_content)
    may_change_access = _access_change_check(db, ctx)
    if routes and may_change_access is not None:
        refused = [
            f"{method} {path}"
            for method, path in routes
            if not await may_change_access(method, path)
        ]
        if refused:
            raise AccessChangeNotPermittedError(
                "The bundle changes organizations, memberships, IdP mappings, permission "
                "overrides or platform settings that require rights you do not hold: "
                + ", ".join(refused),
                detail={"routes": refused},
            )
    if not writes:
        return
    # The secret-backend routes ask for a fresh sign-in, so an import that
    # adds or changes a backend asks for one too.
    routes = [*routes, *await secret_backend_change_routes(db, yaml_content)]
    fresh = [
        f"{method} {path}"
        for method, path in routes
        if (rule := lookup_permission(method, path)) is not None and rule.step_up
    ]
    if not fresh:
        return
    refusal = step_up_refusal(ctx.principal, ctx.auth_method)
    if refusal is None:
        return
    if refusal in ("no_principal", "token"):
        raise AccessChangeNotPermittedError(
            "The bundle makes changes that need a fresh sign-in, which an access token "
            "or a service account cannot give: " + ", ".join(fresh),
            detail={"routes": fresh, "reason": "step_up_token"},
        )
    max_age = get_settings().step_up_max_age_seconds
    raise StepUpRequiredError(
        "The bundle makes changes that need a fresh sign-in: " + ", ".join(fresh),
        max_age=max_age,
        detail={"routes": fresh, "max_age": max_age},
    )


async def _dispatch_export_single_yaml(
    db: AsyncSession,
    req: ConfigExchangeOperationRequest,
    ctx: DispatchContext,
    started_at: datetime,
) -> dict[str, Any]:
    yaml_content = await export_single_yaml(db, include_file_catalog=req.include_file_catalog)
    counts = {"bytes": len(yaml_content.encode("utf-8"))}
    await _record_config_exchange_run(
        db,
        operation="export",
        transport=req.transport.value,
        actor=ctx.actor,
        correlation_id=ctx.correlation_id,
        started_at=started_at,
        status="success",
        counts=counts,
        org_id=_ambient_org_id(),
    )
    return {
        "correlation_id": ctx.correlation_id,
        "yaml_content": yaml_content,
        "bytes": counts["bytes"],
    }


async def _dispatch_plan_single_yaml(
    db: AsyncSession,
    req: ConfigExchangeOperationRequest,
    ctx: DispatchContext,
    started_at: datetime,
) -> ConfigExchangePlanResponse:
    if not req.yaml_content:
        raise InvalidPayloadError("yaml_content is required for SINGLE_YAML PLAN")
    payload = req.yaml_content.encode("utf-8")
    settings = get_settings()
    max_bytes = settings.config_exchange_plan_inline_bytes
    if len(payload) > max_bytes:
        raise PayloadTooLargeError(
            f"Payload {len(payload)} bytes exceeds inline cap {max_bytes}",
            detail={"size": len(payload), "limit": max_bytes},
        )
    # Checked at the preview too, so it says what the apply would say. The
    # fresh sign-in is asked for when the bundle is applied.
    await _ensure_access_changes_permitted(db, ctx, req.yaml_content, writes=False)

    result = await import_single_yaml(
        ImportRequest(yaml_content=req.yaml_content, dry_run=True),
        db,
        created_by=ctx.actor,
        allow_host_access=ctx.actor_is_admin,
        catalog_platform_admin=_caller_is_platform_admin(ctx),
        may_change_access=_access_change_check(db, ctx),
    )
    counts, summary, diffs = _summarize_import_result(result)
    effective_org_id = await _effective_org_id(db, result)
    plan = await plan_store.create_plan(
        db,
        actor_user_id=await _actor_user_id(db, ctx.actor_sub),
        actor_kind=ctx.actor_kind,
        scope=req.scope,
        layout=req.layout,
        transport=req.transport,
        content=payload,
        summary=summary,
        diffs=diffs,
        correlation_id=ctx.correlation_id,
        ttl_seconds=get_settings().config_exchange_plan_ttl_seconds,
        org_id=effective_org_id,
    )

    status = "success" if result.success else "failed"
    await _record_config_exchange_run(
        db,
        operation="plan",
        transport=req.transport.value,
        actor=ctx.actor,
        correlation_id=ctx.correlation_id,
        started_at=started_at,
        status=status,
        counts=counts.model_dump(),
        org_id=effective_org_id,
    )

    return ConfigExchangePlanResponse(
        plan_id=plan.id,
        correlation_id=ctx.correlation_id,
        content_sha256=plan.content_sha256,
        expires_at=plan.expires_at,
        layout=req.layout,
        transport=req.transport,
        scope=req.scope,
        counts=counts,
        summary=summary,
        diffs=diffs,
        conflicts=[],
        destructive_count=0,
        requires_destructive_confirmation=False,
        status=ConfigExchangePlanStatus.PENDING,
        errors=_import_errors(result),
        warnings=_import_warnings(result),
    )


async def _dispatch_import_single_yaml(
    db: AsyncSession,
    req: ConfigExchangeOperationRequest,
    ctx: DispatchContext,
    started_at: datetime,
) -> ConfigExchangeApplyResponse:
    if not req.yaml_content:
        raise InvalidPayloadError("yaml_content is required for SINGLE_YAML IMPORT")
    await _ensure_access_changes_permitted(db, ctx, req.yaml_content)
    post_commit_actions: list[SecretBackendSyncAction] = []
    result = await import_single_yaml(
        ImportRequest(yaml_content=req.yaml_content, dry_run=False),
        db,
        created_by=ctx.actor,
        post_commit_actions=post_commit_actions,
        allow_host_access=ctx.actor_is_admin,
        catalog_platform_admin=_caller_is_platform_admin(ctx),
        may_change_access=_access_change_check(db, ctx),
    )
    await _run_secret_backend_post_commit_actions(db, result, post_commit_actions)
    _invalidate_org_caches_if_changed(result)
    await _refresh_permission_cache_if_changed(result)
    counts, summary, diffs = _summarize_import_result(result)
    if result.success:
        status_str = "success" if (counts.created + counts.updated) > 0 else "noop"
        plan_status = ConfigExchangePlanStatus.CONSUMED
    else:
        status_str = "failed"
        plan_status = ConfigExchangePlanStatus.INVALIDATED

    effective_org_id = await _effective_org_id(db, result)
    await _record_config_exchange_run(
        db,
        operation="import",
        transport=req.transport.value,
        actor=ctx.actor,
        correlation_id=ctx.correlation_id,
        started_at=started_at,
        status=status_str,
        counts=counts.model_dump(),
        org_id=effective_org_id,
    )
    await _emit_config_exchange_audit_logs(
        db,
        operation="import",
        transport=req.transport.value,
        layout=req.layout.value,
        ctx=ctx,
        status=status_str,
        counts=counts,
        summary=summary,
        diffs=diffs,
        warnings=_import_warnings(result),
        org_id=effective_org_id,
    )
    # After the audit entries, so the commit stores them with the changes.
    await _apply_platform_settings_if_changed(db, result)

    return ConfigExchangeApplyResponse(
        plan_id=req.plan_id or UUID(int=0),
        correlation_id=ctx.correlation_id,
        status=plan_status,
        counts=counts,
        summary=summary,
        errors=_import_errors(result),
        warnings=_import_warnings(result),
    )


async def _dispatch_apply_single_yaml(
    db: AsyncSession,
    req: ConfigExchangeOperationRequest,
    ctx: DispatchContext,
    started_at: datetime,
) -> ConfigExchangeApplyResponse:
    if req.plan_id is None:
        raise InvalidPayloadError("plan_id is required for APPLY")
    plan = await plan_store.load_plan_for_apply(
        db,
        plan_id=req.plan_id,
        expected_sha256=req.content_sha256,
    )

    summary_dict = plan.summary_json or {}
    error_total = sum(
        int(section.get("errors", 0))
        for section in summary_dict.values()
        if isinstance(section, dict)
    )
    if error_total > 0:
        raise PlanHasConflictsError(
            f"Plan has {error_total} errors and cannot be applied without resolution",
            detail={"errors": error_total},
        )

    destructive_count = int(summary_dict.get("destructive_count", 0))
    if destructive_count > 0 and not req.confirm_destructive:
        raise DestructiveConfirmationRequiredError(
            f"Plan touches {destructive_count} destructive items; confirm_destructive=true required",
            detail={"destructive_count": destructive_count},
        )

    # The applier's own rights decide, whoever computed the plan. Refusing
    # leaves the plan pending for a caller who holds them.
    await _ensure_access_changes_permitted(
        db, ctx, (plan.content_bytes or b"").decode("utf-8", errors="replace")
    )

    # Preflight checks above intentionally run before claim to preserve
    # APPLY preflight-before-claim behavior.
    plan = await plan_store.claim_plan_for_apply(
        db,
        plan_id=req.plan_id,
        expected_sha256=req.content_sha256,
    )

    try:
        yaml_content = (plan.content_bytes or b"").decode("utf-8")
        post_commit_actions: list[SecretBackendSyncAction] = []
        result = await import_single_yaml(
            ImportRequest(yaml_content=yaml_content, dry_run=False),
            db,
            created_by=ctx.actor,
            post_commit_actions=post_commit_actions,
            allow_host_access=ctx.actor_is_admin,
            catalog_platform_admin=_caller_is_platform_admin(ctx),
            may_change_access=_access_change_check(db, ctx),
        )
        await _run_secret_backend_post_commit_actions(db, result, post_commit_actions)
        _invalidate_org_caches_if_changed(result)
        await _refresh_permission_cache_if_changed(result)
    except UnicodeDecodeError as exc:
        await plan_store.mark_invalidated(db, plan, "utf8 decode failed")
        await _record_config_exchange_run(
            db,
            operation="apply",
            transport=plan.transport,
            actor=ctx.actor,
            correlation_id=ctx.correlation_id,
            started_at=started_at,
            status="failed",
        )
        raise InvalidPayloadError("Stored plan content is not valid UTF-8") from exc
    except Exception:
        await plan_store.mark_invalidated(db, plan, "exception during apply")
        await _record_config_exchange_run(
            db,
            operation="apply",
            transport=plan.transport,
            actor=ctx.actor,
            correlation_id=ctx.correlation_id,
            started_at=started_at,
            status="failed",
        )
        raise

    counts, summary, diffs = _summarize_import_result(result)
    if not result.success:
        await plan_store.mark_invalidated(db, plan, "import returned success=false")
        plan_status = ConfigExchangePlanStatus.INVALIDATED
        record_status = "failed"
    else:
        plan_status = ConfigExchangePlanStatus.CONSUMED
        record_status = "success" if (counts.created + counts.updated) > 0 else "noop"

    effective_org_id = await _effective_org_id(db, result)
    await _record_config_exchange_run(
        db,
        operation="apply",
        transport=plan.transport,
        actor=ctx.actor,
        correlation_id=ctx.correlation_id,
        started_at=started_at,
        status=record_status,
        counts=counts.model_dump(),
        org_id=effective_org_id,
    )
    await _emit_config_exchange_audit_logs(
        db,
        operation="apply",
        transport=plan.transport,
        layout=req.layout.value,
        ctx=ctx,
        status=record_status,
        counts=counts,
        summary=summary,
        diffs=diffs,
        warnings=_import_warnings(result),
        org_id=effective_org_id,
    )
    # After the audit entries, so the commit stores them with the changes.
    await _apply_platform_settings_if_changed(db, result)

    return ConfigExchangeApplyResponse(
        plan_id=plan.id,
        correlation_id=ctx.correlation_id,
        status=plan_status,
        counts=counts,
        summary=summary,
        errors=_import_errors(result),
        warnings=_import_warnings(result),
    )


async def _dispatch_operation(
    db: AsyncSession,
    req: ConfigExchangeOperationRequest,
    ctx: DispatchContext,
) -> Any:
    """Local CX dispatch implementation (SINGLE_YAML in v1)."""
    _ensure_supported(req)
    started_at = datetime.now(UTC)

    if req.layout != ConfigExchangeLayout.SINGLE_YAML:
        raise UnsupportedLayoutTransportError(
            f"Layout {req.layout.value} is reserved for native engines; "
            "façade dispatch is implemented for SINGLE_YAML only in v1",
            detail={"layout": req.layout.value},
        )

    if req.operation == ConfigExchangeOperation.EXPORT:
        return await _dispatch_export_single_yaml(db, req, ctx, started_at)
    if req.operation == ConfigExchangeOperation.PLAN:
        return await _dispatch_plan_single_yaml(db, req, ctx, started_at)
    if req.operation == ConfigExchangeOperation.IMPORT:
        return await _dispatch_import_single_yaml(db, req, ctx, started_at)
    if req.operation == ConfigExchangeOperation.APPLY:
        return await _dispatch_apply_single_yaml(db, req, ctx, started_at)

    raise UnsupportedLayoutTransportError(
        f"Operation {req.operation.value} not implemented",
        detail={"operation": req.operation.value},
    )


def _require_correlation_id(request: Request) -> str:
    raw = request.headers.get("x-correlation-id")
    if not raw:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "CORRELATION_ID_REQUIRED",
                "message": "X-Correlation-ID header is required",
                "details": {},
                "correlation_id": None,
            },
        )
    try:
        UUID(raw)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "CORRELATION_ID_INVALID",
                "message": "X-Correlation-ID must be a valid UUID",
                "details": {"value": raw},
                "correlation_id": raw,
            },
        ) from exc
    return raw


def _validate_correlation_id_value(value: str, *, source: str) -> str:
    try:
        UUID(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "CORRELATION_ID_INVALID",
                "message": "Correlation id must be a valid UUID",
                "details": {"value": value, "source": source},
                "correlation_id": value,
            },
        ) from exc
    return value


def _ensure_yaml_payload_size(
    yaml_content: str | None,
    *,
    limit: int,
    correlation_id: str,
) -> None:
    payload = yaml_content or ""
    size = len(payload.encode("utf-8"))
    if size > limit:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "PAYLOAD_TOO_LARGE",
                "message": "YAML payload exceeds configured size limit",
                "details": {"size": size, "limit": limit},
                "correlation_id": correlation_id,
            },
        )


def _build_dispatch_context(
    request: Request, body: ConfigExchangeOperationRequest
) -> DispatchContext:
    correlation_id = _require_correlation_id(request)
    principal = getattr(request.state, "principal", None)
    actor = getattr(principal, "username", None) or getattr(principal, "sub", None)
    is_service = bool(getattr(principal, "is_service_account", False))
    actor_kind = ConfigExchangeActorKind.SERVICE if is_service else ConfigExchangeActorKind.USER
    sub = getattr(principal, "sub", None)
    actor_is_admin = principal is not None and principal.has_role("admin")
    # The middleware already resolved the client address (proxy-aware) and
    # user agent into the audit context; fall back to the raw request only
    # when called outside one.
    audit_ctx = current_audit_context.get()
    return DispatchContext(
        correlation_id=correlation_id,
        actor=actor,
        actor_kind=actor_kind,
        actor_sub=sub,
        actor_username=getattr(principal, "username", None),
        client_ip=audit_ctx.client_ip
        if audit_ctx is not None
        else (request.client.host if request.client else None),
        user_agent=audit_ctx.user_agent
        if audit_ctx is not None
        else request.headers.get("user-agent"),
        actor_is_admin=actor_is_admin,
        principal=principal,
        auth_method=getattr(request.state, "auth_method", None),
    )


def _to_http_exception(
    err: ConfigExchangeError, correlation_id: str | None = None
) -> HTTPException:
    detail: dict[str, Any] = {
        "code": err.code,
        "message": err.message,
        "details": err.detail,
    }
    if correlation_id is not None:
        detail.setdefault("correlation_id", correlation_id)
    headers = None
    if isinstance(err, StepUpRequiredError):
        # The web app signs the user in again on this challenge and repeats
        # the request, as for any route that needs a fresh sign-in.
        headers = {"WWW-Authenticate": step_up_challenge(err.max_age)}
    return HTTPException(
        status_code=err.http_status,
        detail=detail,
        headers=headers,
    )


@router.post(
    "/operations",
    response_model=ConfigExchangePlanResponse | ConfigExchangeApplyResponse,
    responses={
        200: {
            "description": "Synchronous Configuration Exchange operation result",
            "content": {
                "application/json": {
                    "schema": {
                        "oneOf": [
                            {"$ref": "#/components/schemas/ConfigExchangePlanResponse"},
                            {"$ref": "#/components/schemas/ConfigExchangeApplyResponse"},
                        ]
                    }
                },
                "application/x-yaml": {"schema": {"type": "string"}},
                "text/yaml": {"schema": {"type": "string"}},
            },
        },
        **AUTH_ERROR_RESPONSES,
    },
)
async def dispatch_operation(
    body: ConfigExchangeOperationRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Dispatch a single CX operation.

    Response shape depends on the operation:
    - EXPORT (SINGLE_YAML, DOWNLOAD/INLINE): ``application/x-yaml`` body.
    - PLAN: :class:`ConfigExchangePlanResponse` JSON.
    - APPLY/IMPORT: :class:`ConfigExchangeApplyResponse` JSON.
    """
    ctx = _build_dispatch_context(request, body)
    if body.operation in {ConfigExchangeOperation.PLAN, ConfigExchangeOperation.IMPORT}:
        _ensure_yaml_payload_size(
            body.yaml_content,
            limit=get_settings().config_exchange_plan_inline_bytes,
            correlation_id=ctx.correlation_id,
        )

    try:
        result = await _dispatch_operation(db, body, ctx)
    except AccessChangeNotPermittedError as err:
        # Recorded like the middleware's own refusals of this route.
        await record_access_denied(
            request,
            getattr(request.state, "rbac_rule", None),
            status_code=err.http_status,
            reason="bundle_access_changes",
            detail=err.message,
            effective_roles=ctx.principal.all_roles if ctx.principal is not None else (),
            session_factory=async_session_factory,
        )
        raise _to_http_exception(err, correlation_id=ctx.correlation_id) from err
    except ConfigExchangeError as err:
        raise _to_http_exception(err, correlation_id=ctx.correlation_id) from err

    headers = {"X-Correlation-ID": ctx.correlation_id}

    if (
        body.operation == ConfigExchangeOperation.EXPORT
        and body.layout == ConfigExchangeLayout.SINGLE_YAML
    ):
        # Export: stream the YAML body. ``result`` is a dict with yaml_content.
        yaml_content = result["yaml_content"]
        return Response(
            content=yaml_content.encode("utf-8"),
            media_type="application/x-yaml",
            headers={
                **headers,
                "Content-Disposition": "attachment; filename=hegemony-export.yaml",
            },
        )

    if isinstance(result, ConfigExchangePlanResponse | ConfigExchangeApplyResponse):
        body_dict = result.model_dump(mode="json")
        return Response(
            content=json.dumps(body_dict),
            media_type="application/json",
            headers=headers,
        )

    # Fallback — should not happen with current dispatch surface.
    return Response(
        content=json.dumps({"correlation_id": ctx.correlation_id}),
        media_type="application/json",
        headers=headers,
    )


@router.post(
    "/operations/{correlation_id}/cancel",
    responses=AUTH_ERROR_RESPONSES,
)
async def cancel_operation(
    correlation_id: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Cancel an in-flight async git operation by correlation id.

    v1: only async git operations are cancellable; SINGLE_YAML and synchronous
    plan/apply complete inside the request lifecycle and have no cancel hook.
    Returns 409 if the correlation id refers to a synchronous operation.
    """
    _validate_correlation_id_value(correlation_id, source="path")
    # Currently, no async dispatch surface exists in the façade (Phase G ships
    # SINGLE_YAML synchronous flows only). Future EXPLODED_PLATFORM/FLOW_YAML
    # GIT operations will plug in here.
    raise HTTPException(
        status_code=409,
        detail={
            "code": "OPERATION_NOT_CANCELLABLE",
            "message": (
                "No async operation registered for this correlation id. "
                "v1 façade dispatches SINGLE_YAML synchronously."
            ),
            "details": {},
            "correlation_id": correlation_id,
        },
    )


@router.get(
    "/schema",
    response_model=ConfigExchangeSchemaResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_schema_template() -> ConfigExchangeSchemaResponse:
    """Get CX-native YAML schema template for the UI editor."""
    return ConfigExchangeSchemaResponse(schema=YAML_SCHEMA_TEMPLATE)


@router.get(
    "/resource-families",
    response_model=ResourceFamiliesResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_resource_families() -> ResourceFamiliesResponse:
    """List configurable resource families supported by serialization.

    Single source of truth (``ADAPTER_REGISTRY``) shared by the YAML export and
    platform-sync UIs so new families flow to every surface automatically.
    """
    families = sorted(family.value for family in get_supported_families())
    return ResourceFamiliesResponse(
        families=[
            ResourceFamilyInfo(value=value, label=_resource_family_label(value))
            for value in families
        ]
    )


@router.get(
    "/transfer/flows",
    response_model=ConfigExchangeTransferFlowsResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_transfer_source_flows(
    organization: str = Query(..., min_length=1, max_length=100),
    db: AsyncSession = Depends(get_db),
) -> ConfigExchangeTransferFlowsResponse:
    """List the flows of an organization that can be copied to another one."""
    try:
        flows = await list_transfer_flows(db, organization)
    except ConfigExchangeError as err:
        raise _to_http_exception(err) from err
    return ConfigExchangeTransferFlowsResponse(
        organization=organization,
        flows=[ConfigExchangeTransferFlow(**flow) for flow in flows],
    )


@router.post(
    "/transfer/bundle",
    response_model=ConfigExchangeTransferResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def build_transfer(
    body: ConfigExchangeTransferRequest,
    db: AsyncSession = Depends(get_db),
) -> ConfigExchangeTransferResponse:
    """Build the bundle that copies flows from one organization to another.

    The bundle holds the picked flows and the objects they use, and names the
    target organization. Nothing is written: preview and import it through
    ``POST /config-exchange/operations``, like any other bundle.
    """
    try:
        bundle = await build_transfer_bundle(
            db,
            source_organization=body.source_organization,
            target_organization=body.target_organization,
            flows=body.flows,
            include_attached=body.include_attached,
            include_targets=body.include_targets,
        )
    except ConfigExchangeError as err:
        raise _to_http_exception(err) from err
    return ConfigExchangeTransferResponse(
        source_organization=bundle.source_organization,
        target_organization=bundle.target_organization,
        yaml_content=bundle.yaml_content,
        items=[
            ConfigExchangeTransferItem(section=item.section, name=item.name, reason=item.reason)
            for item in bundle.items
        ],
        warnings=bundle.warnings,
    )


@router.get(
    "/projection",
    response_model=ConfigExchangeOperationListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_projection(
    db: AsyncSession = Depends(get_db),
    operation: str | None = Query(default=None),
    transport: str | None = Query(default=None),
    layout: str | None = Query(default=None),
    scope: str | None = Query(default=None),
    status: str | None = Query(default=None),
    trigger_source: str | None = Query(default=None),
    actor: str | None = Query(default=None),
    profile_id: UUID | None = Query(default=None),
    flow_id: UUID | None = Query(default=None),
    git_repo_id: UUID | None = Query(default=None),
    correlation_id: str | None = Query(default=None),
    native_record_kind: str | None = Query(default=None),
    started_at_from: datetime | None = Query(default=None),
    started_at_to: datetime | None = Query(default=None),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> ConfigExchangeOperationListResponse:
    """Return a paginated page of CX operations from ``v_config_exchange_operations`` (techspec §10)."""
    filters = projection.OperationFilters(
        operation=operation,
        transport=transport,
        layout=layout,
        scope=scope,
        status=status,
        trigger_source=trigger_source,
        actor=actor,
        profile_id=profile_id,
        flow_id=flow_id,
        git_repo_id=git_repo_id,
        correlation_id=correlation_id,
        native_record_kind=native_record_kind,
        started_at_from=started_at_from,
        started_at_to=started_at_to,
    )
    return await projection.list_operations(db, filters=filters, limit=limit, after_cursor=cursor)


@router.get(
    "/operations/{correlation_id}",
    response_model=ConfigExchangeOperationRecord,
    responses=AUTH_ERROR_RESPONSES,
)
async def get_operation(
    correlation_id: str,
    db: AsyncSession = Depends(get_db),
) -> ConfigExchangeOperationRecord:
    """Fetch a single CX operation record by correlation id from ``v_config_exchange_operations``."""
    record = await projection.get_operation(db, correlation_id)
    if record is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "OPERATION_NOT_FOUND",
                "message": f"No operation with correlation_id={correlation_id}",
            },
        )
    return record
