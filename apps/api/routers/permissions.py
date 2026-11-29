# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Permissions editor admin endpoints.

Provides listing of merged permissions and CRUD for permission overrides.
"""

import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from ..audit import emit_audit_log, get_actor_info
from ..auth import CurrentPrincipal
from ..auth.permissions import (
    DISABLED_POLICY_NAME,
    OVERRIDABLE_POLICY_NAMES,
    UNDISABLEABLE_ACTIONS,
    ActionPermission,
    RoutePermission,
    get_action,
    get_action_routes,
    get_all_actions,
    get_all_permissions,
    get_registered_permission,
    get_yaml_policy_name,
    get_yaml_route_keys,
    is_action_editable,
    is_action_override_compatible,
    is_missing_table_error,
    is_permission_override_compatible,
    is_route_editable,
    is_step_up_editable,
    refresh_permission_overrides_cache,
    step_up_with_override,
)
from ..db import async_session_factory, get_db
from ..models import PermissionActionOverride, PermissionOverride, PermissionStepUpOverride
from ..schemas import (
    AUTH_ERROR_RESPONSES,
    ActionOverrideDeleteRequest,
    ActionOverrideDeleteResponse,
    ActionOverrideUpsertRequest,
    ActionOverrideUpsertResponse,
    ActionRow,
    ActionsListResponse,
    ActionStepUpDeleteRequest,
    ActionStepUpResponse,
    ActionStepUpUpsertRequest,
    PermissionOverrideDeleteRequest,
    PermissionOverrideDeleteResponse,
    PermissionOverrideUpsertRequest,
    PermissionOverrideUpsertResponse,
    PermissionRow,
    PermissionsListResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/settings", tags=["settings"])

_ALL_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")

#: Presentation order for the assignable-policy lists: widening first, the kill
#: switch last. Any overridable policy missing here is appended alphabetically,
#: so a new name is never silently dropped from the editor.
_PREFERRED_POLICY_ORDER = (
    "viewer",
    "auditor",
    "operator",
    "editor",
    "approver",
    "admin",
    "authenticated",
    "org_member",
    "org_admin",
    DISABLED_POLICY_NAME,
)
_POLICY_ORDER: tuple[str, ...] = (
    *(p for p in _PREFERRED_POLICY_ORDER if p in OVERRIDABLE_POLICY_NAMES),
    *sorted(OVERRIDABLE_POLICY_NAMES - set(_PREFERRED_POLICY_ORDER)),
)


@router.get(
    "/permissions",
    response_model=PermissionsListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_permissions(
    search: str | None = None,
    source: Literal["all", "override", "default"] = "all",
    db: AsyncSession = Depends(get_db),
) -> PermissionsListResponse:
    """List merged route permissions: registry defaults, action overrides and route overrides."""
    perms = get_all_permissions()

    overrides_map: dict[tuple[str, str], PermissionOverride] = {
        (r.method.upper(), r.path): r for r in await _load_override_rows(db, PermissionOverride)
    }
    action_overrides = _compatible_action_overrides(
        await _load_override_rows(db, PermissionActionOverride)
    )

    items: list[PermissionRow] = []

    for perm in perms:
        methods = perm.methods or frozenset(_ALL_METHODS)
        # Depends on the rule, not the method: compute it once per route.
        assignable = _assignable_route_policies(perm)
        for m in sorted(methods):
            method = m.upper()
            path = perm.path_pattern
            yaml_policy = get_yaml_policy_name(perm)
            editable = is_route_editable(perm)

            override = overrides_map.get((method, path))
            if override is not None and not is_permission_override_compatible(
                perm, override.policy
            ):
                override = None
            action_override = action_overrides.get(perm.action) if perm.action else None
            # What the route receives from its action, before any route override.
            inherited_policy = (
                action_override.policy if action_override is not None else yaml_policy
            )
            if override:
                effective_policy = override.policy
                source_val = "override"
                is_overridden = True
                override_id = override.id
                updated_at = override.updated_at
                updated_by = override.updated_by
            elif action_override is not None:
                effective_policy = action_override.policy
                source_val = "action_override"
                is_overridden = False
                override_id = None
                updated_at = action_override.updated_at
                updated_by = action_override.updated_by
            else:
                effective_policy = yaml_policy
                source_val = "default"
                is_overridden = False
                override_id = None
                updated_at = None
                updated_by = None

            items.append(
                PermissionRow(
                    method=method,
                    path=path,
                    action=perm.action,
                    policy=effective_policy,
                    yaml_default_policy=yaml_policy,
                    inherited_policy=inherited_policy,
                    source=source_val,
                    is_overridden=is_overridden,
                    editable=editable,
                    assignable_policies=assignable,
                    override_id=override_id,
                    updated_at=updated_at,
                    updated_by=updated_by,
                )
            )

    # Apply search filter
    if search:
        s = search.lower()
        items = [it for it in items if s in f"{it.method} {it.path}".lower()]

    # Apply source filter: "override" is any row whose effective policy is
    # not its default (route- or action-level); "default" is the rest.
    if source == "override":
        items = [it for it in items if it.source != "default"]
    elif source == "default":
        items = [it for it in items if it.source == "default"]

    # Count of route-level overrides among the merged items (excludes
    # orphaned DB rows); action-level reallocations are counted by the
    # actions endpoint.
    override_count = sum(1 for it in items if it.is_overridden)
    total = len(items)

    return PermissionsListResponse(items=items, total=total, override_count=override_count)


@router.put(
    "/permissions/override",
    response_model=PermissionOverrideUpsertResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def upsert_permission_override(
    request: PermissionOverrideUpsertRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> PermissionOverrideUpsertResponse:
    """Create or update a permission override.

    Validates the target exists in the registry and is editable.
    """
    # Validate route exists in the registry
    method_upper = request.method.upper()
    yaml_keys = get_yaml_route_keys()
    key = (method_upper, request.path)
    if key not in yaml_keys and ("*", request.path) not in yaml_keys:
        raise HTTPException(status_code=400, detail="Route not found in the permission registry")

    # Find corresponding RoutePermission to check its default policy
    rule = None
    for candidate in get_all_permissions():
        if candidate.path_pattern == request.path and (
            candidate.methods is None or method_upper in candidate.methods
        ):
            rule = candidate
            break

    if rule is None:
        raise HTTPException(status_code=400, detail="Route not found in the permission registry")

    yaml_policy = get_yaml_policy_name(rule)
    if not is_route_editable(rule):
        raise HTTPException(status_code=400, detail="Route policy is not editable")
    if not is_permission_override_compatible(rule, request.policy):
        raise HTTPException(
            status_code=400,
            detail=_incompatible_detail(rule.action, request.policy, "route"),
        )

    # Upsert
    override_stmt = select(PermissionOverride).where(
        PermissionOverride.method == method_upper,
        PermissionOverride.path == request.path,
    )
    existing = (await db.execute(override_stmt)).scalar_one_or_none()

    # The policy actually in force before this write: the route override when
    # there is one, else what the action hands down, else the registry default.
    # Reporting the registry default here would misstate what changed.
    previous_policy = existing.policy if existing else yaml_policy
    if existing is None and rule.action is not None:
        action_override = _compatible_action_overrides(
            await _load_override_rows(db, PermissionActionOverride)
        ).get(rule.action)
        if action_override is not None:
            previous_policy = action_override.policy

    # Short-circuit if the requested policy is already set (idempotent no-op)
    if existing and existing.policy == request.policy:
        return PermissionOverrideUpsertResponse(
            method=existing.method,  # type: ignore[arg-type]
            path=existing.path,
            policy=existing.policy,
            previous_policy=previous_policy,
            override_id=existing.id,
            updated_at=existing.updated_at,
        )

    actor_sub, actor_username = get_actor_info(principal)

    if existing:
        existing.policy = request.policy
        existing.updated_by = actor_username
        await db.flush()
        created = False
        override_obj = existing
    else:
        override_obj = PermissionOverride(
            method=request.method.upper(),
            path=request.path,
            policy=request.policy,
            updated_by=actor_username,
        )
        db.add(override_obj)
        try:
            await db.flush()
            created = True
        except IntegrityError:
            await db.rollback()
            override_obj = (await db.execute(override_stmt)).scalar_one()

            if override_obj.policy == request.policy:
                return PermissionOverrideUpsertResponse(
                    method=override_obj.method,  # type: ignore[arg-type]
                    path=override_obj.path,
                    policy=override_obj.policy,
                    previous_policy=previous_policy,
                    override_id=override_obj.id,
                    updated_at=override_obj.updated_at,
                )

            previous_policy = override_obj.policy
            override_obj.policy = request.policy
            override_obj.updated_by = actor_username
            await db.flush()
            created = False

    # Emit audit log
    await emit_audit_log(
        db=db,
        event_type="permission.override.created" if created else "permission.override.updated",
        action="create" if created else "update",
        outcome="success",
        resource_type="permission_override",
        resource_id=str(override_obj.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state={
            "method": method_upper,
            "path": request.path,
            "policy": previous_policy,
        },
        after_state={
            "method": method_upper,
            "path": request.path,
            "policy": request.policy,
        },
    )

    await db.commit()
    await db.refresh(override_obj)

    # Refresh cache (atomically swaps the snapshot); on failure the previous
    # snapshot stays in force until the periodic refresh - never the defaults.
    if not await refresh_permission_overrides_cache(async_session_factory):
        logger.warning("Cache refresh failed after upsert; the previous snapshot stays in force")

    return PermissionOverrideUpsertResponse(
        method=override_obj.method,  # type: ignore[arg-type]  # DB model str validated by schema
        path=override_obj.path,
        policy=override_obj.policy,
        previous_policy=previous_policy,
        override_id=override_obj.id,
        updated_at=override_obj.updated_at,
    )


@router.delete(
    "/permissions/override",
    response_model=PermissionOverrideDeleteResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def delete_permission_override(
    request: PermissionOverrideDeleteRequest = Depends(),
    *,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> PermissionOverrideDeleteResponse:
    """Delete a permission override and revert to the registry default."""
    method_upper = request.method.upper()
    path = request.path

    existing = (
        await db.execute(
            select(PermissionOverride).where(
                PermissionOverride.method == method_upper,
                PermissionOverride.path == path,
            )
        )
    ).scalar_one_or_none()

    # Determine registry default for response
    rule = None
    for candidate in get_all_permissions():
        if candidate.path_pattern == path and (
            candidate.methods is None or method_upper in candidate.methods
        ):
            rule = candidate
            break

    yaml_policy = get_yaml_policy_name(rule) if rule else "custom"
    # What the route actually falls back to: its action override when one is in
    # force, otherwise the registry default. Reporting the registry default
    # here would contradict what the middleware enforces after the refresh.
    reverted_to = yaml_policy
    if rule is not None and rule.action is not None:
        action_overrides = _compatible_action_overrides(
            await _load_override_rows(db, PermissionActionOverride)
        )
        action_override = action_overrides.get(rule.action)
        if action_override is not None:
            reverted_to = action_override.policy

    if existing:
        actor_sub, actor_username = get_actor_info(principal)

        await emit_audit_log(
            db=db,
            event_type="permission.override.deleted",
            action="delete",
            outcome="success",
            resource_type="permission_override",
            resource_id=str(existing.id),
            actor_sub=actor_sub,
            actor_username=actor_username,
            before_state={
                "method": existing.method,
                "path": existing.path,
                "policy": existing.policy,
            },
        )

        await db.delete(existing)
        await db.commit()

        # Refresh cache (atomically swaps the snapshot); on failure the previous
        # snapshot stays in force until the periodic refresh - never the defaults.
        if not await refresh_permission_overrides_cache(async_session_factory):
            logger.warning(
                "Cache refresh failed after delete; the previous snapshot stays in force"
            )

    return PermissionOverrideDeleteResponse(
        method=request.method,
        path=path,
        reverted_to_policy=reverted_to,
    )


# ============================================================
# Actions (resource:verb) — the allocation layer
# ============================================================


async def _load_override_rows(db: AsyncSession, model):
    """Load every row of an override table; an absent table reads as empty.

    Gracefully handles a deployment whose migrations have not been applied
    yet (the table does not exist). The failed statement is rolled back so
    the session stays usable for the next table; rows already loaded from
    another table are detached first, so that rollback cannot expire them
    into a lazy reload the async session would refuse.
    """
    try:
        result = await db.execute(select(model))
        rows = list(result.scalars().all())
        for row in rows:
            db.expunge(row)
        return rows
    except ProgrammingError as exc:
        if not is_missing_table_error(exc):
            raise
        logger.warning("%s table not present; showing defaults only", model.__tablename__)
        await db.rollback()
        return []


def _assignable_route_policies(rule: RoutePermission) -> list[str]:
    """Policies the route override endpoint would accept for ``rule``.

    The Routes editor renders exactly these, so it never offers a policy the
    upsert would reject: a target-org policy on a route without an
    ``{org_ref}`` parameter, or the kill switch on a route the console needs
    in order to recover.
    """
    if not is_route_editable(rule):
        return []
    return [p for p in _POLICY_ORDER if is_permission_override_compatible(rule, p)]


def _assignable_action_policies(action: ActionPermission) -> list[str]:
    """Policies the action override endpoint would accept for ``action``."""
    if not is_action_editable(action):
        return []
    return [p for p in _POLICY_ORDER if is_action_override_compatible(action, p)]


def _incompatible_detail(action: str | None, policy: str, layer: Literal["route", "action"]) -> str:
    """Explain a rejected override, naming the recovery guard when that is the cause."""
    if policy == DISABLED_POLICY_NAME and action in UNDISABLEABLE_ACTIONS:
        return (
            f"{action} cannot be disabled: the console loads it before it can render "
            "anything, so disabling it would leave no way back to this editor"
        )
    return f"Policy is incompatible with this {layer}"


def _compatible_action_overrides(
    rows: list[PermissionActionOverride],
) -> dict[str, PermissionActionOverride]:
    """Index action-override rows by action, dropping orphaned or incompatible ones."""
    compatible: dict[str, PermissionActionOverride] = {}
    for row in rows:
        action = get_action(row.action)
        if action is not None and is_action_override_compatible(action, row.policy):
            compatible[row.action] = row
    return compatible


def _step_up_overrides(rows: list[PermissionStepUpOverride]) -> dict[str, PermissionStepUpOverride]:
    """Index step-up override rows by action, dropping the ones the resolver ignores."""
    kept: dict[str, PermissionStepUpOverride] = {}
    for row in rows:
        action = get_action(row.action)
        if action is not None and is_step_up_editable(action):
            kept[row.action] = row
    return kept


def _step_up_route_labels(action: ActionPermission, required: bool | None) -> list[str]:
    """The action's routes (as "METHOD path") that ask for step-up under ``required``."""
    return [
        f"{method} {rule.path_pattern}"
        for rule in get_action_routes(action.key)
        for method in sorted(rule.methods or frozenset(_ALL_METHODS))
        if step_up_with_override(rule, method, required)
    ]


