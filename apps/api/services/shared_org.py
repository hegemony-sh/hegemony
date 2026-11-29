# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Resolution of the designated shared organization (organizations.is_shared).

While the flagged org is active, its resources are readable — read-only —
from every other organization (see ``apps.api.tenancy``). Which org is
shared is data managed by platform admins (API/UI, config-exchange import),
not deployment configuration. Server-side trigger paths (schedules,
webhooks, nested runs, worker variable resolution) resolve it here on their
own session so the lookup stays transactionally consistent with the
surrounding work — unlike the middleware, which uses the TTL org cache on a
separate session factory.

Secret-namespace admission
--------------------------
The worker admits ``orgs/<shared-slug>/…`` secret paths only when the API
stamps the shared org's slug into the Temporal payload at run creation (and
at notification dispatch). :func:`shared_secret_namespace_admitted` decides
whether that stamp is made, governed by ``HEGEMONY_SHARED_ORG_SECRET_SCOPE``:

- ``always`` — every run and notification in every organization gets the
  shared namespace (legacy behaviour: any flow author can read any
  shared-org secret value).
- ``shared_resources`` — only when the work actually touches a shared
  resource: a shared-org flow, a shared-org device target, or a shared-org
  notification destination. A tenant's own flow on its own devices never
  sees the shared namespace.
"""

from collections.abc import Iterable
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Organization, Variable

SHARED_SECRET_SCOPE_ALWAYS = "always"
SHARED_SECRET_SCOPE_SHARED_RESOURCES = "shared_resources"


async def resolve_shared_org_id(
    db: AsyncSession,
    *,
    exclude_org_id: UUID | None = None,
) -> UUID | None:
    """Return the active shared org's id, or None when none is designated.

    None is also returned when the flagged org is deactivated (fail closed)
    and when it resolves to ``exclude_org_id`` — callers pass their consumer
    org there so acting *as* the shared org never yields a self-referential
    fallback.
    """
    shared_id = await db.scalar(
        select(Organization.id).where(
            Organization.is_shared.is_(True),
            Organization.is_active.is_(True),
        )
    )
    if shared_id is None or shared_id == exclude_org_id:
        return None
    return shared_id


async def load_org_variables(db: AsyncSession, org_id: UUID) -> dict[str, Any]:
    """Return the ``{name: value}`` variable set an organization's runs see.

    The org's own live variables, with the active shared org's merged in
    underneath as read-only defaults: the org's own variable always wins on
    a name collision. Soft-deleted variables are never included. Worker-side
    ``{{ vars.NAME }}`` rendering and form validation both use this set.
    """
    variables: dict[str, Any] = {}
    shared_id = await resolve_shared_org_id(db, exclude_org_id=org_id)
    if shared_id is not None:
        shared_result = await db.execute(
            select(Variable.name, Variable.value).where(
                Variable.org_id == shared_id,
                Variable.deleted_at.is_(None),
            )
        )
        variables = {name: value for name, value in shared_result.all()}

    result = await db.execute(
        select(Variable.name, Variable.value).where(
            Variable.org_id == org_id,
            Variable.deleted_at.is_(None),
        )
    )
    variables.update({name: value for name, value in result.all()})
    return variables


async def resolve_shared_org(db: AsyncSession) -> tuple[UUID, str] | None:
    """Return ``(id, slug)`` of the active shared org, or None when none is designated."""
    row = (
        await db.execute(
            select(Organization.id, Organization.slug).where(
                Organization.is_shared.is_(True),
                Organization.is_active.is_(True),
            )
        )
    ).first()
    if row is None:
        return None
    return row.id, row.slug


def shared_secret_namespace_admitted(
    *,
    scope: str,
    shared_org_id: UUID,
    run_org_id: UUID,
    flow_org_id: UUID | None,
    resource_org_ids: Iterable[UUID],
) -> bool:
    """Decide whether a run/notification may resolve the shared org's secrets.

    Args:
        scope: ``settings.shared_org_secret_scope`` (``always`` or
            ``shared_resources``).
        shared_org_id: The active shared organization.
        run_org_id: The consumer organization the work executes as.
        flow_org_id: Owner of the flow being executed (None when unknown).
        resource_org_ids: Owners of the other resources the work touches —
            the devices a run executes against, the destinations its flow is
            subscribed to notify, the destinations of a notification dispatch.

    Under ``always`` the answer is unconditionally True. Under
    ``shared_resources`` (the default) it is True only when the shared org
    owns the run, the flow, or at least one of the touched resources. Any
    other value denies: settings validation rejects it at startup, and this
    gate must fail closed if one ever gets through.
    """
    if scope == SHARED_SECRET_SCOPE_ALWAYS:
        return True
    if scope != SHARED_SECRET_SCOPE_SHARED_RESOURCES:
        return False
    if run_org_id == shared_org_id or flow_org_id == shared_org_id:
        return True
    return any(org_id == shared_org_id for org_id in resource_org_ids)
