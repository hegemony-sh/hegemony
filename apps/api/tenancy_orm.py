# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""ORM-level multi-tenancy helpers and session guards.

Two complementary layers keep org-scoped rows inside their tenant:

1. **Explicit filters (primary).** Route handlers add
   ``org_filter(Model, org)`` / ``org_scoped(stmt, Model, org)`` to every
   query and stamp ``org_id=org.org_id`` on writes. Explicit filters are
   greppable, reviewable, and use the composite indexes directly.

2. **Session guards (safety net).** ``install_tenancy_guards()`` registers
   class-level Session events:

   - ``do_orm_execute``: adds ``with_loader_criteria(OrgScopedMixin, ...)``
     to every ORM SELECT while the ``current_org_id`` ContextVar holds a
     real org, so a *missed* explicit filter degrades to "no cross-tenant
     rows" instead of a leak.
   - ``before_flush``: stamps ``org_id`` on new OrgScopedMixin instances
     that were not stamped explicitly.

   Outside a request (worker callbacks, maintenance, startup, tests) the
   ContextVar is UNSCOPED and the guards do nothing.

**Shared-org read fallback.** When RBACMiddleware additionally sets the
``shared_org_id`` ContextVar (interactive org routes only, never platform
bindings), the SELECT net widens to "own org OR shared org" for EVERY
org-scoped model — whatever the shared org's members put there is readable
by all orgs — and ``before_flush`` gains a write guard that rejects any
insert/update/delete touching shared-org rows from another org with 403.
Read paths that use explicit filters opt in via ``org_read_filter`` /
``org_read_scoped`` / ``require_readable_org``; mutations keep the strict
helpers.

Known gaps of the safety net (why explicit filters stay mandatory):
- Core ``update()``/``delete()`` statements are not touched by
  ``with_loader_criteria``.
- ``session.get()`` identity-map hits bypass the SELECT criteria — use a
  filtered select or follow up with ``require_same_org``.
- Column refreshes and relationship lazy-loads are deliberately excluded
  (per SQLAlchemy guidance) to avoid detaching parent rows mid-refresh.
