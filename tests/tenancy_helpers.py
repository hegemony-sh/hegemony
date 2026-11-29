# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared multi-tenancy helpers for tests that invoke handlers directly.

HTTP-level tests get their org context from RBACMiddleware; direct handler
calls must supply one explicitly. DEFAULT_ORG_CTX mirrors what the
middleware attaches in dev mode (default org, platform admin).
"""

from collections.abc import Iterator
from contextlib import contextmanager

from apps.api.tenancy import (
    DEFAULT_ORG_ID,
    DEFAULT_ORG_NAME,
    DEFAULT_ORG_SLUG,
    OrgContext,
    current_org_id,
    shared_org_id,
)

DEFAULT_ORG_CTX = OrgContext(
    org_id=DEFAULT_ORG_ID,
    org_slug=DEFAULT_ORG_SLUG,
    org_name=DEFAULT_ORG_NAME,
    role="admin",
    is_platform_admin=True,
)


def org_ctx(org) -> OrgContext:
    """Build an OrgContext for an Organization row (org-admin perspective)."""
    return OrgContext(
        org_id=org.id,
        org_slug=org.slug,
        org_name=org.name,
        role="admin",
        is_platform_admin=False,
    )


@contextmanager
def org_context_vars(own_id, shared_id=None) -> Iterator[None]:
    """Set the tenancy ContextVars the way RBACMiddleware does for a request.

    ``current_org_id`` is the active org; passing ``shared_id`` also enables the
    shared-org read fallback. Both are reset on exit. Direct handler-call tests
    use this instead of routing through the middleware.
    """
    token = current_org_id.set(own_id)
    shared_token = shared_org_id.set(shared_id) if shared_id is not None else None
    try:
        yield
    finally:
        if shared_token is not None:
            shared_org_id.reset(shared_token)
        current_org_id.reset(token)
