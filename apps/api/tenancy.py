# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Multi-tenancy core: organization context and model scope classification.

Organizations are the top-level tenant boundary (see ``models.Organization``).
Every request that targets an org-scoped route resolves to exactly one active
organization, carried as an :class:`OrgContext` on ``request.state.org`` and
mirrored into the :data:`current_org_id` ContextVar for the ORM-level
scoping guards (see ``tenancy_orm.py``).

Code that runs outside a request (worker callbacks, startup provisioning,
maintenance jobs, tests) leaves the ContextVar at the :data:`UNSCOPED`
sentinel, which disables the automatic query filter — such code either
operates platform-wide on purpose or derives the org from a specific row.
"""

from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import ForeignKey
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from packages.core.tenancy import DEFAULT_ORG_ID as _CORE_DEFAULT_ORG_ID


class Unscoped:
    """Sentinel type marking the absence of an org scope (not the same as None)."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - repr only
        return "<UNSCOPED>"


UNSCOPED = Unscoped()

# Active organization id for the current execution context.
# Set by RBACMiddleware for the duration of a request; UNSCOPED elsewhere.
current_org_id: ContextVar[UUID | Unscoped] = ContextVar("current_org_id", default=UNSCOPED)

# Resolved id of the designated shared organization (the org row with
# ``is_shared = true``) for the current execution context, or None when the
# read fallback is inactive. Set by RBACMiddleware ONLY for interactive
# org-scoped requests, and only when the shared org is active and differs
# from the active org. Deliberately never set for config-exchange
# import/export, platform sync, git push, background jobs, or any other
# platform-level org binding — those stay strictly single-org so a tenant's
# export or sync can never serialize shared-org rows as its own (fail-closed
# by default).
shared_org_id: ContextVar[UUID | None] = ContextVar("shared_org_id", default=None)

# The organization a platform-scoped request named in X-Org-Id (or resolved
# to by default), or None. Set by RBACMiddleware beside ``current_org_id``
# for routes ``classify_route`` calls "platform", which act platform-wide
# rather than inside that organization. Audit entries do not take their
# organization from it: ``emit_audit_log`` treats a ``current_org_id`` equal
# to this value as unscoped, so such entries record the organization their
# caller passes or their entity carries, and NULL otherwise.
platform_request_org_id: ContextVar[UUID | None] = ContextVar(
    "platform_request_org_id", default=None
)

# Fixed id of the bootstrap "default" organization. Created by the baseline
# migration (001_baseline_1_0_0) and seeded in the test database fixtures.
# A single-tenant deployment keeps all its rows in this org.
DEFAULT_ORG_ID = UUID(_CORE_DEFAULT_ORG_ID)
DEFAULT_ORG_SLUG = "default"
DEFAULT_ORG_NAME = "Default Organization"

# Fixed id of the seeded "shared" organization (baseline migration). It exists on
# every deployment — mirroring the default org — but starts DEACTIVATED, so
# the cross-org read fallback is off until a platform admin enables the org.
# Which org is shared is data (organizations.is_shared), not configuration:
# admins may re-designate any org via the API/UI or config-exchange import.
SHARED_ORG_ID = UUID("00000000-0000-0000-0000-000000000002")
SHARED_ORG_SLUG = "shared"
SHARED_ORG_NAME = "Shared Organization"


def require_current_org_id(operation: str) -> UUID:
    """Return the active organization id or fail before an unscoped write.

    ORM inserts are stamped by the session before_flush guard, but Core bulk
    statements bypass that hook. Bulk materializers call this helper so their
    tenant boundary stays explicit and a missing execution scope fails before
    PostgreSQL reports a less useful NOT NULL violation.
    """
    org_id = current_org_id.get()
    if isinstance(org_id, Unscoped):
        raise RuntimeError(f"{operation} requires an active organization")
    return org_id


@dataclass(frozen=True)
class OrgContext:
    """Resolved active organization for a request.

    Attributes:
        org_id: Organization primary key.
        org_slug: URL- and secret-path-safe slug (immutable after creation).
        org_name: Display name.
        role: The caller's membership role within this org
            (admin/editor/operator/approver/auditor/viewer), or None when the caller
            has no membership (platform admins and platform PATs).
        is_platform_admin: True when the caller holds the Keycloak realm role
            ``admin`` (platform super-admin, may act across all orgs).
        is_platform_auditor: True when the caller is a platform auditor token
            (an unbound PAT whose one scope is ``auditor``). It reads the audit
            log of every organization and may call nothing else org-scoped.
    """

    org_id: UUID
    org_slug: str
    org_name: str
    role: str | None
    is_platform_admin: bool
    is_platform_auditor: bool = False