"""

import logging
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import Select, event, inspect as sa_inspect
from sqlalchemy.orm import Session, with_loader_criteria

from .tenancy import OrgContext, OrgScopedMixin, Unscoped, current_org_id, shared_org_id

logger = logging.getLogger(__name__)

_guards_installed = False


def _org_uuid(org: OrgContext | UUID) -> UUID:
    return org.org_id if isinstance(org, OrgContext) else org


def org_filter(model: Any, org: OrgContext | UUID) -> Any:
    """Return the ``model.org_id == <active org>`` criterion for WHERE clauses.

    ``model`` is any mapped class carrying ``org_id`` (i.e. an
    ``OrgScopedMixin`` subclass); typed ``Any`` because the mixin exposes the
    column via ``declared_attr``, which static checkers can't see through.
    """
    return model.org_id == _org_uuid(org)


def org_scoped(stmt: Select, model: Any, org: OrgContext | UUID) -> Select:
    """Constrain a select statement to the active organization."""
    return stmt.where(org_filter(model, org))


def require_same_org(
    entity: Any,
    org: OrgContext | UUID,
    *,
    resource: str = "Resource",
) -> Any:
    """Assert a fetched entity belongs to the active org; 404 otherwise.

    Returns the entity for chaining. ``None`` input also raises 404 so this
    can wrap get-or-404 lookups. Cross-org access intentionally reads as
    "not found" — resource existence in another tenant is never disclosed.
    """
    if entity is None or getattr(entity, "org_id", None) != _org_uuid(org):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{resource} not found")
    return entity


def shared_org_for_read(org: OrgContext | UUID) -> UUID | None:
    """Return the shared org id when the read fallback is active, else None.

    Active means: RBACMiddleware resolved the org flagged ``is_shared`` for
    this request (interactive org-scoped routes only) and the shared org is
    not the caller's own active org. Everywhere else — config exchange,
    platform sync, background jobs — the ContextVar is unset and this
    returns None, keeping those paths strictly single-org.
    """
    shared = shared_org_id.get()
    if shared is None or shared == _org_uuid(org):
        return None
    return shared


def is_shared_org_row(entity: Any) -> bool:
    """True when the entity is a shared-org row seen through the read fallback.

    Purely ContextVar-driven so response builders can flag rows without
    threading the org context around. Returns False whenever the fallback is
    inactive — including inside the shared org itself, where its rows are
    ordinary editable resources, and in unscoped/background contexts.
    """
    shared = shared_org_id.get()
    org = current_org_id.get()
    return (
        shared is not None
        and not isinstance(org, Unscoped)
        and org != shared
        and getattr(entity, "org_id", None) == shared
    )


def org_read_filter(model: Any, org: OrgContext | UUID) -> Any:
    """Read-path variant of :func:`org_filter` that also admits the shared org.

    Use ONLY on list/get queries; mutations must keep the strict
    :func:`org_filter` so shared rows stay untouchable. When the fallback is
    inactive this degenerates to the strict single-org criterion.
    """
    own = _org_uuid(org)
    shared = shared_org_for_read(own)
    if shared is None:
        return model.org_id == own
    return model.org_id.in_([own, shared])


def org_read_scoped(stmt: Select, model: Any, org: OrgContext | UUID) -> Select:
    """Constrain a read-path select to the active org plus the shared org."""
    return stmt.where(org_read_filter(model, org))


def require_readable_org(
    entity: Any,
    org: OrgContext | UUID,
    *,
    resource: str = "Resource",
) -> Any:
    """Read-path variant of :func:`require_same_org` that also admits the shared org.

    Returns the entity for chaining; 404s on None, on foreign-org rows, and
    on shared-org rows whenever the fallback is inactive.
    """
    own = _org_uuid(org)
    shared = shared_org_for_read(own)
    entity_org = getattr(entity, "org_id", None) if entity is not None else None
    if entity is None or (entity_org != own and (shared is None or entity_org != shared)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{resource} not found")
    return entity


def install_tenancy_guards() -> None:
    """Register the session-level scoping guards (idempotent, class-level).

    Called once from ``apps.api.db`` at import time so every Session in the
    process — request sessions, the middleware's PAT session, background
    jobs — is covered.
    """
    global _guards_installed
    if _guards_installed:
        return
    _guards_installed = True

    @event.listens_for(Session, "do_orm_execute")
    def _scope_selects_to_active_org(execute_state) -> None:
        if (
            not execute_state.is_select
            or execute_state.is_column_load
            or execute_state.is_relationship_load
        ):
            return
        org_id = current_org_id.get()
        if isinstance(org_id, Unscoped):
            return
        # Every lambda below is attached per-execution and re-extracts its
        # captured org id(s) as bound parameters on every run. Closure
        # tracking is left at its (documented-safe) default so the
        # statement-cache key can never conflate two tenants' criteria —
        # these lambdas ARE the org isolation boundary. Verified by the
        # sequential org-switch tests in tests/api/tenancy/.
        shared = shared_org_id.get()
        if shared is not None and shared != org_id:
            # Shared-org read fallback (interactive org routes only, see
            # tenancy.shared_org_id): every org-scoped model widens to
            # "own OR shared" — whatever the shared org's members created
            # is readable here. Writes are still blocked by the flush
            # guard below.
            execute_state.statement = execute_state.statement.options(
                with_loader_criteria(
                    OrgScopedMixin,
                    lambda cls: (cls.org_id == org_id) | (cls.org_id == shared),
                    include_aliases=True,
                )
            )
            return
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(
                OrgScopedMixin,
                lambda cls: cls.org_id == org_id,
                include_aliases=True,
            )
        )

    @event.listens_for(Session, "before_flush")
    def _stamp_active_org_on_new_rows(session, flush_context, instances) -> None:
        org_id = current_org_id.get()
        if isinstance(org_id, Unscoped):
            return
        for obj in session.new:
            if isinstance(obj, OrgScopedMixin) and obj.org_id is None:
                obj.org_id = org_id
        _reject_shared_org_writes(session, org_id)


def _reject_shared_org_writes(session: Session, org_id: UUID) -> None:
    """Flush-time backstop: shared-org rows are read-only outside the shared org.

    The read fallback (see ``tenancy.shared_org_id``) lets other orgs SEE
    shared-readable rows, which also means a handler could load one and try
    to mutate, delete, or re-parent it. Route handlers keep strict write
    filters, but this guard makes the invariant structural: while acting as
    any org other than the shared one, no flush may insert a row into the
    shared org, modify or delete a shared-org row, or move a row out of the
    shared org. Core ``update()``/``delete()`` statements bypass flush
    events and remain the explicit filters' responsibility (same documented
    gap as the SELECT net).
    """
    shared = shared_org_id.get()
    if shared is None or shared == org_id:
        return

    def _refuse(action: str, obj: Any) -> None:
        logger.warning(
            "Blocked %s of shared-org row %s.%s from org %s",
            action,
            type(obj).__name__,
            getattr(obj, "id", "?"),
            org_id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Shared organization resources are read-only",
        )

    for obj in session.new:
        if isinstance(obj, OrgScopedMixin) and obj.org_id == shared:
            _refuse("insert", obj)
    for obj in session.deleted:
        if isinstance(obj, OrgScopedMixin) and obj.org_id == shared:
            _refuse("delete", obj)
    for obj in session.dirty:
        if not isinstance(obj, OrgScopedMixin) or not session.is_modified(
            obj, include_collections=False
        ):
            continue
        # Catches both in-place edits of shared rows and attempts to steal
        # one by re-stamping org_id (history still holds the shared org).
        history = sa_inspect(obj).attrs.org_id.history
        if obj.org_id == shared or shared in (history.deleted or ()):
            _refuse("update", obj)
