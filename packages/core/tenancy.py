# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The default organization's identity, for components that do not import the API.

The worker knows a run's organization only by the id and slug in its workflow
input. This module lets it, and the API, tell the default organization apart
the same way.

This module MUST NOT import FastAPI, Temporal, SQLAlchemy, or any framework.
"""

from uuid import UUID

#: Fixed id of the bootstrap "default" organization, as the baseline migration
#: creates it. A single-tenant deployment keeps all its rows in this
#: organization. ``apps.api.tenancy.DEFAULT_ORG_ID`` is this value as a UUID.
DEFAULT_ORG_ID = "00000000-0000-0000-0000-000000000001"


def is_default_org(org_id: UUID | str | None) -> bool:
    """Whether ``org_id`` names the default organization.

    The id decides, never the slug: a slug can be changed, the id cannot. An
    unknown organization (``None`` or an empty string) is not the default one.
    """
    if not org_id:
        return False
    return str(org_id).lower() == DEFAULT_ORG_ID