@router.get(
    "/permissions/actions",
    response_model=ActionsListResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def list_actions(
    search: str | None = None,
    source: Literal["all", "override", "default"] = "all",
    db: AsyncSession = Depends(get_db),
) -> ActionsListResponse:
    """List every RBAC action with its default policy, effective policy and routes."""
    action_overrides = _compatible_action_overrides(
        await _load_override_rows(db, PermissionActionOverride)
    )
    # Only overrides the resolver would honour count as pinning a route;
    # orphaned or incompatible rows are ignored here exactly as they are by
    # the cache and the routes listing.
    route_override_keys: set[tuple[str, str]] = set()
    for row in await _load_override_rows(db, PermissionOverride):
        key = (row.method.upper(), row.path)
        rule = get_registered_permission(*key)
        if rule is not None and is_permission_override_compatible(rule, row.policy):
            route_override_keys.add(key)

    step_up_overrides = _step_up_overrides(await _load_override_rows(db, PermissionStepUpOverride))

    items: list[ActionRow] = []
    for action in get_all_actions():
        routes = get_action_routes(action.key)
        step_up = step_up_overrides.get(action.key)
        route_labels: list[str] = []
        route_override_count = 0
        for rule in routes:
            for m in sorted(rule.methods or frozenset(_ALL_METHODS)):
                route_labels.append(f"{m} {rule.path_pattern}")
                if (m, rule.path_pattern) in route_override_keys:
                    route_override_count += 1

        override = action_overrides.get(action.key)
        items.append(
            ActionRow(
                action=action.key,
                resource=action.resource,
                verb=action.verb,
                description=action.description,
                default_policy=action.policy_name,
                policy=override.policy if override else action.policy_name,
                source="override" if override else "default",
                is_overridden=override is not None,
                editable=is_action_editable(action),
                assignable_policies=_assignable_action_policies(action),
                routes=route_labels,
                route_override_count=route_override_count,
                override_id=override.id if override else None,
                updated_at=override.updated_at if override else None,
                updated_by=override.updated_by if override else None,
                step_up_routes=_step_up_route_labels(action, step_up.required if step_up else None),
                step_up_default_routes=_step_up_route_labels(action, None),
                step_up_override=step_up.required if step_up else None,
                step_up_editable=is_step_up_editable(action),
                step_up_updated_at=step_up.updated_at if step_up else None,
                step_up_updated_by=step_up.updated_by if step_up else None,
            )
        )

    if search:
        s = search.lower()
        items = [
            it
            for it in items
            if s in it.action.lower()
            or s in it.description.lower()
            or any(s in route.lower() for route in it.routes)
        ]

    if source == "override":
        items = [it for it in items if it.is_overridden]
    elif source == "default":
        items = [it for it in items if not it.is_overridden]

    override_count = sum(1 for it in items if it.is_overridden)
    return ActionsListResponse(items=items, total=len(items), override_count=override_count)


@router.put(
    "/permissions/actions/override",
    response_model=ActionOverrideUpsertResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def upsert_action_override(
    request: ActionOverrideUpsertRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> ActionOverrideUpsertResponse:
    """Reallocate an action to a policy; every route of the action follows.

    Validates the action exists and is editable and that the policy is
    compatible with all of its routes.
    """
    action = get_action(request.action)
    if action is None:
        raise HTTPException(status_code=400, detail="Unknown action")
    if not is_action_editable(action):
        raise HTTPException(status_code=400, detail="Action policy is not editable")
    if not is_action_override_compatible(action, request.policy):
        raise HTTPException(
            status_code=400,
            detail=_incompatible_detail(action.key, request.policy, "action"),
        )

    override_stmt = select(PermissionActionOverride).where(
        PermissionActionOverride.action == action.key
    )
    existing = (await db.execute(override_stmt)).scalar_one_or_none()
    previous_policy = existing.policy if existing else action.policy_name

    # Short-circuit if the requested policy is already set (idempotent no-op)
    if existing and existing.policy == request.policy:
        return ActionOverrideUpsertResponse(
            action=existing.action,
            policy=existing.policy,
            previous_policy=previous_policy,
            override_id=existing.id,
            updated_at=existing.updated_at,
        )

    actor_sub, actor_username = get_actor_info(principal)

    if existing:
        existing.policy = request.policy
        existing.updated_by = actor_username
        await db.flush()
        created = False
        override_obj = existing
    else:
        override_obj = PermissionActionOverride(
            action=action.key,
            policy=request.policy,
            updated_by=actor_username,
        )
        db.add(override_obj)
        try:
            await db.flush()
            created = True
        except IntegrityError:
            await db.rollback()
            override_obj = (await db.execute(override_stmt)).scalar_one()

            if override_obj.policy == request.policy:
                return ActionOverrideUpsertResponse(
                    action=override_obj.action,
                    policy=override_obj.policy,
                    previous_policy=previous_policy,
                    override_id=override_obj.id,
                    updated_at=override_obj.updated_at,
                )

            previous_policy = override_obj.policy
            override_obj.policy = request.policy
            override_obj.updated_by = actor_username
            await db.flush()
            created = False

    await emit_audit_log(
        db=db,
        event_type=(
            "permission.action_override.created"
            if created
            else "permission.action_override.updated"
        ),
        action="create" if created else "update",
        outcome="success",
        resource_type="permission_action_override",
        resource_id=str(override_obj.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state={"action": action.key, "policy": previous_policy},
        after_state={"action": action.key, "policy": request.policy},
    )

    await db.commit()
    await db.refresh(override_obj)

    if not await refresh_permission_overrides_cache(async_session_factory):
        logger.warning(
            "Cache refresh failed after action upsert; the previous snapshot stays in force"
        )

    return ActionOverrideUpsertResponse(
        action=override_obj.action,
        policy=override_obj.policy,
        previous_policy=previous_policy,
        override_id=override_obj.id,
        updated_at=override_obj.updated_at,
    )


@router.delete(
    "/permissions/actions/override",
    response_model=ActionOverrideDeleteResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def delete_action_override(
    request: ActionOverrideDeleteRequest = Depends(),
    *,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> ActionOverrideDeleteResponse:
    """Delete an action override and revert the action to its default policy.

    Deleting an override that does not exist is a no-op for a registered
    action. An action the registry no longer knows can still have an orphaned
    row (left behind by a registry change); that row is deleted and reported
    with no default policy, but an unknown action without a row is a client
    error, as it is for the upsert.
    """
    action = get_action(request.action)

    existing = (
        await db.execute(
            select(PermissionActionOverride).where(
                PermissionActionOverride.action == request.action
            )
        )
    ).scalar_one_or_none()

    if action is None and existing is None:
        raise HTTPException(status_code=400, detail="Unknown action")
    default_policy = action.policy_name if action is not None else None

    if existing:
        actor_sub, actor_username = get_actor_info(principal)

        await emit_audit_log(
            db=db,
            event_type="permission.action_override.deleted",
            action="delete",
            outcome="success",
            resource_type="permission_action_override",
            resource_id=str(existing.id),
            actor_sub=actor_sub,
            actor_username=actor_username,
            before_state={"action": existing.action, "policy": existing.policy},
        )

        await db.delete(existing)
        await db.commit()

        if not await refresh_permission_overrides_cache(async_session_factory):
            logger.warning(
                "Cache refresh failed after action delete; the previous snapshot stays in force"
            )

    return ActionOverrideDeleteResponse(
        action=request.action,
        reverted_to_policy=default_policy,
    )


# ============================================================
# Step-up authentication per action
# ============================================================


def _step_up_action_or_400(key: str) -> ActionPermission:
    action = get_action(key)
    if action is None:
        raise HTTPException(status_code=400, detail="Unknown action")
    if not is_step_up_editable(action):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Step-up authentication cannot be switched for {action.key}: its policy "
                "signs nobody in, or the action is pinned"
            ),
        )
    return action


@router.put(
    "/permissions/actions/step-up",
    response_model=ActionStepUpResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def upsert_action_step_up(
    request: ActionStepUpUpsertRequest,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> ActionStepUpResponse:
    """Switch step-up authentication for an action.

    ``required: true`` asks for a recent sign-in on every route of the action
    that changes something, and on the routes the registry marks;
    ``required: false`` asks on none.
    """
    action = _step_up_action_or_400(request.action)

    stmt = select(PermissionStepUpOverride).where(PermissionStepUpOverride.action == action.key)
    existing = (await db.execute(stmt)).scalar_one_or_none()
    previous = existing.required if existing else None
    previous_routes = _step_up_route_labels(action, previous)
    routes = _step_up_route_labels(action, request.required)

    # Already set: an idempotent no-op.
    if existing and existing.required == request.required:
        return ActionStepUpResponse(
            action=action.key,
            step_up_override=existing.required,
            step_up_routes=routes,
            previous_step_up_routes=previous_routes,
            updated_at=existing.updated_at,
        )

    actor_sub, actor_username = get_actor_info(principal)
    if existing:
        existing.required = request.required
        existing.updated_by = actor_username
        row = existing
        created = False
    else:
        row = PermissionStepUpOverride(
            action=action.key, required=request.required, updated_by=actor_username
        )
        db.add(row)
        created = True
    try:
        await db.flush()
    except IntegrityError as exc:
        # Another request stored a row for this action first.
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="The action's step-up setting changed; try again"
        ) from exc

    await emit_audit_log(
        db=db,
        event_type=(
            "permission.step_up_override.created"
            if created
            else "permission.step_up_override.updated"
        ),
        action="create" if created else "update",
        outcome="success",
        resource_type="permission_step_up_override",
        resource_id=str(row.id),
        actor_sub=actor_sub,
        actor_username=actor_username,
        before_state={"action": action.key, "required": previous, "routes": previous_routes},
        after_state={"action": action.key, "required": request.required, "routes": routes},
    )

    await db.commit()
    await db.refresh(row)

    if not await refresh_permission_overrides_cache(async_session_factory):
        logger.warning(
            "Cache refresh failed after step-up upsert; the previous snapshot stays in force"
        )

    return ActionStepUpResponse(
        action=action.key,
        step_up_override=row.required,
        step_up_routes=routes,
        previous_step_up_routes=previous_routes,
        updated_at=row.updated_at,
    )


@router.delete(
    "/permissions/actions/step-up",
    response_model=ActionStepUpResponse,
    responses=AUTH_ERROR_RESPONSES,
)
async def delete_action_step_up(
    request: ActionStepUpDeleteRequest = Depends(),
    *,
    principal: CurrentPrincipal,
    db: AsyncSession = Depends(get_db),
) -> ActionStepUpResponse:
    """Clear an action's step-up override: the registry's marks apply again.

    Clearing an override that does not exist is a no-op for a registered
    action. A row left behind for an action the registry no longer knows is
    deleted; an unknown action without a row is a client error.
    """
    action = get_action(request.action)
    existing = (
        await db.execute(
            select(PermissionStepUpOverride).where(
                PermissionStepUpOverride.action == request.action
            )
        )
    ).scalar_one_or_none()

    if action is None and existing is None:
        raise HTTPException(status_code=400, detail="Unknown action")

    previous_routes = (
        _step_up_route_labels(action, existing.required if existing else None)
        if action is not None
        else []
    )
    routes = _step_up_route_labels(action, None) if action is not None else []

    if existing:
        actor_sub, actor_username = get_actor_info(principal)
        await emit_audit_log(
            db=db,
            event_type="permission.step_up_override.deleted",
            action="delete",
            outcome="success",
            resource_type="permission_step_up_override",
            resource_id=str(existing.id),
            actor_sub=actor_sub,
            actor_username=actor_username,
            before_state={
                "action": existing.action,
                "required": existing.required,
                "routes": previous_routes,
            },
        )
        await db.delete(existing)
        await db.commit()

        if not await refresh_permission_overrides_cache(async_session_factory):
            logger.warning(
                "Cache refresh failed after step-up delete; the previous snapshot stays in force"
            )

    return ActionStepUpResponse(
        action=request.action,
        step_up_override=None,
        step_up_routes=routes,
        previous_step_up_routes=previous_routes,
        updated_at=None,
    )