class OrgScopedMixin:
    """Mixin marking a table as org-scoped: NOT NULL org_id FK (hard tenant boundary).

    Applied to every aggregate root that belongs to exactly one organization
    (see the scope matrix below). Child rows that always hang off such a
    root (step_runs, run_events, webhook deliveries, …) derive their org
    through the parent and do NOT carry this mixin.

    The mixin also drives the session-level scoping guards in
    ``apps.api.tenancy_orm``: SELECTs against OrgScopedMixin models are
    automatically constrained to the active org, and new instances are
    stamped with it on flush when org_id was not set explicitly. ON DELETE
    RESTRICT keeps organizations undeletable while they own resources.

    Lives here (not in models.py) so ``tenancy_orm`` and ``db`` can import
    it without a circular dependency on the models module.
    """

    @declared_attr
    def org_id(cls) -> Mapped[UUID]:
        """Declare the NOT NULL, indexed ``org_id`` foreign key to ``organizations.id``."""
        return mapped_column(
            PGUUID(as_uuid=True),
            ForeignKey("organizations.id", ondelete="RESTRICT"),
            nullable=False,
            index=True,
        )


# ============================================================
# Model scope classification (single source of truth)
# ============================================================
# Every SQLAlchemy model (by __tablename__) must appear in exactly one of the
# four registries below. Enforced by tests/api/tenancy/test_model_scope_registry.py
# so new tables cannot silently dodge the tenancy decision.

# Tables with a NOT NULL org_id FK (OrgScopedMixin) — hard tenant boundary.
ORG_SCOPED_DIRECT: frozenset[str] = frozenset(
    {
        "sites",
        "devices",
        "inventory_objects",
        "inventory_discovered_object_types",
        "inventory_sync_watermarks",
        "inventory_sync_history",
        "flow_definitions",
        "runs",
        "schedules",
        "approval_requests",
        "secrets",
        "variables",
        "webhook_endpoints",
        "notification_destinations",
        "flow_notification_subscriptions",
        "git_repositories",
        "file_repositories",
        "file_repository_folders",
        "registry_credentials",
        "ssh_host_keys",
        "ssh_host_key_refusals",
        "ssh_host_key_exemptions",
        "trusted_cas",
        "stored_files",
        "inventory_provider_configs",  # destination org for synced resources
        "platform_sync_profiles",
        "tf_states",
    }
)

# Tables with a nullable org_id column (platform-level rows have none).
ORG_SCOPED_NULLABLE: frozenset[str] = frozenset(
    {
        "audit_logs",
        "personal_access_tokens",  # NULL = platform PAT
        "config_exchange_runs",
        "config_exchange_import_plans",
    }
)

# Tables whose org is derived through a parent row (no own column).
ORG_SCOPED_DERIVED: frozenset[str] = frozenset(
    {
        "flow_definition_versions",  # via flow_definitions
        "flow_attachments",  # via flow_definitions
        "flow_attachment_versions",  # via flow_definitions
        "run_targets",  # via runs
        "step_runs",  # via runs
        "run_events",  # via runs
        "run_artifacts",  # via runs
        "run_sources",  # via runs
        "monitors",  # via runs
        "monitor_samples",  # via runs
        "webhook_deliveries",  # via webhook_endpoints
        "git_sync_history",  # via git_repositories
        "platform_sync_runs",  # via platform_sync_profiles
        "tf_state_versions",  # via tf_states
        "tf_state_events",  # via tf_states
        "file_uploads",  # via file_repositories
        "run_access_tokens",  # via runs
    }
)

# Platform-global tables (shared infrastructure and identity).
PLATFORM_GLOBAL: frozenset[str] = frozenset(
    {
        "inventory_schema_cache",  # API structure shared across providers; never inventory data.
        "audit_log_sequence",  # one counter for the whole journal; no tenant data
        "audit_sinks",  # platform-wide stream destinations; each receives every organization
        "audit_stream_lease",  # which API instance sends the audit stream; no tenant data
        "users",
        "organizations",
        "org_memberships",
        "org_idp_mappings",  # org_id is a target reference, not a tenant stamp
        "secrets_backends",
        "permission_overrides",
        "permission_action_overrides",
        "permission_step_up_overrides",
        "platform_extensions",  # which installed extensions a platform admin enabled
        "platform_setting_overrides",  # platform settings changed in the UI
        "worker_heartbeats",
        "maintenance_jobs",
        "internal_idempotency_keys",  # services' retried writes, keyed by service kind
        "config_exchange_locks",
    }
)
