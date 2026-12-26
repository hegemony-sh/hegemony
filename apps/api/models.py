# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""SQLAlchemy models for Hegemony."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID as UUIDType, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    inspect,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, declared_attr, mapped_column, relationship
from sqlalchemy.orm.attributes import flag_modified

from packages.core.defaults import (
    DEFAULT_DEVICE_MGMT_PORT,
    DEFAULT_DEVICE_PLATFORM,
    DEFAULT_FLOW_NOTIFICATION_SUBSCRIPTION_ENABLED,
    DEFAULT_GIT_REPOSITORY_BRANCH,
    DEFAULT_GIT_REPOSITORY_SYNC_STALE_SECONDS,
    DEFAULT_NOTIFICATION_DESTINATION_ENABLED,
    DEFAULT_PLATFORM_SYNC_PROFILE_ENABLED,
    DEFAULT_PLATFORM_SYNC_PROFILE_SCHEDULE_ENABLED,
    DEFAULT_WEBHOOK_AUTH_MODE,
    DEFAULT_WEBHOOK_ENABLED,
    DEFAULT_WEBHOOK_RATE_LIMIT_PER_MINUTE,
    DEFAULT_WEBHOOK_REPLAY_WINDOW_SECONDS,
)
from packages.core.enums import (
    ApprovalKind,
    ApprovalSource,
    ApprovalStatus,
    ArtifactKind,
    AuditOutcome,
    AuditSinkStatus,
    EventKind,
    MaintenanceJobStatus,
    MaintenanceState,
    MonitorCheckId,
    MonitorStatus,
    MonitorTargetType,
    PlatformSyncOperation,
    PlatformSyncRunStatus,
    PlatformSyncTriggerSource,
    RunStatus,
    ScheduleStatus,
    ScheduleType,
    StepStatus,
    SyncMode,
    WebhookAuthMode,
)

from .db import Base
from .tenancy import OrgScopedMixin

# Timezone-aware DateTime type for PostgreSQL TIMESTAMPTZ
DateTimeTZ = DateTime(timezone=True)


# ============================================================
# Audit and Soft Delete Mixins
# ============================================================


class TimestampMixin:
    """Mixin providing created_at and updated_at timestamps.

    created_at: Set automatically on insert.
    updated_at: Set automatically on update via SQLAlchemy event listener.
    """

    @declared_attr
    def created_at(cls) -> Mapped[datetime]:
        """Declare the creation timestamp column, defaulted to the current UTC time on insert."""
        return mapped_column(DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False)

    @declared_attr
    def updated_at(cls) -> Mapped[datetime | None]:
        """Declare the last-update timestamp column, refreshed to UTC now on every update."""
        return mapped_column(DateTimeTZ, nullable=True, onupdate=lambda: datetime.now(UTC))


class AuditMixin:
    """Mixin providing created_by and updated_by tracking.

    Stores user subject ID (principal.sub) for accountability.
    Must be set explicitly by API handlers.
    """

    @declared_attr
    def created_by(cls) -> Mapped[str | None]:
        """Declare the column holding the creating user's subject ID."""
        return mapped_column(String(255), nullable=True)

    @declared_attr
    def updated_by(cls) -> Mapped[str | None]:
        """Declare the column holding the last updating user's subject ID."""
        return mapped_column(String(255), nullable=True)


class ConnectionTestMixin:
    """Mixin keeping the outcome of the last connection test.

    Written by ``services.connection_checks`` only: by the background check and
    by the manual test. All NULL means not tested since the connection settings
    last changed.
    """

    @declared_attr
    def last_tested_at(cls) -> Mapped[datetime | None]:
        """Declare the column holding when the connection was last tested."""
        return mapped_column(DateTimeTZ, nullable=True)

    @declared_attr
    def last_test_ok(cls) -> Mapped[bool | None]:
        """Declare the column holding whether the last test passed."""
        return mapped_column(Boolean, nullable=True)

    @declared_attr
    def last_test_error(cls) -> Mapped[str | None]:
        """Declare the column holding why the last test failed."""
        return mapped_column(Text, nullable=True)


class SoftDeleteMixin:
    """Mixin providing soft delete capability.

    deleted_at: Timestamp when entity was soft-deleted (null = active).
    deleted_by: User subject ID who performed the deletion.
    """

    @declared_attr
    def deleted_at(cls) -> Mapped[datetime | None]:
        """Declare the indexed soft-delete timestamp column (NULL means active)."""
        return mapped_column(DateTimeTZ, nullable=True, index=True)

    @declared_attr
    def deleted_by(cls) -> Mapped[str | None]:
        """Declare the column holding the deleting user's subject ID."""
        return mapped_column(String(255), nullable=True)

    @property
    def is_deleted(self) -> bool:
        """Check if the entity is soft-deleted."""
        return self.deleted_at is not None


# OrgScopedMixin (NOT NULL org_id FK — the hard tenant boundary) lives in
# apps.api.tenancy so the ORM guards can import it without a circular
# dependency on this module. Imported here for model declarations below.


# ============================================================
# Inventory Models
# ============================================================


class Site(TimestampMixin, AuditMixin, SoftDeleteMixin, OrgScopedMixin, Base):
    """Site model representing a location in the site hierarchy.

    Sites form a tree structure (e.g., Global > Europe > Prague > DC).
    Devices belong to sites, and target selectors can filter by site.
    """

    __tablename__ = "sites"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    provider_id: Mapped[str] = mapped_column(String(255), nullable=False, default="local")
    external_id: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Location info (can be JSON for lat/long or string for address)
    location: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Tags as key=value map for filtering
    tags: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    descriptive: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Parent site for hierarchy (null = root site)
    parent_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sites.id"), nullable=True
    )
    # Provider-driven staleness, mirroring Device: a site the provider stops
    # reporting is marked stale rather than deleted.
    sync_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default=text("'active'")
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    # The stored object this site was projected from, as for a device. It is what a
    # site's "referenced by" list reads from: the objects whose edges point at it.
    source_object_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("inventory_objects.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Relationships
    parent: Mapped["Site | None"] = relationship(
        "Site",
        remote_side="Site.id",
        back_populates="children",
        foreign_keys="Site.parent_id",
    )
    children: Mapped[list["Site"]] = relationship(
        "Site",
        back_populates="parent",
        cascade="all, delete-orphan",
        foreign_keys="Site.parent_id",
    )
    devices: Mapped[list["Device"]] = relationship("Device", back_populates="site_rel")

    __table_args__ = (
        # Its unique index serves the (provider_id, external_id) lookups and the
        # upsert's ON CONFLICT; a plain index on the same columns would duplicate it.
        UniqueConstraint("provider_id", "external_id", name="uq_sites_provider_external"),
        CheckConstraint(
            "provider_id = 'local' OR external_id IS NOT NULL",
            name="ck_sites_external_id_required",
        ),
        CheckConstraint(
            "sync_status IN ('active', 'stale')",
            name="ck_sites_sync_status",
        ),
        Index("ix_sites_provider_id", "provider_id"),
        Index("ix_sites_provider_sync_status", "provider_id", "sync_status"),
        Index("ix_sites_parent_deleted", "parent_id", "deleted_at"),
        Index("ix_sites_descriptive_gin", "descriptive", postgresql_using="gin"),
        # Hot path: org-scoped site listings (active rows)
        Index("ix_sites_org_deleted", "org_id", "deleted_at"),
    )


class InventoryProviderConfig(TimestampMixin, AuditMixin, SoftDeleteMixin, OrgScopedMixin, Base):
    """Configured external inventory provider.

    The built-in local provider has no row; external provider ids are derived
    by :func:`apps.api.services.inventory.registry.derive_provider_id` —
    ``{provider_type}:{name}`` for the default org (pre-tenancy form, keeps
    existing ids and their provenance references stable) and
    ``{provider_type}:{name}:{org_id}`` for every other org — and stored in
    ``id`` for immutable provenance. Uniqueness of ``(provider_type, name)``
    is per organization; the id embeds the org for global PK uniqueness.
    """

    __tablename__ = "inventory_provider_configs"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    provider_type: Mapped[str] = mapped_column(String(50), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    config_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    discovery_config_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    discovery_cache_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    discovery_checked_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    last_tested_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_test_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sync_interval_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1800, server_default=text("1800")
    )
    # Which object types beyond devices and sites this provider syncs. NULL means
    # every type the provider serves (a plugin upgrade that adds one is picked
    # up); a list restricts the sync to those and marks the others' rows stale.
    object_types: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    #: Ask this provider for what changed rather than for everything, where it can.
    #:
    #: Off by default and for every provider that predates the column. Delta reading
    #: brings failure modes a full read does not have, so a provider inherits them only
    #: when someone chooses them.
    delta_sync_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    #: How long this provider may go without reading a family in full.
    #:
    #: A delta read cannot see a deletion -- a deleted record is in no answer -- so this
    #: is how long a deleted record may linger before a full pass notices it is gone.
    full_reconcile_interval_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=86400, server_default=text("86400")
    )
    #: Whether a flow step (``inventory.sync``) may start a sync of this provider.
    #:
    #: Starting a sync is an admin action and flows are written by editors, so
    #: an admin turns this on per provider. Off by default.
    step_sync_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    last_sync_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_sync_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    # A sync claim is a lease, not a flag: ``last_sync_status = 'running'`` blocks
    # another run only while ``sync_lease_expires_at`` is ahead of now, and the
    # run holding the claim proves it on its final bookkeeping with the token, so
    # a run that lost its claim cannot overwrite the one that took over.
    sync_lease_expires_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    sync_claim_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # Consecutive failed syncs; sets the retry backoff and resets on success.
    sync_failure_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

    __table_args__ = (
        # Provider types are validated against the inventory registry (built-in
        # providers + out-of-tree plugins registered via the
        # ``hegemony.inventory_plugins`` entry-point group), not a closed CHECK.
        CheckConstraint(
            "last_sync_status IS NULL OR last_sync_status IN ('running', 'ok', 'partial', 'error')",
            name="ck_inventory_provider_configs_last_sync_status",
        ),
        Index(
            "ix_inventory_provider_configs_org_type_name_unique",
            "org_id",
            "provider_type",
            "name",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index("ix_inventory_provider_configs_enabled", "enabled", "deleted_at"),
        Index("ix_inventory_provider_configs_type_name", "provider_type", "name"),
        Index("ix_inventory_provider_configs_next_sync_at", "next_sync_at"),
        Index("ix_inventory_provider_configs_sync_lease_expires_at", "sync_lease_expires_at"),
    )


class InventorySyncHistory(OrgScopedMixin, Base):
    """Per-run history for inventory provider syncs (manual + scheduled)."""

    __tablename__ = "inventory_sync_history"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    provider_config_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("inventory_provider_configs.id", ondelete="CASCADE"),
        nullable=False,
    )
    trigger_source: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, default=lambda: datetime.now(UTC), server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    items_added: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    items_updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    items_unchanged: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    items_stale: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    items_restored: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sites_added: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sites_updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sites_stale: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    sites_restored: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Structured failure detail beside the message: for a 'partial' run, one
    # envelope per object type that failed (code, message, retryable, cause
    # chain, safe details); error_code/retryable summarize an outright error.
    error_detail: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    retryable: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "trigger_source IN ('manual', 'tick', 'startup', 'flow')",
            name="ck_inventory_sync_history_trigger_source",
        ),
        CheckConstraint(
            "status IN ('running', 'ok', 'partial', 'error')",
            name="ck_inventory_sync_history_status",
        ),
        Index(
            "ix_inventory_sync_history_provider_started",
            "provider_config_id",
            text("started_at DESC"),
        ),
    )


class InventorySchemaCache(Base):
    """Shared API structure only. Never contains credentials, rows or custom-field values."""

    __tablename__ = "inventory_schema_cache"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    schema: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTimeTZ, nullable=False)


class InventoryDiscoveredObjectType(OrgScopedMixin, Base):
    """An object type one configured provider reported that *its* instance serves.

    The object types in the registry belong to a provider *type* and are the same for
    every instance of it. These belong to one instance, and exist because that is not
    always the same thing: a NetBox with plugins installed serves models its plugin was
    never written to know about, and every instance has its own custom fields.

    Both halves of the provider's answer are stored. ``spec`` is what the platform
    renders and searches with; ``mapping`` is what it hands back to the provider when it
    asks for that family, because a provider instance is built fresh per operation and
    cannot remember what it discovered. A row without both is an object type nothing can
    fetch, which is why the SDK refuses to produce one.

    ``source_version`` is what makes a row stale rather than wrong: a description is only
    valid for the release that produced it, so an instance that has been upgraded needs
    re-discovering rather than trusting.
    """

    __tablename__ = "inventory_discovered_object_types"

    provider_config_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("inventory_provider_configs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    object_type: Mapped[str] = mapped_column(String(100), primary_key=True)
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    mapping: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: How this family becomes a platform device or site, when it does. NULL is the
    #: ordinary case: the family is stored and listed like any other object.
    binding: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    source_version: Mapped[str | None] = mapped_column(String(255), nullable=True)
    discovered_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, default=lambda: datetime.now(UTC), server_default=func.now()
    )

    __table_args__ = (Index("ix_inventory_discovered_object_types_provider", "provider_config_id"),)


class InventorySyncWatermark(OrgScopedMixin, Base):
    """How far through one provider's family the last sync got.

    A sync reads everything the provider serves, every time. For a source with fifty
    thousand devices and a thirty-minute cadence that is the same table pulled
    forty-eight times a day to learn that almost none of it moved. A provider that can
    answer "what changed since X" can be asked that instead, and this is where X lives.

    ``marker`` is opaque: whatever the provider stamped on the records it returned, kept
    as the highest seen. The platform compares markers as strings and never parses them,
    because only the source knows how its own ordering works.

    ``full_sync_at`` is the safety half, and the reason a watermark alone is not enough.
    A delta read returns what changed; it says nothing about what was *deleted*, because
    a deleted record is not in any answer. The pass that notices a deletion is the pass
    that sees the whole set and finds a row missing -- so the platform keeps reading
    everything on a cadence, and this records when it last did. A provider whose full
    pass is overdue reads in full whatever its watermark says.
    """

    __tablename__ = "inventory_sync_watermarks"

    provider_config_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("inventory_provider_configs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    object_type: Mapped[str] = mapped_column(String(100), primary_key=True)
    marker: Mapped[str] = mapped_column(String(255), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, default=lambda: datetime.now(UTC), server_default=func.now()
    )
    full_sync_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, default=lambda: datetime.now(UTC), server_default=func.now()
    )

    __table_args__ = (Index("ix_inventory_sync_watermarks_provider", "provider_config_id"),)


class InventoryObject(TimestampMixin, AuditMixin, SoftDeleteMixin, OrgScopedMixin, Base):
    """Generic federated inventory object for plugin-defined object types.

    Device and site keep their dedicated tables (``devices``/``sites``); every other
    object type registered by a plugin is materialized here, so net-new object types
    require no schema migration. Identity is ``(object_type, provider_id, external_id)``.
    """

    __tablename__ = "inventory_objects"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    object_type: Mapped[str] = mapped_column(String(100), nullable=False)
    provider_id: Mapped[str] = mapped_column(String(255), nullable=False)
    external_id: Mapped[str] = mapped_column(String(1024), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    attributes: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    descriptive: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    local_overrides: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    relationships: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)
    sync_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="active", server_default=text("'active'")
    )
    maintenance_state: Mapped[str] = mapped_column(
        String(32), nullable=False, default="active", server_default=text("'active'")
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "object_type",
            "provider_id",
            "external_id",
            name="uq_inventory_objects_type_provider_external",
        ),
        CheckConstraint(
            "sync_status IN ('active', 'stale')",
            name="ck_inventory_objects_sync_status",
        ),
        CheckConstraint(
            "maintenance_state IN ('active', 'maintenance', 'disabled')",
            name="ck_inventory_objects_maintenance_state",
        ),
        CheckConstraint("external_id <> ''", name="ck_inventory_objects_external_id_not_empty"),
        Index("ix_inventory_objects_type_provider", "object_type", "provider_id"),
        Index("ix_inventory_objects_provider_external", "provider_id", "external_id"),
        Index("ix_inventory_objects_attributes_gin", "attributes", postgresql_using="gin"),
        # Serves the "referenced by" read: which objects carry an edge to this one.
        Index(
            "ix_inventory_objects_relationships_gin",
            "relationships",
            postgresql_using="gin",
            postgresql_ops={"relationships": "jsonb_path_ops"},
        ),
    )


class SecretBackend(ConnectionTestMixin, Base):
    """Secret backend configuration stored in database.

    Backends define where secrets are stored (e.g., OpenBao).
    Sensitive config values use placeholder syntax and are resolved at runtime.

    Placeholder syntax:
    - {{ env('VAR_NAME') }} - reads from environment variable
    - {{ file('FILENAME') }} - reads from Docker secrets directory

    Example config for a KV v2 backend:
    {
        "address": "https://vault:8200",  # http:// needs allow_insecure_http
        "kv_mount": "hegemony",
        "token": "{{ env('VAULT_DEV_TOKEN') }}"  # Resolved from env at runtime
    }
    """

    __tablename__ = "secrets_backends"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Unique identifier used in secret references (e.g., "vault_local")
    tag: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    # Reference scheme used in secret references (e.g., "vault")
    scheme: Mapped[str] = mapped_column(String(100), nullable=False)
    # Human-readable name
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Backend type (e.g., "vault_kv2")
    type: Mapped[str] = mapped_column(String(50), nullable=False)
    # Schema type for UI form generation
    schema_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # Is this the default backend for new secrets?
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Is this backend enabled?
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Admin-set: reject secret create/update/delete against this backend (read + list stay
    # allowed). Independent of the backend type's capabilities.
    read_only: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # Backend configuration as JSON
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # Optional description
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTimeTZ, nullable=True, server_default=func.now(), onupdate=func.now()
    )
    # Audit fields
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Relationships
    secrets: Mapped[list["Secret"]] = relationship("Secret", back_populates="backend")


class Secret(OrgScopedMixin, Base):
    """Secret model storing metadata for backend-stored secrets.

    This table stores ONLY metadata - secret values live in the configured
    backend. The 'folder' field contains the path to the secret there.
    Workers resolve actual values just-in-time using the reference format:
    "<backend_scheme>://<folder>/<key>"
    """

    __tablename__ = "secrets"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # org_id comes from OrgScopedMixin (NOT NULL FK for multi-tenant isolation)
    # Unique name within org
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Optional description
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Backend FK (nullable during migration, will be required)
    backend_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("secrets_backends.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    # Path/folder in the secrets backend
    folder: Mapped[str] = mapped_column(String(1000), nullable=False)
    # True when the secret was claimed from pre-existing backend data (registered, not
    # written, by Hegemony): deleting it removes only metadata, never the backend data.
    claimed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTimeTZ, nullable=True, server_default=func.now(), onupdate=func.now()
    )
    # Track when the secret value was last rotated
    last_rotated_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    # Audit fields
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Relationships
    backend: Mapped["SecretBackend | None"] = relationship(
        "SecretBackend", back_populates="secrets"
    )

    __table_args__ = (
        # Secret names are unique per organization (org_id is NOT NULL now)
        UniqueConstraint("org_id", "name", name="uq_secrets_org_name"),
        Index("ix_secrets_org_backend", "org_id", "backend_id"),
        # One managed secret per backend path: generated folders case-fold names
        # ("My Secret" and "my secret" both map to orgs/default/secrets/my-secret),
        # so two rows could otherwise silently share — and clobber — one backend path.
        Index(
            "ix_secrets_backend_folder_unique",
            "backend_id",
            "folder",
            unique=True,
            postgresql_where=text("backend_id IS NOT NULL"),
        ),
    )


class Variable(TimestampMixin, AuditMixin, SoftDeleteMixin, OrgScopedMixin, Base):
    """Variable model storing cleartext global variables.

    Variables are a non-secret convenience mechanism resolved via ``{{ vars.NAME }}``.
    Unlike secrets, values are intentionally stored in DB cleartext.
    """

    __tablename__ = "variables"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # org_id comes from OrgScopedMixin (NOT NULL FK for multi-tenant isolation)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        # Variable names are unique per organization among active rows only, so a
        # name can be reused once the prior variable is soft-deleted (the create/
        # update dup-checks already filter deleted_at IS NULL). Matches the partial
        # unique on git_repositories / platform_sync_profiles / inventory configs.
        Index(
            "ix_variables_org_name_unique",
            "org_id",
            "name",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )


class Device(TimestampMixin, AuditMixin, SoftDeleteMixin, OrgScopedMixin, Base):
    """Device model representing a network device in inventory.

    Devices belong to sites and keep transport/vendor-specific access references
    in access_config.
    """

    __tablename__ = "devices"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    provider_id: Mapped[str] = mapped_column(String(255), nullable=False, default="local")
    external_id: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    maintenance_state: Mapped[MaintenanceState] = mapped_column(
        Enum(
            MaintenanceState,
            name="maintenancestate",
            values_callable=lambda e: [m.value for m in e],
            create_type=False,
        ),
        nullable=False,
        default=MaintenanceState.ACTIVE,
    )
    # The operator's lifecycle state, beside the provider's. While set, it is
    # the effective ``maintenance_state`` and the provider sync leaves the row's
    # state alone; the provider's own opinion is stamped into
    # ``descriptive["provider_maintenance_state"]`` so clearing the override
    # restores it at once. NULL means the provider's state is in effect.
    maintenance_state_override: Mapped[str | None] = mapped_column(String(32), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    hostname: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Multiple management IPs (primary + backup)
    mgmt_host: Mapped[str] = mapped_column(String(255), nullable=False)
    mgmt_port: Mapped[int] = mapped_column(
        Integer, default=DEFAULT_DEVICE_MGMT_PORT, nullable=False
    )
    mgmt_ips: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    # Device metadata
    platform: Mapped[str] = mapped_column(
        String(100), default=DEFAULT_DEVICE_PLATFORM, nullable=False
    )
    # Site FK
    site_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sites.id"), nullable=True
    )
    # Tags as key=value map for filtering
    tags: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    descriptive: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    tags_local: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    access_config: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    sync_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default=text("'active'")
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    attributes: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    source_object_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("inventory_objects.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    source_object: Mapped["InventoryObject | None"] = relationship(lazy="selectin")

    # Relationships
    site_rel: Mapped["Site | None"] = relationship("Site", back_populates="devices")
    __table_args__ = (
        UniqueConstraint("provider_id", "external_id", name="uq_devices_provider_external"),
        CheckConstraint(
            "provider_id = 'local' OR external_id IS NOT NULL",
            name="ck_devices_external_id_required",
        ),
        CheckConstraint(
            "sync_status IN ('active', 'stale')",
            name="ck_devices_sync_status",
        ),
        CheckConstraint(
            "maintenance_state_override IS NULL "
            "OR maintenance_state_override IN ('active', 'maintenance', 'disabled')",
            name="ck_devices_maintenance_state_override",
        ),
        Index("ix_devices_provider_external", "provider_id", "external_id"),
        Index("ix_devices_provider_id", "provider_id"),
        # Hot path: org-scoped device listings (active rows)
        Index("ix_devices_org_deleted", "org_id", "deleted_at"),
        Index("ix_devices_provider_sync_status", "provider_id", "sync_status"),
        Index("ix_devices_deleted_name", "deleted_at", "name"),
        Index("ix_devices_site_deleted", "site_id", "deleted_at"),
        Index("ix_devices_platform_deleted", "platform", "deleted_at"),
        Index("ix_devices_tags_local_gin", "tags_local", postgresql_using="gin"),
        Index("ix_devices_descriptive_gin", "descriptive", postgresql_using="gin"),
        Index("ix_devices_access_config_gin", "access_config", postgresql_using="gin"),
    )


# ============================================================
# Flow Engine Models
# ============================================================


class FlowDefinition(TimestampMixin, AuditMixin, SoftDeleteMixin, OrgScopedMixin, Base):
    """FlowDefinition model representing a reusable workflow template.

    A FlowDefinition contains an ordered set of steps that can be
    executed against targets. Flows use draft/commit versioning:
    - definition_json: current draft (what editor shows)
    - committed_version: points to active immutable version
    - versions: immutable snapshots created on commit
    """

    __tablename__ = "flow_definitions"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Tags as key=value map, the flow list's grouping and filtering axis.
    # Same shape as Device.tags and Site.tags so the vocabulary carries
    # across the product - including the absent server_default: the migration
    # sets the column's DEFAULT in PostgreSQL, while the test suite builds its
    # schema from this metadata on SQLite, where "'{}'::jsonb" is not DDL it
    # can parse.
    tags: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Pinned to the top of the flow list. A property of the flow rather than
    # of the browser looking at it, so an organization's few entry-point flows
    # are pinned for everyone and a configuration bundle can ship them that
    # way (migration 052).
    pinned: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Whether a person may start this flow by hand. Off makes the flow
    # automation-only: schedules, webhooks and a parent flow's ``flow.run``
    # step still start it, while ``POST /runs`` refuses. A column rather than
    # a key in ``definition_json`` for two reasons - it takes effect without a
    # commit, the way pausing a schedule does, and a manual run of an older
    # committed version cannot slip past a definition that predates the
    # switch. Same absent server_default as ``tags`` and ``pinned``: the
    # migration sets the DDL default, and SQLite test schemas come from this
    # metadata. See :mod:`apps.api.services.manual_run_policy`.
    manual_runs_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # The draft definition (what editor shows and edits)
    definition_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    # Draft schema version for editor/runtime alignment
    schema_version: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    # Versioning: committed_version points to active immutable version
    committed_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # When the draft was last saved
    draft_updated_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    # Git linkage
    git_repo_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("git_repositories.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    git_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    git_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sync_mode: Mapped[SyncMode | None] = mapped_column(
        Enum(
            SyncMode,
            name="syncmode",
            create_type=False,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=True,
    )
    auto_commit: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_synced_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    # Relationships
    runs: Mapped[list["Run"]] = relationship("Run", back_populates="flow_definition")
    versions: Mapped[list["FlowDefinitionVersion"]] = relationship(
        "FlowDefinitionVersion",
        back_populates="flow",
        cascade="all, delete-orphan",
        order_by="FlowDefinitionVersion.version.desc()",
    )
    git_repo: Mapped["GitRepository | None"] = relationship(
        "GitRepository",
        foreign_keys=[git_repo_id],
        lazy="noload",
    )

    # Unique constraint on name + version
    __table_args__ = (
        # Hot path: org-scoped flow listings (active rows)
        Index("ix_flow_definitions_org_deleted", "org_id", "deleted_at"),
        {"sqlite_autoincrement": True},
    )


class FlowDefinitionVersion(Base):
    """Immutable version of a flow definition.

    Created when a flow is "committed". Runs execute committed versions,
    not the draft. This provides auditability and rollback capability.
    """

    __tablename__ = "flow_definition_versions"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    flow_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("flow_definitions.id", ondelete="CASCADE"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    # The immutable definition snapshot
    definition_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    # Commit message (optional)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Who created this version
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )

    # Relationships
    flow: Mapped["FlowDefinition"] = relationship("FlowDefinition", back_populates="versions")
    attachments: Mapped[list["FlowAttachmentVersion"]] = relationship(
        "FlowAttachmentVersion",
        back_populates="flow_version",
        cascade="all, delete-orphan",
    )

    # Unique constraint on flow_id + version
    __table_args__ = (UniqueConstraint("flow_id", "version", name="uq_flow_version"),)


class FlowAttachment(Base):
    """File attachment associated with a flow definition.

    Flow attachments are reusable files (scripts, configs, templates)
    available to all runs of a flow.
    """

    __tablename__ = "flow_attachments"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    flow_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("flow_definitions.id", ondelete="CASCADE"),
        nullable=False,
    )
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Git linkage
    git_repo_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("git_repositories.id", ondelete="SET NULL"),
        nullable=True,
    )
    git_file_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    last_synced_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    # Relationships
    flow: Mapped["FlowDefinition"] = relationship("FlowDefinition")

    __table_args__ = (
        UniqueConstraint("flow_id", "filename", name="uq_flow_attachment_filename"),
        Index("ix_flow_attachments_flow_id", "flow_id"),
        Index("ix_flow_attachments_git_repo_id", "git_repo_id"),
    )


class FlowAttachmentVersion(Base):
    """Immutable snapshot of a flow attachment for a committed flow version.

    Draft edits live in ``flow_attachments``. When a flow is committed, every
    current draft attachment is copied into this table and tied to that specific
    flow definition version.
    """

    __tablename__ = "flow_attachment_versions"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    flow_definition_version_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("flow_definition_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    flow_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("flow_definitions.id", ondelete="CASCADE"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    flow_attachment_id: Mapped[UUIDType | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Relationships
    flow_version: Mapped["FlowDefinitionVersion"] = relationship(
        "FlowDefinitionVersion", back_populates="attachments"
    )
    flow: Mapped["FlowDefinition"] = relationship("FlowDefinition")

    __table_args__ = (
        UniqueConstraint(
            "flow_definition_version_id",
            "filename",
            name="uq_flow_attachment_version_filename",
        ),
        Index("ix_flow_attachment_versions_flow_version_id", "flow_definition_version_id"),
        Index("ix_flow_attachment_versions_flow_id_version", "flow_id", "version"),
    )


class Run(AuditMixin, SoftDeleteMixin, OrgScopedMixin, Base):
    """Run model representing a single execution of a FlowDefinition.

    A Run is created when a user starts a flow against specific targets.
    It tracks overall status, timing, and references all step executions.

    Stores resolved inputs and per-step target resolutions
    for deterministic execution.

    Note: Uses AuditMixin and SoftDeleteMixin but not TimestampMixin
    because it has custom timestamp fields (created_at, started_at, finished_at).
    """

    __tablename__ = "runs"
    __table_args__ = (
        UniqueConstraint("parent_step_run_id", name="uq_runs_parent_step_run_id"),
        # Hot path: org-scoped run listings ordered by recency
        Index("ix_runs_org_created", "org_id", "created_at"),
        # Dashboard aggregates: status rollups and completion-time windows,
        # neither of which the created_at index can serve (migration 043).
        Index("ix_runs_org_status", "org_id", "status"),
        Index("ix_runs_org_finished", "org_id", "finished_at"),
        # Last run per flow, for the flow list (migration 051). flow_id carries
        # a foreign key but no index of its own, so the grouped max(created_at)
        # behind /flows would scan the org's whole run history on every
        # request. Partial because a soft-deleted run is never the last run,
        # and they are the small minority the index can simply not carry.
        Index(
            "ix_runs_org_flow_created",
            "org_id",
            "flow_id",
            "created_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # User-facing run name (auto-generated but editable)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Reference to flow definition (nullable - flow can be deleted after run)
    # Denormalized flow_name/flow_version preserved for audit
    flow_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("flow_definitions.id", ondelete="SET NULL"), nullable=True
    )
    flow_version: Mapped[int] = mapped_column(Integer, nullable=False)
    flow_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Which committed version of the flow definition was executed
    flow_definition_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Temporal workflow ID for correlation
    workflow_id: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    # Temporal run ID (for constructing Temporal UI links)
    temporal_run_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Execution status
    status: Mapped[RunStatus] = mapped_column(
        Enum(RunStatus, values_callable=lambda e: [m.value for m in e], create_type=False),
        default=RunStatus.PENDING,
        nullable=False,
    )
    # Related targets keyed by role: { "hsrp_peer": ["uuid", ...], "upstream": [...] }
    related_targets_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, nullable=False
    )
    # Display-friendly target info: { "role": ["device_name", ...] } for UI rendering
    display_targets_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, nullable=False
    )
    # Resolved inputs from flow definition (validated at run creation)
    resolved_inputs_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, nullable=False
    )
    # Raw submitted inputs before resolution (audit trail)
    submitted_inputs_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, nullable=False
    )
    # Snapshot of resolved values with provenance metadata (label, source, etc.)
    resolved_inputs_snapshot_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, nullable=False
    )
    # Per-step target resolutions: { "step_id": ["device_uuid", ...] }
    step_targets_resolved_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, nullable=False
    )
    # Run-scoped mutable variables set by set_vars nodes: { "name": value }.
    # The workflow holds the authoritative copy in memory; this column is the
    # persisted snapshot for the UI and evidence ({{ run.vars.<name> }}).
    run_vars_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Run parameters (overrides, variables)
    params_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Schedule reference (if run was triggered by a schedule)
    schedule_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("schedules.id", ondelete="SET NULL"), nullable=True
    )
    schedule_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Trigger configuration as it stood when the run was created. Trigger
    # config is not versioned, so without this a finished run would render
    # today's schedules and webhooks instead of the ones it actually ran
    # under — the same reason flow_definition_version and schedule_name are
    # recorded rather than looked up.
    triggers_snapshot_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # Nested-flow lineage (if run was triggered by another run).
    parent_run_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    parent_step_run_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "step_runs.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_runs_parent_step_run_id",
        ),
        nullable=True,
        index=True,
    )
    # Execution timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    # Error info if failed
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    failed_at_step_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Pause/resume state
    is_paused: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    paused_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    # Step mode: the run pauses before each step node until it is turned off
    # (POST /runs?step_mode=true, DELETE /runs/{id}/step-mode).
    step_mode: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    # Execution affinity (shared-workspace pinning). Set once at run start when
    # the run contains any shared/explicit step. Identifies the worker host that
    # owns this run's shared workspace and the Temporal queue to dispatch its
    # shared/explicit steps to. NULL when the run is fully distributed.
    shared_worker_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    shared_task_queue: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Relationships
    flow_definition: Mapped["FlowDefinition"] = relationship(
        "FlowDefinition", back_populates="runs"
    )
    step_runs: Mapped[list["StepRun"]] = relationship(
        "StepRun",
        back_populates="run",
        cascade="all, delete-orphan",
        foreign_keys="StepRun.run_id",
    )
    run_events: Mapped[list["RunEvent"]] = relationship(
        "RunEvent", back_populates="run", cascade="all, delete-orphan"
    )
    run_artifacts: Mapped[list["RunArtifact"]] = relationship(
        "RunArtifact", back_populates="run", cascade="all, delete-orphan"
    )
    monitors: Mapped[list["Monitor"]] = relationship(
        "Monitor", back_populates="run", cascade="all, delete-orphan"
    )
    monitor_samples: Mapped[list["MonitorSample"]] = relationship(
        "MonitorSample", back_populates="run", cascade="all, delete-orphan"
    )
    approval_requests: Mapped[list["ApprovalRequest"]] = relationship(
        "ApprovalRequest",
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="ApprovalRequest.requested_at",
    )
    targets: Mapped[list["RunTarget"]] = relationship(
        "RunTarget", back_populates="run", cascade="all, delete-orphan"
    )


class RunTarget(Base):
    """Durable run target provenance snapshot."""

    __tablename__ = "run_targets"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    step_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    target_role: Mapped[str | None] = mapped_column(String(255), nullable=True)
    selector_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    selector_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    device_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("devices.id", ondelete="SET NULL"), nullable=True
    )
    provider_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_id: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    attrs: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )

    run: Mapped["Run"] = relationship("Run", back_populates="targets")
    device: Mapped["Device | None"] = relationship("Device")

    __table_args__ = (
        Index("ix_run_targets_run_id", "run_id"),
        Index("ix_run_targets_run_step", "run_id", "step_id"),
        Index("ix_run_targets_device_id", "device_id"),
        Index("ix_run_targets_provider_external", "provider_id", "external_id"),
        Index("ix_run_targets_run_provider_external", "run_id", "provider_id", "external_id"),
    )


class Schedule(TimestampMixin, AuditMixin, SoftDeleteMixin, OrgScopedMixin, Base):
    """Schedule model for triggering flow runs."""

    __tablename__ = "schedules"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    flow_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("flow_definitions.id", ondelete="SET NULL"), nullable=True
    )
    flow_name: Mapped[str] = mapped_column(String(255), nullable=False)
    flow_definition_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    schedule_type: Mapped[ScheduleType] = mapped_column(
        Enum(
            ScheduleType,
            name="schedule_type",
            values_callable=lambda e: [m.value for m in e],
            create_type=False,
        ),
        nullable=False,
    )
    status: Mapped[ScheduleStatus] = mapped_column(
        Enum(
            ScheduleStatus,
            name="schedule_status",
            values_callable=lambda e: [m.value for m in e],
            create_type=False,
        ),
        default=ScheduleStatus.ACTIVE,
        nullable=False,
    )
    run_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    cron_expression: Mapped[str | None] = mapped_column(String(255), nullable=True)
    interval_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, server_default="UTC")
    related_targets_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, nullable=False
    )
    params_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    # Why the last automated trigger produced no run (a refused run request, a
    # deleted flow). Cleared on the next run this schedule starts, so a
    # populated value always describes the current state rather than an old
    # failure the operator already fixed. A run-limit skip leaves these unset:
    # it is routine and self-clearing, and is reported as a skip instead.
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    # Relationships
    # Never loaded implicitly: these routers run on AsyncSession, where an
    # unloaded lazy attribute raises MissingGreenlet at the access site rather
    # than where the query was built. Callers that need the flow eager-load it
    # (selectinload/joinedload) or query it by id, which is what they all do.
    flow_definition: Mapped["FlowDefinition | None"] = relationship("FlowDefinition", lazy="raise")

    __table_args__ = (
        # Hot path: org-scoped schedule listings (active rows)
        Index("ix_schedules_org_deleted", "org_id", "deleted_at"),
    )


class MaintenanceJob(Base):
    """Durable claim and last-run state for internal maintenance jobs."""

    __tablename__ = "maintenance_jobs"

    name: Mapped[str] = mapped_column(String(100), primary_key=True)
    last_started_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    last_finished_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    last_status: Mapped[MaintenanceJobStatus | None] = mapped_column(
        Enum(
            MaintenanceJobStatus,
            name="maintenancejobstatus",
            values_callable=lambda e: [m.value for m in e],
            create_type=False,
        ),
        nullable=True,
    )
    last_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_scanned: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_affected: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_notes_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    # Set by request_job_run: the next tick runs the job whatever its interval,
    # and claiming that run clears it (migration 077).
    run_requested_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTimeTZ,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    __table_args__ = (
        Index("ix_maintenance_jobs_last_status", "last_status"),
        Index("ix_maintenance_jobs_lease_expires_at", "lease_expires_at"),
    )


class InternalIdempotencyKey(Base):
    """One write a platform service named with an ``Idempotency-Key`` header.

    The first request with a key is processed and its answer kept here (not
    an answer marked ``Cache-Control: no-store``, such as a credential); a
    repeat of the key (a worker's retry after a lost answer, a stop that
    repeats a monitor's end) gets that answer back instead of writing again.
    ``completed_at`` is None while the first request is still processed.
    Old rows are pruned by the ``internal_idempotency_key_pruning`` job. See
    ``apps/api/internal_idempotency.py``.
    """

    __tablename__ = "internal_idempotency_keys"

    # The kind of service that sent the key (``worker``, ``scheduler``): two
    # services never share a key space.
    service: Mapped[str] = mapped_column(String(32), primary_key=True)
    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    method: Mapped[str] = mapped_column(String(10), nullable=False)
    path: Mapped[str] = mapped_column(String(2048), nullable=False)
    response_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_content_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    response_body: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    # The request processing the key: only it may complete or free the row.
    claim_id: Mapped[str] = mapped_column(String(36), default=lambda: str(uuid4()), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    # Renewed while the request is processed; a stale claim may be taken over.
    alive_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    __table_args__ = (Index("ix_internal_idempotency_keys_created_at", "created_at"),)


class WorkerHeartbeat(Base):
    """Liveness + capability registry for Temporal workers.

    Each worker upserts its row on a fixed interval. The shared-worker
    assignment activity reads recent (non-stale) rows to choose a host for a
    run's shared workspace.
    """

    __tablename__ = "worker_heartbeats"

    worker_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    host_task_queue: Mapped[str] = mapped_column(String(255), nullable=False)
    # Capability tokens (e.g. ["containers"]) used to filter eligible workers.
    capabilities_json: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    # Number of runs currently pinned to this worker (advisory load signal).
    assigned_runs: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    # The build the worker runs and the step handlers it carries, as its last
    # heartbeat reported them. NULL: the worker has not said (a worker from
    # before these columns). See apps/api/services/worker_build.py.
    version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    build_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    handlers_json: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (Index("ix_worker_heartbeats_last_seen_at", "last_seen_at"),)


class StepRun(Base):
    """StepRun model representing execution of a single step within a Run.

    Each step from the FlowDefinition gets a StepRun record tracking
    its execution status, attempts, timing, and errors.
    """

    __tablename__ = "step_runs"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Indexed (migration 083): a run's steps are read by this key on the run
    # detail page and for the failed step a run-list summary names.
    run_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id"), nullable=False, index=True
    )
    # Step identification (from FlowDefinition)
    step_id: Mapped[str] = mapped_column(String(100), nullable=False)
    # Unique key for this execution (e.g., "step1_2" for second visit)
    execution_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # The step's free-form key=value tags, snapshotted at creation (migration
    # 053) so editing the flow never rewrites what a past run recorded. The
    # conventional ``phase``/``kind`` keys live in here too: migration 053
    # folded the former enum columns into the map.
    # No server_default here: the test suite builds this schema on SQLite,
    # which cannot parse "'{}'::jsonb" (Device.tags is declared the same way for
    # the same reason). The baseline revision sets the DEFAULT where it belongs.
    tags_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    handler: Mapped[str] = mapped_column(String(255), nullable=False)
    # Execution order (for display ordering)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    # Execution status
    status: Mapped[StepStatus] = mapped_column(
        Enum(StepStatus, values_callable=lambda e: [m.value for m in e], create_type=False),
        default=StepStatus.PENDING,
        nullable=False,
    )
    # Timing
    started_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    # Retry tracking
    attempt: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    # Error info
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Step result summary
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    # Worker host that actually executed this step (stamped by the worker when
    # the execute activity runs). Surfaced in the UI for all steps regardless of
    # execution affinity.
    worker_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Relationships
    run: Mapped["Run"] = relationship("Run", back_populates="step_runs", foreign_keys=[run_id])
    run_events: Mapped[list["RunEvent"]] = relationship(
        "RunEvent", back_populates="step_run", cascade="all, delete-orphan"
    )
    run_artifacts: Mapped[list["RunArtifact"]] = relationship(
        "RunArtifact", back_populates="step_run", cascade="all, delete-orphan"
    )

    # GIN over the tag snapshot (the baseline revision makes it), for containment queries
    # (tags_json @> '{"env": "prod"}'), which a tag filter over run history will use.
    __table_args__ = (Index("ix_step_runs_tags_json", "tags_json", postgresql_using="gin"),)


# The fork and join milestones the run graph colors those nodes from. A run
# holds only a few of them, so the partial index over them stays tiny. Queries
# use RUN_GRAPH_EVENTS_WHERE verbatim: a bound-parameter IN list can leave a
# cached generic plan unable to prove the index predicate.
RUN_GRAPH_EVENT_KINDS: tuple[EventKind, ...] = (
    EventKind.GRAPH_FORK_SPLIT,
    EventKind.GRAPH_JOIN_ARRIVAL,
    EventKind.GRAPH_JOIN_COMPLETE,
)
RUN_GRAPH_EVENTS_WHERE = (
    "kind IN (" + ", ".join(f"'{kind.value}'" for kind in RUN_GRAPH_EVENT_KINDS) + ")"
)


class RunEvent(Base):
    """RunEvent model for events emitted during flow execution.

    Events are tied to runs and step_runs for proper correlation.
    """

    __tablename__ = "run_events"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id"), nullable=False
    )
    step_run_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("step_runs.id"), nullable=True
    )
    # Event details
    ts: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[EventKind] = mapped_column(
        Enum(EventKind, values_callable=lambda e: [m.value for m in e], create_type=False),
        nullable=False,
    )
    step_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # The step's ``phase`` tag at the time, free text (migration 053).
    phase: Mapped[str | None] = mapped_column(String(80), nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    attrs: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Target info for multi-device steps
    target_role: Mapped[str | None] = mapped_column(String(255), nullable=True)
    device_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("devices.id", ondelete="SET NULL"), nullable=True
    )
    provider_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_id: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    # Relationships
    run: Mapped["Run"] = relationship("Run", back_populates="run_events")
    step_run: Mapped["StepRun | None"] = relationship("StepRun", back_populates="run_events")
    device: Mapped["Device | None"] = relationship("Device")

    __table_args__ = (
        Index("ix_run_events_provider_external", "provider_id", "external_id"),
        Index("ix_run_events_run_provider_external", "run_id", "provider_id", "external_id"),
        # Serves both hot paths: per-insert seq assignment (max(seq) per run)
        # and the SSE poll (run_id = ? AND seq > ? ORDER BY seq). Unique:
        # both writers serialize seq allocation under the run row lock, and
        # the SSE cursor depends on seq being unambiguous per run.
        Index("ix_run_events_run_seq", "run_id", "seq", unique=True),
        # Run detail reads every fork/join event of the run on each refresh;
        # without this, finding them scans the run's output lines too.
        Index(
            "ix_run_events_run_graph",
            "run_id",
            "seq",
            # Semgrep FP: the predicate is built from EventKind members only.
            postgresql_where=text(RUN_GRAPH_EVENTS_WHERE),  # nosemgrep: avoid-sqlalchemy-text
        ),
    )


class RunArtifact(Base):
    """RunArtifact model for evidence collected during flow execution.

    Artifacts are tied to runs and step_runs for proper correlation.
    """

    __tablename__ = "run_artifacts"
    __table_args__ = (
        Index("ix_run_artifacts_idempotency_key", "idempotency_key", unique=True),
        # The run detail lists a run's artifacts, and the foreign key is checked by run.
        Index("ix_run_artifacts_run_id", "run_id"),
    )

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id"), nullable=False
    )
    step_run_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("step_runs.id"), nullable=True
    )
    # Artifact details
    step_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # The step's ``phase`` tag at the time, free text (migration 053).
    phase: Mapped[str | None] = mapped_column(String(80), nullable=True)
    kind: Mapped[ArtifactKind] = mapped_column(
        Enum(ArtifactKind, values_callable=lambda e: [m.value for m in e], create_type=False),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    content_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # Binary/downloadable artifact storage (S3 object reference)
    content_object_key: Mapped[str | None] = mapped_column(String(500), nullable=True)
    content_bucket: Mapped[str | None] = mapped_column(String(255), nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Set when the binary content has been purged from object storage while the
    # artifact row is retained for historical display (e.g. on the run detail).
    content_deleted_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    # Target info for multi-device steps
    target_role: Mapped[str | None] = mapped_column(String(255), nullable=True)
    device_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("devices.id", ondelete="SET NULL"), nullable=True
    )

    # Relationships
    run: Mapped["Run"] = relationship("Run", back_populates="run_artifacts")
    step_run: Mapped["StepRun | None"] = relationship("StepRun", back_populates="run_artifacts")
    device: Mapped["Device | None"] = relationship("Device")


class RunSource(Base):
    """One run source: files a run's steps take from a repository, pinned for the run.

    The API resolves every source a flow's steps name when the run starts. A
    Git source (``kind`` "git"): the ref to one commit, that commit's folder to
    a tar archive in the platform object store. A file-repository source
    (``kind`` "file"): a folder or one file, each file pinned by id and SHA-256
    in ``files``, and a tar archive of them when a step copies them into its
    container (``object_key`` "" when steps only take them by download link).
    Every step and every retry of the run then reads the same files, even
    after the branch moves or a file is uploaded again. One row per distinct
    kind, repository, ref and folder; steps that name the same one share it.
    """

    __tablename__ = "run_sources"
    __table_args__ = (
        # Leads with run_id, so it also serves the foreign key and the
        # per-run listing the worker reads.
        UniqueConstraint(
            "run_id", "kind", "repository_name", "ref", "path", name="uq_run_sources_spec"
        ),
        Index("ix_run_sources_git_repository_id", "git_repository_id"),
        Index("ix_run_sources_file_repository_id", "file_repository_id"),
    )

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    # "git" or "file" (a file repository).
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    git_repository_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("git_repositories.id", ondelete="SET NULL"), nullable=True
    )
    file_repository_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("file_repositories.id", ondelete="SET NULL"), nullable=True
    )
    # As the step names it: the repository's name, the ref ("" for the
    # repository's own branch; always "" for a file repository) and the
    # folder ("" for the root) or, for a file repository, one file.
    repository_name: Mapped[str] = mapped_column(String(255), nullable=False)
    ref: Mapped[str] = mapped_column(String(255), nullable=False)
    path: Mapped[str] = mapped_column(String(1024), nullable=False)
    # What the run pinned: the ref fetched and the commit it named ("" for
    # a file repository).
    resolved_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    # A file repository's files as the run pinned them, one
    # {"id", "path", "size_bytes", "sha256"} each, path relative to the
    # source's folder; [] for a Git source.
    files: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)
    # The archive in the object store ("" for a file-repository source that
    # no step copies; size_bytes is then the files' total and sha256 "").
    object_bucket: Mapped[str] = mapped_column(String(255), nullable=False)
    object_key: Mapped[str] = mapped_column(String(500), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    file_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )


# ============================================================
# Connectivity Monitor Models
# ============================================================


class Monitor(Base):
    """Monitor model representing an active connectivity monitor instance.

    Monitors run probes at intervals against resolved targets and
    store samples for time-series analysis.
    """

    __tablename__ = "monitors"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Indexed: a run's monitors are listed by run.
    run_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id"), nullable=False, index=True
    )
    step_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # The step run that started the monitor. A step in a loop starts one
    # monitor per pass under the same step_id/monitor_id; this tells them
    # apart, so one pass's monitor can be stopped from any worker.
    step_run_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("step_runs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # When the newest pause or resume asked for this monitor was scheduled
    # (Temporal server time). A pause or resume older than it no longer
    # applies, so a write a worker could not make at the time cannot later
    # override a newer one.
    control_requested_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    # Monitor identification
    monitor_id: Mapped[str] = mapped_column(String(100), nullable=False)
    check_id: Mapped[MonitorCheckId] = mapped_column(
        Enum(MonitorCheckId, values_callable=lambda e: [m.value for m in e], create_type=False),
        nullable=False,
    )
    # Status tracking
    status: Mapped[MonitorStatus] = mapped_column(
        Enum(MonitorStatus, values_callable=lambda e: [m.value for m in e], create_type=False),
        default=MonitorStatus.PENDING,
        nullable=False,
    )
    # Configuration (stored for audit)
    config_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Resolved targets (snapshot at start)
    resolved_targets_json: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    # Labels for filtering/grouping
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Timing
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    # Stats
    total_ticks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_samples: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # Relationships
    run: Mapped["Run"] = relationship("Run", back_populates="monitors")
    samples: Mapped[list["MonitorSample"]] = relationship(
        "MonitorSample", back_populates="monitor", cascade="all, delete-orphan"
    )


class MonitorSample(Base):
    """MonitorSample model for individual probe results.

    Each sample represents one measurement from one target at one point in time.
    Used for time-series graphs and tables.
    """

    __tablename__ = "monitor_samples"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Monotonic sequence for reliable SSE streaming (auto-generated by DB)
    seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    # Foreign keys
    run_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id"), nullable=False
    )
    monitor_db_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True), ForeignKey("monitors.id"), nullable=False
    )
    # Correlation IDs (denormalized for queries)
    step_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    monitor_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    check_id: Mapped[str] = mapped_column(String(50), nullable=False)
    # Timestamp
    ts: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    # Target identification
    target_instance_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    selector_index: Mapped[int] = mapped_column(Integer, nullable=False)
    selector_type: Mapped[MonitorTargetType] = mapped_column(
        Enum(MonitorTargetType, values_callable=lambda e: [m.value for m in e], create_type=False),
        nullable=False,
    )
    role: Mapped[str | None] = mapped_column(String(100), nullable=True)
    device_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("devices.id", ondelete="SET NULL"), nullable=True, index=True
    )
    address: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    # Result
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    metrics_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    error_kind: Mapped[str | None] = mapped_column(String(50), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Relationships
    run: Mapped["Run"] = relationship("Run", back_populates="monitor_samples")
    monitor: Mapped["Monitor"] = relationship("Monitor", back_populates="samples")
    device: Mapped["Device | None"] = relationship("Device")

    __table_args__ = (
        # One monitor's samples, newest first (the samples endpoint).
        Index("ix_monitor_samples_run_monitor_ts", "run_id", "monitor_id", "ts"),
        # A run's samples after a sequence number, in order (the live stream).
        Index("ix_monitor_samples_run_seq", "run_id", "seq"),
    )


# ============================================================
# Approval Models
# ============================================================


class ApprovalRequest(OrgScopedMixin, Base):
    """ApprovalRequest model for human approval gates in flow execution.

    When a flow step uses the control.approval handler, an approval request
    is created and the workflow pauses until a decision is made.
    """

    __tablename__ = "approval_requests"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    step_run_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("step_runs.id", ondelete="SET NULL"), nullable=True
    )
    # Step identification (from FlowDefinition)
    step_id: Mapped[str] = mapped_column(String(100), nullable=False)
    # Display info for UI
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Lifecycle status
    status: Mapped[ApprovalStatus] = mapped_column(
        Enum(ApprovalStatus, values_callable=lambda e: [m.value for m in e], create_type=False),
        default=ApprovalStatus.PENDING,
        nullable=False,
    )
    # Timestamps
    requested_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    # Decision info
    decided_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decision_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Optional timeout in seconds
    timeout_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Extra metadata as JSONB
    meta_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # What the person is asked: approve/reject ("approval") or pick one of the
    # node's options ("decision"). The options offered are in meta_json.
    kind: Mapped[str] = mapped_column(
        String(20),
        default=ApprovalKind.APPROVAL.value,
        server_default=text("'approval'"),
        nullable=False,
    )
    # The id of the option picked, for a decided decision request
    chosen_option: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # Who decides: a person in Hegemony ("internal") or an external system
    # through an approval provider ("external", see packages/core/approval_providers.py).
    source: Mapped[str] = mapped_column(
        String(16),
        default=ApprovalSource.INTERNAL.value,
        server_default=text("'internal'"),
        nullable=False,
    )
    # The approval provider id of an external request (e.g. "jira")
    external_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The provider's reference to its ticket and a link to it (never secrets)
    external_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # When the worker last checked the provider, and the error it reported (null: none)
    external_checked_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    external_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Relationships
    run: Mapped["Run"] = relationship("Run", back_populates="approval_requests")
    step_run: Mapped["StepRun | None"] = relationship("StepRun")

    # Unique constraint for idempotency
    __table_args__ = (
        # Hot path: org-scoped pending-approvals listings
        Index("ix_approval_requests_org_status", "org_id", "status"),
        # A run's approvals (the run detail, the worker), and the cascade when a run goes.
        Index("ix_approval_requests_run_id", "run_id"),
        CheckConstraint(
            "source IN ('internal', 'external')",
            name="ck_approval_requests_source",
        ),
        # An external request names its provider; an internal one has none.
        CheckConstraint(
            "(source = 'external') = (external_provider IS NOT NULL)",
            name="ck_approval_requests_external_provider",
        ),
    )

    @property
    def options(self) -> list[dict[str, str]]:
        """The options a decision request offers (``[]`` for an approval), as stored at creation."""
        if self.kind != ApprovalKind.DECISION.value:
            return []
        raw = (self.meta_json or {}).get("options")
        if not isinstance(raw, list):
            return []
        return [
            {"id": str(o["id"]), "label": str(o.get("label") or o["id"])}
            for o in raw
            if isinstance(o, dict) and o.get("id")
        ]


# ============================================================
# Authentication & RBAC Models (Keycloak Integration)
# ============================================================


class User(Base):
    """User model for storing local user profile and org memberships.

    Keycloak is the source of truth for authentication (identity, password, MFA).
    This model stores:
    - Local user profile synced from Keycloak on first login
    - Organization memberships and role bindings
    - Audit fields (created_at, last_login)

    The `sub` field is the Keycloak subject ID (unique, immutable).
    """

    __tablename__ = "users"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Keycloak subject ID (from `sub` claim) - immutable unique identifier
    sub: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    # Username (from `preferred_username` claim)
    username: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    # Email (from `email` claim)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Display name
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Account status
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    # Relationships
    org_memberships: Mapped[list["OrgMembership"]] = relationship(
        "OrgMembership", back_populates="user", cascade="all, delete-orphan"
    )


class Organization(Base):
    """Organization model for multi-tenancy.

    Organizations are the top-level tenant boundary.
    Users can belong to multiple organizations with different roles.
    Resources (devices, flows, runs) belong to organizations.
    """

    __tablename__ = "organizations"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Unique slug for URL-friendly identification
    slug: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    # Display name
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Description
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Status
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Designated shared org: while active, its resources are readable
    # (read-only) from every other organization. At most one org may carry
    # the flag (partial unique index, migration 031); changing it is a
    # platform-admin operation.
    is_shared: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    # Settings/metadata as JSONB
    settings_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)

    __table_args__ = (
        Index(
            "ix_organizations_single_shared",
            "is_shared",
            unique=True,
            postgresql_where=text("is_shared"),
            sqlite_where=text("is_shared"),
        ),
    )

    # Relationships
    memberships: Mapped[list["OrgMembership"]] = relationship(
        "OrgMembership", back_populates="organization", cascade="all, delete-orphan"
    )


class OrgMembership(Base):
    """Organization membership linking users to organizations with roles.

    Implements the "role binding per org" pattern:
    - User can have different roles in different organizations
    - Roles are coarse (admin, editor, operator, approver, auditor, viewer)
    - Fine-grained permissions are derived from role + resource ownership
    """

    __tablename__ = "org_memberships"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # User FK
    user_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # Organization FK
    org_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    # Role within this organization
    # Roles: admin, editor, operator, approver, auditor, viewer
    role: Mapped[str] = mapped_column(String(50), nullable=False, default="viewer")
    # How the membership was granted: "manual" (via the API/UI) or "idp"
    # (derived from an identity-provider group claim). IdP sync only ever
    # reconciles "idp" rows, so manual grants are never clobbered.
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="manual")
    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    # Relationships
    user: Mapped["User"] = relationship("User", back_populates="org_memberships")
    organization: Mapped["Organization"] = relationship(
        "Organization", back_populates="memberships"
    )

    # Unique constraint: one membership per user per org
    __table_args__ = (UniqueConstraint("user_id", "org_id", name="uq_org_memberships_user_org"),)


class OrgIdpMapping(Base):
    """Maps an identity-provider group/claim value to an org membership role.

    On login (when ``HEGEMONY_ORG_IDP_SYNC`` is on) a user's group claim is
    reconciled against these rows: each active mapping whose ``value`` appears
    in the caller's groups grants an ``idp``-sourced membership in ``org_id``
    with ``role``. Managed by platform/org admins; the app DB stays the source
    of truth while the IdP drives membership.

    Platform-global (not ``OrgScopedMixin``): like ``org_memberships``, the
    ``org_id`` here is a *reference* to the target org, not a tenant stamp —
    platform admins manage these across orgs from the platform-scoped ``/orgs``
    surface, so it must not be auto-filtered by the active-org session net.
    """

    __tablename__ = "org_idp_mappings"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Target organization this mapping grants membership in.
    org_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    # Token claim this mapping keys off (default the Keycloak 'groups' claim).
    claim: Mapped[str] = mapped_column(String(100), nullable=False, default="groups")
    # The claim value to match — e.g. a Keycloak group path "/orgs/acme" or an
    # Azure AD group object id.
    value: Mapped[str] = mapped_column(String(255), nullable=False)
    # Org membership role granted when the value matches.
    role: Mapped[str] = mapped_column(String(50), nullable=False, default="viewer")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    organization: Mapped["Organization"] = relationship("Organization")

    __table_args__ = (
        # A given claim value maps into a given org at most once.
        UniqueConstraint("claim", "value", "org_id", name="uq_org_idp_mappings_claim_value_org"),
        Index("ix_org_idp_mappings_value", "value"),
    )


class AuditLog(Base):
    """Append-only journal of who changed what.

    One row per state change: the actor and how they authenticated, the
    object, the action and outcome from the audit vocabulary
    (:mod:`packages.core.enums`), redacted before/after snapshots with a
    field-level diff in ``details_json``, and the client address. Rows are
    written by :func:`apps.api.audit.emit_audit_log` in the same transaction
    as the change they describe. See ``docs/development/audit-logging.md``.
    """

    __tablename__ = "audit_logs"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Organization the event belongs to; NULL for platform-level events
    # (permission overrides, PAT management, ...). Deliberately no foreign
    # key: a journal keeps naming an organization after it is deleted.
    org_id: Mapped[UUIDType | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Timestamp
    ts: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    # Event type, "<namespace>.<event>" (e.g., "entity.updated", "run.started")
    event_type: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    # Actor (user sub, "pat:<id>", or "system:<kind>") and how they authenticated
    actor_sub: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    actor_username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    actor_auth_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Target resource and its display name at the time of the event
    resource_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    resource_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    resource_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Action performed (AuditAction value)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    # Outcome (AuditOutcome value; closed set, enforced by ck_audit_logs_outcome)
    outcome: Mapped[str] = mapped_column(String(50), nullable=False)
    # Additional details as JSONB
    details_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Client info
    client_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Whether members of org_id may read the entry; only platform admins read
    # one marked false. Every entry is written true, and the audit log reads
    # the flag (apps/api/routers/audit_log.py).
    org_visible: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    # Position in the journal: 1, 2, 3, ... with no gaps, in the order entries
    # committed. NULL until the sequencer numbers the entry, after its
    # transaction commits (apps/api/services/audit_sequence.py). The database
    # lets this one column be set once; the row stays append-only otherwise.
    seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        # The export cursor, and the guarantee that no two entries share a number
        Index("ix_audit_logs_seq", "seq", unique=True),
        # What the sequencer numbers next, oldest first
        Index("ix_audit_logs_unsequenced", "ts", "id", postgresql_where=text("seq IS NULL")),
        # Hot path: org-scoped audit views ordered by recency
        Index("ix_audit_logs_org_ts", "org_id", "ts"),
        # Default listing and the retention cutoff scan
        Index("ix_audit_logs_ts_id", "ts", "id"),
        # One resource's history
        Index("ix_audit_logs_resource_history", "resource_type", "resource_id", "ts"),
        # Action facet and filter
        Index("ix_audit_logs_action_ts", "action", "ts"),
        # "What went wrong" views; success rows are the overwhelming majority
        Index(
            "ix_audit_logs_outcome_ts",
            "outcome",
            "ts",
            postgresql_where=text("outcome <> 'success'"),
        ),
        CheckConstraint(
            "outcome IN (" + ", ".join(f"'{member.value}'" for member in AuditOutcome) + ")",
            name="ck_audit_logs_outcome",
        ),
    )


class AuditLogSequence(Base):
    """The highest ``seq`` the sequencer has given, kept apart from the entries.

    One row (``id`` 1). Retention may delete the entries with the highest
    numbers; deriving the next number from what remains would give out a
    number a reader has already passed. The sequencer locks this row, reads
    it, numbers entries after it and stores the new highest in the same
    transaction (``apps/api/services/audit_sequence.py``).
    """

    __tablename__ = "audit_log_sequence"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_seq: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )

    __table_args__ = (CheckConstraint("id = 1", name="ck_audit_log_sequence_single_row"),)


class AuditSink(Base):
    """A platform-wide destination the audit log is streamed to.

    The dispatcher (``apps/api/services/audit_stream``) sends every numbered
    entry after ``delivered_seq`` to the sink, in ``seq`` order, at least once.
    ``sink_type`` names a type a ``hegemony.audit_sinks`` plugin registered,
    a transport or a preset over one. ``config`` holds the type's settings;
    credentials in it are secret references only, never values.

    ``delivered_seq`` is the checkpoint: every entry numbered up to it reached
    the sink. Retention keeps entries an enabled sink has not received yet, up
    to ``HEGEMONY_AUDIT_STREAM_MAX_HOLD_DAYS``. The status columns record how the
    last attempt went (``AuditSinkStatus``) and when the next one is due.
    ``revision`` counts administrator changes; the dispatcher's updates are
    conditional on it.
    """

    __tablename__ = "audit_sinks"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    sink_type: Mapped[str] = mapped_column(String(100), nullable=False)
    # One of hegemony_audit_sink_sdk.EventFormat; the platform serialises events in it
    event_format: Mapped[str] = mapped_column(String(32), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    delivered_seq: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=AuditSinkStatus.HEALTHY.value,
        server_default=AuditSinkStatus.HEALTHY.value,
    )
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # Raised by every administrator change. The dispatcher records an outcome only
    # for the revision it sent with, so a send started before a fix cannot undo it.
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    last_delivered_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    __table_args__ = (
        Index("ix_audit_sinks_name", "name", unique=True),
        CheckConstraint(
            "status IN (" + ", ".join(f"'{member.value}'" for member in AuditSinkStatus) + ")",
            name="ck_audit_sinks_status",
        ),
        CheckConstraint("delivered_seq >= 0", name="ck_audit_sinks_delivered_seq"),
    )


class AuditStreamLease(Base):
    """Which API instance runs the audit stream dispatcher (one row, ``id`` 1).

    Every instance runs the loop; only the holder of an unexpired lease sends.
    The holder renews it each pass. When it stops, another instance takes the
    lease over once ``expires_at`` has passed.
    """

    __tablename__ = "audit_stream_lease"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    holder: Mapped[str | None] = mapped_column(String(255), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    __table_args__ = (CheckConstraint("id = 1", name="ck_audit_stream_lease_single_row"),)


# ============================================================
# Configuration Exchange Models
# ============================================================


class ConfigExchangeLock(Base):
    """Persistent layout ownership for Configuration Exchange."""

    __tablename__ = "config_exchange_locks"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    git_repo_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("git_repositories.id", ondelete="CASCADE"),
        nullable=False,
    )
    branch: Mapped[str] = mapped_column(String(255), nullable=False)
    base_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    owner_kind: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "owner_kind IN ('PLATFORM_PROFILE', 'FLOW')",
            name="ck_config_exchange_locks_owner_kind",
        ),
        Index("ix_config_exchange_locks_git_repo_id", "git_repo_id"),
        Index("ix_config_exchange_locks_git_repo_branch", "git_repo_id", "branch"),
        UniqueConstraint("owner_kind", "owner_id", name="uq_config_exchange_locks_owner"),
        UniqueConstraint(
            "git_repo_id",
            "branch",
            "base_path",
            name="uq_config_exchange_locks_path",
        ),
    )


class ConfigExchangeRun(Base):
    """Audit row for Configuration Exchange requests (SINGLE_YAML and synchronous plan/apply)."""

    __tablename__ = "config_exchange_runs"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Organization the exchange operated on; NULL for legacy/platform rows.
    org_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    operation: Mapped[str] = mapped_column(String(32), nullable=False)
    layout: Mapped[str] = mapped_column(String(32), nullable=False)
    transport: Mapped[str] = mapped_column(String(32), nullable=False)
    actor: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    counts_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "operation IN ('import', 'export', 'plan', 'apply')",
            name="ck_config_exchange_runs_operation",
        ),
        CheckConstraint(
            "status IN ('success', 'failed', 'noop')",
            name="ck_config_exchange_runs_status",
        ),
        Index("ix_config_exchange_runs_started_at", text("started_at DESC")),
        Index("ix_config_exchange_runs_correlation_id", "correlation_id"),
        # Keyset pagination for the operations projection (techspec §10); the baseline makes it.
        Index("ix_config_exchange_runs_started_at_id", text("started_at DESC"), "id"),
        Index("ix_config_exchange_runs_op_started_at", "operation", text("started_at DESC")),
    )


class ConfigExchangeImportPlan(Base):
    """Persisted two-step plan for SINGLE_YAML Configuration Exchange applies."""

    __tablename__ = "config_exchange_import_plans"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Organization the plan applies to; NULL for legacy/platform rows.
    org_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    actor_user_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    actor_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    scope: Mapped[str] = mapped_column(String(32), nullable=False)
    layout: Mapped[str] = mapped_column(String(32), nullable=False)
    transport: Mapped[str] = mapped_column(String(32), nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    content_bytes: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    content_object_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    summary_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    diffs_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    correlation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTimeTZ, nullable=False)
    consumed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    invalidated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    invalidated_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "actor_kind IN ('user', 'service')",
            name="ck_config_exchange_import_plans_actor_kind",
        ),
        CheckConstraint(
            "layout IN ('single_yaml', 'exploded_platform', 'flow_yaml')",
            name="ck_config_exchange_import_plans_layout",
        ),
        CheckConstraint(
            "transport IN ('upload', 'inline')",
            name="ck_config_exchange_import_plans_transport",
        ),
        CheckConstraint(
            "(content_bytes IS NOT NULL) OR (content_object_key IS NOT NULL)",
            name="ck_config_exchange_import_plans_content_present",
        ),
        Index("ix_config_exchange_import_plans_expires_at", "expires_at"),
        Index(
            "ix_config_exchange_import_plans_actor_created",
            "actor_user_id",
            text("created_at DESC"),
        ),
    )


# ============================================================
# File Repository Models (File Catalog)
# ============================================================


class FileRepository(ConnectionTestMixin, OrgScopedMixin, Base):
    """FileRepository model for S3-compatible object storage.

    Stores connection info for S3 buckets. An empty ``config`` keeps the
    repository on the deployment's ``HEGEMONY_S3_*`` credentials; per-repo
    credentials are stored as secret template refs inside ``config`` (never
    plaintext) and resolved at use time in the owning org's namespace.
    """

    __tablename__ = "file_repositories"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Repository names are unique per organization (see __table_args__)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(50), nullable=False, default="s3")
    endpoint_url: Mapped[str] = mapped_column(String(500), nullable=False)
    bucket: Mapped[str] = mapped_column(String(255), nullable=False)
    prefix: Mapped[str] = mapped_column(String(255), nullable=False, default="files")
    # Kind-specific connection settings validated by the storage-kind registry
    # (services/storage): credential template refs, region, external URL, ….
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Provisioned and reconciled from HEGEMONY_S3_* env settings by the
    # platform (startup bootstrap / per-org provisioning); connection fields
    # of managed rows are locked against API edits and re-applied on boot.
    managed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Stamped by successful test-connection calls and the boot probe; state,
    # never reconciled from the environment.
    last_connected_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    # Relationships
    stored_files: Mapped[list["StoredFile"]] = relationship(
        "StoredFile", back_populates="file_repository", cascade="all, delete-orphan"
    )
    folders: Mapped[list["FileRepositoryFolder"]] = relationship(
        "FileRepositoryFolder", back_populates="file_repository", cascade="all, delete-orphan"
    )

    __table_args__ = (
        # Repository names are unique per organization
        UniqueConstraint("org_id", "name", name="uq_file_repositories_org_name"),
        # At most one default repository per organization (partial unique
        # index, migration 041); the default flag is flipped only via the
        # set-default endpoint and the provisioning paths.
        Index(
            "uq_file_repositories_org_default",
            "org_id",
            unique=True,
            postgresql_where=text("is_default"),
            sqlite_where=text("is_default"),
        ),
    )


class FileRepositoryFolder(OrgScopedMixin, Base):
    """Logical folder entries for file repository organization.

    Folder structure is metadata-level only and does not imply object storage key moves.
    """

    __tablename__ = "file_repository_folders"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    file_repository_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("file_repositories.id", ondelete="CASCADE"),
        nullable=False,
    )
    path: Mapped[str] = mapped_column(String(500), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTimeTZ, nullable=True, onupdate=lambda: datetime.now(UTC)
    )

    file_repository: Mapped["FileRepository"] = relationship(
        "FileRepository", back_populates="folders"
    )

    __table_args__ = (
        UniqueConstraint(
            "file_repository_id",
            "path",
            name="uq_file_repository_folders_repo_path",
        ),
    )


class RegistryCredential(OrgScopedMixin, Base):
    """Login for an external container registry, owned by one organization.

    ``host`` is the registry as it appears in image references (``ghcr.io``,
    ``registry.example.com:5000``; ``docker.io`` for Docker Hub). The password
    is stored only as a secret template reference (``{{ secret('…') }}``),
    never as a value: the worker resolves it in the owning organization's
    namespace when it prepares a container step's Docker configuration.
    """

    __tablename__ = "registry_credentials"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    host: Mapped[str] = mapped_column(String(253), nullable=False)
    username: Mapped[str] = mapped_column(String(255), nullable=False)
    password_ref: Mapped[str] = mapped_column(String(1024), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Stamped by successful test-connection calls; state, never configuration.
    last_connected_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    __table_args__ = (
        # One login per registry host per organization: Docker picks the
        # credential by host, so a second row for the same host could never
        # be used.
        UniqueConstraint("org_id", "host", name="uq_registry_credentials_org_host"),
    )


class SshHostKey(OrgScopedMixin, Base):
    """An SSH host key one organization trusts for one host and port.

    The worker checks the key a device or jump host presents against these
    rows before it logs in (``apps.worker.host_key_trust``). A ``learned`` row
    is the key a host presented the first time a step of the organization
    connected to it (trust on first use); a ``pinned`` row was added by an
    admin. A host may have several keys (one per key type). ``public_key`` is
    the OpenSSH form without a comment (``ssh-ed25519 AAAA…``) and
    ``fingerprint`` its SHA-256 fingerprint as OpenSSH prints it.

    Kept apart from ``devices.access_config``, which the inventory provider
    owns and rewrites on every sync: trust is the platform's own state, and it
    also covers jump hosts, which are not devices.
    """

    __tablename__ = "ssh_host_keys"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    host: Mapped[str] = mapped_column(String(253), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    key_type: Mapped[str] = mapped_column(String(64), nullable=False)
    public_key: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(100), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The run whose step learned the key. No foreign key: run history is
    # pruned, the trust it established is not.
    learned_run_id: Mapped[UUIDType | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )

    __table_args__ = (
        UniqueConstraint(
            "org_id", "host", "port", "fingerprint", name="uq_ssh_host_keys_org_host_port_key"
        ),
        CheckConstraint(
            "source IN ('learned', 'pinned', 'accepted')", name="ck_ssh_host_keys_source"
        ),
        CheckConstraint("port BETWEEN 1 AND 65535", name="ck_ssh_host_keys_port"),
    )


class SshHostKeyRefusal(OrgScopedMixin, Base):
    """The last key a host was refused for, so a member can accept it.

    A step that refuses a host whose key does not match reports the key the
    host presented (``apps.worker.host_key_trust``). One row per host and
    port holds the latest such key. A member who knows the host's key changed
    on purpose accepts it from the run: the row's key then replaces the host's
    trusted keys (an ``accepted`` :class:`SshHostKey`). The key comes from the
    host, never from the member, so accepting cannot introduce another key.
    """

    __tablename__ = "ssh_host_key_refusals"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    host: Mapped[str] = mapped_column(String(253), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    key_type: Mapped[str] = mapped_column(String(64), nullable=False)
    public_key: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(100), nullable=False)
    # The run and step that were refused. No foreign key: run history is
    # pruned, and the key stays acceptable without it.
    run_id: Mapped[UUIDType | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    step_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    refused_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("org_id", "host", "port", name="uq_ssh_host_key_refusals_org_host_port"),
        CheckConstraint("port BETWEEN 1 AND 65535", name="ck_ssh_host_key_refusals_port"),
    )


class SshHostKeyExemption(OrgScopedMixin, Base):
    """A host whose SSH key may change without its steps being refused.

    For hosts that are rebuilt often, such as a lab. A step connecting to an
    exempt host accepts whatever key it presents, stores it in place of the
    host's earlier keys, and says so on the run's Events tab. Removing the
    exemption checks the host against the key stored last. An admin sets it,
    in any mode but ``off``, which checks nothing anyway.
    """

    __tablename__ = "ssh_host_key_exemptions"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    host: Mapped[str] = mapped_column(String(253), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("org_id", "host", "port", name="uq_ssh_host_key_exemptions_org_host_port"),
        CheckConstraint("port BETWEEN 1 AND 65535", name="ck_ssh_host_key_exemptions_port"),
    )


class TrustedCa(OrgScopedMixin, Base):
    """A CA certificate one organization trusts for TLS, beyond the system store.

    For private CAs (a lab's PKI, a company CA). Every step of the
    organization's runs that verifies TLS trusts the worker's system store
    plus these certificates; a step's own CA bundle replaces both. The list
    applied is the run organization's own, also for a flow shared with it:
    two organizations' lists are never combined.

    One certificate per row, public data and not a secret. ``subject``,
    ``fingerprint_sha256`` (64 lower-case hex digits, of the DER) and the
    validity dates are derived from ``pem`` when the row is created.
    """

    __tablename__ = "trusted_cas"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    pem: Mapped[str] = mapped_column(Text, nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    not_before: Mapped[datetime] = mapped_column(DateTimeTZ, nullable=False)
    not_after: Mapped[datetime] = mapped_column(DateTimeTZ, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    __table_args__ = (
        # The same certificate twice would trust nothing more.
        UniqueConstraint("org_id", "fingerprint_sha256", name="uq_trusted_cas_org_fingerprint"),
    )


class StoredFile(OrgScopedMixin, Base):
    """StoredFile model for files stored in a file repository.

    Stores metadata for files in S3 object storage.
    Actual file content is in object storage, referenced by object_key.
    """

    __tablename__ = "stored_files"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    file_repository_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("file_repositories.id", ondelete="CASCADE"),
        nullable=False,
    )
    type: Mapped[str] = mapped_column(String(50), nullable=False, default="file")
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    sha512: Mapped[str | None] = mapped_column(String(128), nullable=True)
    md5: Mapped[str | None] = mapped_column(String(32), nullable=True)
    object_key: Mapped[str] = mapped_column(String(500), nullable=False)
    source: Mapped[str] = mapped_column(String(50), nullable=False, default="upload")
    source_url: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    # The logical folder the file is listed under: a normalized path without
    # surrounding slashes, "" for the repository root.
    folder_path: Mapped[str] = mapped_column(
        String(500), nullable=False, default="", server_default=text("''")
    )
    # Operator-owned data, edited field by field (PATCH /files/{file_id}):
    # ``tags`` is a flat key=value map for grouping and filtering, as on
    # devices; ``attributes`` holds any other JSON facts about the file.
    tags: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    attributes: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    # Relationships
    file_repository: Mapped["FileRepository"] = relationship(
        "FileRepository", back_populates="stored_files"
    )

    # Constraints
    __table_args__ = (
        UniqueConstraint(
            "file_repository_id",
            "object_key",
            name="uq_stored_files_file_repository_object_key",
        ),
        Index("ix_stored_files_repository_folder", "file_repository_id", "folder_path"),
        Index("ix_stored_files_tags_gin", "tags", postgresql_using="gin"),
    )


class FileUpload(Base):
    """A resumable upload into a file repository that is not finished yet.

    The browser sends the file in chunks (``/file-repositories/{id}/uploads``,
    the tus protocol). Each chunk becomes one part of an S3 multipart upload
    at ``staging_key``; when the last one arrives the object is hashed, stored
    under its usual key and recorded as a ``StoredFile`` (``stored_file_id``).
    A row whose ``expires_at`` has passed is discarded, with its parts, by the
    ``file_upload_expiry`` maintenance job. The org comes from the repository.
    """

    __tablename__ = "file_uploads"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    file_repository_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("file_repositories.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # What the stored file will be: as for a one-request upload.
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_type: Mapped[str] = mapped_column(String(50), nullable=False, default="file")
    content_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    folder_path: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    tags: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    attributes: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    # Upload-Length and Upload-Offset in the tus protocol.
    length: Mapped[int] = mapped_column(BigInteger, nullable=False)
    received: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    staging_key: Mapped[str] = mapped_column(String(500), nullable=False)
    multipart_upload_id: Mapped[str] = mapped_column(String(1024), nullable=False)
    # The parts sent so far, in order: [{"number": n, "etag": e, "size": s}].
    parts: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)
    stored_file_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("stored_files.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTimeTZ, nullable=False, index=True)


# ============================================================
# Git Repository Model
# ============================================================


class GitRepository(TimestampMixin, AuditMixin, SoftDeleteMixin, OrgScopedMixin, Base):
    """Represents a configured Git repository for flows or other assets.

    Stores connection metadata and soft-delete/audit fields.
    """

    __tablename__ = "git_repositories"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    url: Mapped[str] = mapped_column(String(1024), nullable=False)
    branch: Mapped[str] = mapped_column(
        String(255), nullable=False, default=DEFAULT_GIT_REPOSITORY_BRANCH
    )
    auth_secret_ref: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    ssh_key_secret_ref: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    sync_stale_seconds: Mapped[int] = mapped_column(
        Integer, default=DEFAULT_GIT_REPOSITORY_SYNC_STALE_SECONDS, nullable=False
    )
    # Per-repository opt-out of the SSRF guard (http:// + private-address remotes).
    # Set from the UI with an explicit warning; secure by default.
    allow_insecure_url: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_connected_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    # Audit + timestamps are provided by mixins (created_at/updated_at/deleted_at etc.)

    # Table args: partial unique index on (org_id, name) when not deleted
    __table_args__ = (
        Index(
            "ix_git_repositories_org_name_unique",
            "org_id",
            "name",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )


class GitSyncHistory(Base):
    """Audit trail and async-push queue for git sync operations."""

    __tablename__ = "git_sync_history"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    git_repo_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("git_repositories.id", ondelete="CASCADE"),
        nullable=False,
    )
    flow_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("flow_definitions.id", ondelete="SET NULL"),
        nullable=True,
    )
    operation: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    requested_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    trigger_source: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    git_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    git_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    base_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    remote_head_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    result_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    changes_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    __table_args__ = (
        Index("ix_git_sync_history_repo_id_started_at", "git_repo_id", text("started_at DESC")),
        Index("ix_git_sync_history_flow_id_started_at", "flow_id", text("started_at DESC")),
        Index("ix_git_sync_history_status_next_retry_at", "status", "next_retry_at"),
        # Keyset pagination for the operations projection (techspec §10); the baseline makes it.
        Index("ix_git_sync_history_started_at_id", text("started_at DESC"), "id"),
    )


# ============================================================
# Platform Sync Models
# ============================================================


class PlatformSyncProfile(TimestampMixin, AuditMixin, SoftDeleteMixin, OrgScopedMixin, Base):
    """Profile that exports the platform's configuration into a Git repository.

    Export is the only direction: Git never applies configuration back to the
    platform. Configuration enters through Configuration Exchange imports.
    """

    __tablename__ = "platform_sync_profiles"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    git_repo_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("git_repositories.id", ondelete="RESTRICT"),
        nullable=False,
    )
    branch: Mapped[str] = mapped_column(String(255), nullable=False)
    base_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=DEFAULT_PLATFORM_SYNC_PROFILE_ENABLED, nullable=False
    )
    schedule_enabled: Mapped[bool] = mapped_column(
        Boolean, default=DEFAULT_PLATFORM_SYNC_PROFILE_SCHEDULE_ENABLED, nullable=False
    )
    schedule_interval_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    included_families: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    excluded_families: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    last_export_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    last_bundle_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_run_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "platform_sync_runs.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_platform_sync_profiles_last_run_id",
        ),
        nullable=True,
    )
    last_run_status: Mapped[PlatformSyncRunStatus | None] = mapped_column(
        Enum(
            PlatformSyncRunStatus,
            name="platformsyncrunstatus",
            create_type=False,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=True,
    )
    last_run_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    git_repo: Mapped["GitRepository"] = relationship("GitRepository", lazy="noload")
    runs: Mapped[list["PlatformSyncRun"]] = relationship(
        "PlatformSyncRun",
        back_populates="profile",
        foreign_keys="PlatformSyncRun.profile_id",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        Index(
            "ix_platform_sync_profiles_name_unique",
            "org_id",
            text("lower(name)"),
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "ix_platform_sync_profiles_repo_branch_path_unique",
            "org_id",
            "git_repo_id",
            "branch",
            "base_path",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "ix_platform_sync_profiles_due",
            "enabled",
            "schedule_enabled",
            "schedule_interval_seconds",
            "deleted_at",
        ),
        CheckConstraint(
            "(schedule_enabled = false) OR (schedule_interval_seconds IS NOT NULL AND schedule_interval_seconds >= 60)",
            name="ck_platform_sync_profiles_schedule_interval",
        ),
    )


class PlatformSyncRun(Base):
    """Immutable record for a platform sync operation attempt."""

    __tablename__ = "platform_sync_runs"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    profile_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("platform_sync_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )
    git_repo_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("git_repositories.id", ondelete="RESTRICT"),
        nullable=False,
    )
    operation: Mapped[PlatformSyncOperation] = mapped_column(
        Enum(
            PlatformSyncOperation,
            name="platformsyncoperation",
            create_type=False,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
    )
    trigger_source: Mapped[PlatformSyncTriggerSource] = mapped_column(
        Enum(
            PlatformSyncTriggerSource,
            name="platformsynctriggersource",
            create_type=False,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
        default=PlatformSyncTriggerSource.MANUAL,
    )
    actor_user_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    requested_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[PlatformSyncRunStatus] = mapped_column(
        Enum(
            PlatformSyncRunStatus,
            name="platformsyncrunstatus",
            create_type=False,
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
        default=PlatformSyncRunStatus.RUNNING,
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTimeTZ,
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    git_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    git_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    source_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    result_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    counts: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    summary_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    profile: Mapped["PlatformSyncProfile"] = relationship(
        "PlatformSyncProfile",
        back_populates="runs",
        foreign_keys=[profile_id],
    )

    __table_args__ = (
        Index("ix_platform_sync_runs_profile_started_at", "profile_id", text("started_at DESC")),
        Index("ix_platform_sync_runs_status_started_at", "status", text("started_at DESC")),
        # Keyset pagination for the operations projection (techspec §10); the baseline makes it.
        Index("ix_platform_sync_runs_started_at_id", text("started_at DESC"), "id"),
    )


# ============================================================
# Notification Models
# ============================================================


class NotificationDestination(OrgScopedMixin, Base):
    """NotificationDestination model for configuring notification targets.

    Destinations define where notifications are sent (Email, Shoutrrr,
    Outgoing Webhook). Config is stored as JSONB with provider-specific fields.

    Sensitive fields use placeholder syntax:
    - {{ env('VAR_NAME') }} - reads from environment variable
    - {{ file('FILENAME') }} - reads from Docker secrets directory

    Email config:
      - to: list[str] (required)
      - cc: list[str] (optional)
      - from: str (optional, overrides default)
            - smtp_*_ref: secret references for SMTP overrides (optional)

    Shoutrrr config:
      - url_secret: secret reference ({{ env('VAR') }}, {{ file('NAME') }}, or {{ secret('vault://path/key') }}) containing the Shoutrrr URL
      - title: str (optional)

    Outgoing Webhook config:
      - url: HTTP(S) endpoint URL (required)
      - method: POST or PUT (default: POST)
      - headers: dict of extra headers (optional)
      - payload_template: custom body template (optional)
      - timeout_seconds: request timeout (default: 30)
      - auth_type: none | bearer | basic | custom_header
      - auth_token_ref / auth_password_ref / auth_header_value_ref: secret refs
      - signing: object (optional)
            - secret_ref: HMAC signing secret ref (optional)
      - verify_tls: bool (default: true)
      - custom_ca_bundle: PEM text (optional)
      - retry_count / retry_backoff_seconds: retry config
    """

    __tablename__ = "notification_destinations"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Destination names are unique per organization (see __table_args__)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    type: Mapped[str] = mapped_column(
        String(50), nullable=False
    )  # Stored as str, cast to enum in schema
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=DEFAULT_NOTIFICATION_DESTINATION_ENABLED, nullable=False
    )
    config_json: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    # Relationships
    subscriptions: Mapped[list["FlowNotificationSubscription"]] = relationship(
        "FlowNotificationSubscription",
        back_populates="destination",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        # Destination names are unique per organization among active rows only, so
        # a soft-deleted name can be reused (the create/update/restore dup-checks
        # already filter deleted_at IS NULL). Matches the sibling org-scoped
        # soft-deletable models' partial unique index.
        Index(
            "ix_notification_destinations_org_name_unique",
            "org_id",
            "name",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )


class FlowNotificationSubscription(OrgScopedMixin, Base):
    """FlowNotificationSubscription binds a destination to a flow event.

    Each subscription triggers notifications for a specific event on a flow.
    """

    __tablename__ = "flow_notification_subscriptions"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    flow_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("flow_definitions.id", ondelete="CASCADE"),
        nullable=False,
    )
    destination_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("notification_destinations.id", ondelete="CASCADE"),
        nullable=False,
    )
    event: Mapped[str] = mapped_column(String(100), nullable=False)  # NotificationEvent value
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=DEFAULT_FLOW_NOTIFICATION_SUBSCRIPTION_ENABLED, nullable=False
    )
    filters_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, nullable=False
    )  # Future
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )

    # Relationships
    flow: Mapped["FlowDefinition"] = relationship("FlowDefinition")
    destination: Mapped["NotificationDestination"] = relationship(
        "NotificationDestination", back_populates="subscriptions"
    )

    # Indexes and constraints
    __table_args__ = (
        UniqueConstraint(
            "org_id",
            "flow_id",
            "destination_id",
            "event",
            name="uq_flow_notification_subscriptions_org_flow_dest_event",
        ),
        Index("ix_flow_notification_subscriptions_flow_event", "flow_id", "event"),
    )


# ============================================================
# Webhook Models
# ============================================================


class WebhookEndpoint(TimestampMixin, AuditMixin, SoftDeleteMixin, OrgScopedMixin, Base):
    """WebhookEndpoint model for inbound webhook trigger configuration.

    Each endpoint has a unique path_token used in the public trigger URL:
    POST /hooks/{path_token}

    Supports HMAC-SHA256 signed requests with replay protection.
    """

    __tablename__ = "webhook_endpoints"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=DEFAULT_WEBHOOK_ENABLED, nullable=False)
    path_token: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    secret_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("secrets.id", ondelete="SET NULL"), nullable=True
    )
    auth_mode: Mapped[WebhookAuthMode] = mapped_column(
        Enum(
            WebhookAuthMode,
            name="webhook_auth_mode",
            values_callable=lambda e: [m.value for m in e],
            create_type=False,
        ),
        default=DEFAULT_WEBHOOK_AUTH_MODE,
        nullable=False,
    )
    replay_window_seconds: Mapped[int] = mapped_column(
        Integer, default=DEFAULT_WEBHOOK_REPLAY_WINDOW_SECONDS, nullable=False
    )
    rate_limit_per_minute: Mapped[int] = mapped_column(
        Integer, default=DEFAULT_WEBHOOK_RATE_LIMIT_PER_MINUTE, nullable=False
    )
    flow_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    flow_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("flow_definitions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    allowed_source_ips_json: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    payload_mapping_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, nullable=False
    )
    last_triggered_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    # Relationships
    secret: Mapped["Secret | None"] = relationship("Secret")
    # Never loaded implicitly: these routers run on AsyncSession, where an
    # unloaded lazy attribute raises MissingGreenlet at the access site rather
    # than where the query was built. Callers that need the flow eager-load it
    # (selectinload/joinedload) or query it by id, which is what they all do.
    flow: Mapped["FlowDefinition | None"] = relationship("FlowDefinition", lazy="raise")
    deliveries: Mapped[list["WebhookDelivery"]] = relationship(
        "WebhookDelivery", back_populates="webhook_endpoint", cascade="all, delete-orphan"
    )


class WebhookDelivery(Base):
    """Immutable journal of inbound webhook deliveries.

    Records every incoming webhook request with signature validation result,
    idempotency key, and outcome. Used for supportability, replay safety,
    and auditability.
    """

    __tablename__ = "webhook_deliveries"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    webhook_endpoint_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("webhook_endpoints.id", ondelete="CASCADE"),
        nullable=False,
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    signature_valid: Mapped[bool] = mapped_column(Boolean, nullable=False)
    source_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    request_body_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    response_status: Mapped[int] = mapped_column(Integer, nullable=False)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    run_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    processing_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )

    # Relationships
    webhook_endpoint: Mapped["WebhookEndpoint"] = relationship(
        "WebhookEndpoint", back_populates="deliveries"
    )

    # Indexes and constraints
    # NOTE: uq_webhook_deliveries_endpoint_idempotency intentionally includes
    # idempotency_key even though it is nullable. In PostgreSQL, NULL values are
    # distinct for UniqueConstraint, so multiple rows with idempotency_key=NULL
    # are allowed by design (requests without idempotency key are not deduped).
    __table_args__: tuple[UniqueConstraint, Index, Index] = (
        UniqueConstraint(
            "webhook_endpoint_id",
            "idempotency_key",
            name="uq_webhook_deliveries_endpoint_idempotency",
        ),
        Index("ix_webhook_deliveries_endpoint_id", "webhook_endpoint_id"),
        Index("ix_webhook_deliveries_created_at", "created_at"),
    )


class PermissionOverride(Base):
    """PermissionOverride stores explicit allow/deny policy overrides for specific
    HTTP method + path combinations used by the Admin Permissions Editor.

    This model intentionally does not use AuditMixin; it stores a human-readable
    `updated_by` field instead of a subject ID.
    """

    __tablename__ = "permission_overrides"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    method: Mapped[str] = mapped_column(String(10), nullable=False)
    path: Mapped[str] = mapped_column(String(500), nullable=False)
    policy: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    # Human-readable updater (e.g., username or display name). Intentionally not
    # using AuditMixin which would store the subject ID.
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    __table_args__ = (
        UniqueConstraint("method", "path", name="uq_permission_overrides_method_path"),
    )


class PermissionActionOverride(Base):
    """PermissionActionOverride reallocates one RBAC action (``resource:verb``,
    see ``apps/api/auth/actions.yaml``) to a different policy. Every route of
    that action follows; a route-level PermissionOverride still wins for its
    own method + path.

    Like PermissionOverride this model intentionally does not use AuditMixin;
    it stores a human-readable `updated_by` field instead of a subject ID.
    """

    __tablename__ = "permission_action_overrides"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    action: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    policy: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)


class PermissionStepUpOverride(Base):
    """PermissionStepUpOverride sets whether one RBAC action asks for step-up
    authentication (a recent sign-in), in place of what ``actions.yaml``
    declares for it.

    ``required=True`` asks on every route of the action that changes
    something (any method but GET and HEAD), plus the routes the registry
    marks; ``required=False`` asks on none. No row leaves the registry's
    marks in force. See ``apps/api/auth/permissions.py``.

    Like PermissionActionOverride this model does not use AuditMixin; it
    stores a human-readable ``updated_by`` and the change itself is audited.
    """

    __tablename__ = "permission_step_up_overrides"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    action: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)


class PlatformExtension(Base):
    """Whether an installed extension is enabled, platform-wide.

    One row per extension a platform admin has switched (the id is the
    extension's, see ``packages.core.extensions``); no row means disabled. The
    row stays when the extension's package is uninstalled, so reinstalling it
    brings back the admin's last choice. Like PermissionActionOverride it
    stores a human-readable ``updated_by`` rather than using AuditMixin; the
    switch itself is audited.
    """

    __tablename__ = "platform_extensions"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)


class PlatformSettingOverride(Base):
    """A platform setting a platform admin changed under Settings -> Platform Configuration.

    One row per setting (the key is the ``Settings`` field name, see
    ``packages.core.settings_catalog``); no row means the value comes from the
    environment or the built-in default. A stored value wins over the
    environment variable. Only settings the catalog marks editable are ever
    stored, and never a secret. Like PlatformExtension it stores a
    human-readable ``updated_by``; the change itself is audited.
    """

    __tablename__ = "platform_setting_overrides"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)


class PersonalAccessToken(Base):
    """Long-lived Personal Access Token (PAT) for API authentication.

    PATs let humans and scripts authenticate to the API as a specific username
    with a chosen set of role scopes. The plaintext token is shown to the
    creator exactly once and never persisted — only a salted HMAC-SHA-256
    digest is stored. Tokens are revocable and optionally time-limited.
    """

    __tablename__ = "personal_access_tokens"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    # Optional org binding: when set, requests authenticated with this token
    # are locked to that organization; NULL = platform PAT (platform admins
    # only), where X-Org-Id selects the active org per request.
    org_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    # Free-text owner username (no Keycloak user lookup in v1). Tokens are
    # bound to a username string, not a Keycloak sub.
    user_username: Mapped[str] = mapped_column(String(255), nullable=False)
    # Human-friendly name (e.g., "Postman dev", "CI bot").
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # HMAC-SHA-256 digest of the plaintext token (bytea, 32 bytes).
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True)
    # First ~12 characters of the plaintext (e.g., "hgm_pat_8KaQ"). Safe to
    # display in lists for visual identification of revoked/leaked tokens.
    display_prefix: Mapped[str] = mapped_column(String(32), nullable=False)
    # Granted scopes (role-equivalents): admin, editor, operator, approver, auditor, viewer.
    scopes: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, server_default=func.now()
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    # Admin who issued this token (audit provenance).
    issued_by_username: Mapped[str] = mapped_column(String(255), nullable=False)

    __table_args__ = (
        Index(
            "ix_personal_access_tokens_user_username_revoked_at",
            "user_username",
            "revoked_at",
        ),
    )


# ============================================================
# Terraform / OpenTofu state (managed state backend)
# ============================================================


class TfState(TimestampMixin, AuditMixin, OrgScopedMixin, Base):
    """One named Terraform/OpenTofu state, served over the tools' HTTP backend.

    The state itself lives in ``tf_state_versions`` (encrypted); this row
    carries the name, what the latest version says about itself, and the
    current lock. A lock taken by a run step names that run, so the lock is
    released when the run ends, whatever happened to the container.
    """

    __tablename__ = "tf_states"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    # Number of the latest version (0 = no state stored yet).
    latest_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # From the latest state document; NULL when the client encrypted it
    # (OpenTofu state encryption), which leaves them unreadable here.
    lineage: Mapped[str | None] = mapped_column(String(64), nullable=True)
    serial: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    client_encrypted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # Current lock: the lock info document the tool sent, and who holds it.
    lock_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    lock_info: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    locked_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    locked_by_run_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # The run token a run step took the lock with: the lock is that token's, so
    # a retried attempt of the same step (a new token) neither writes under it
    # nor releases it. No foreign key: expired tokens are cleaned up, and a
    # lock whose token is gone has lost its holder.
    locked_by_token_id: Mapped[UUIDType | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # A run holding the state from its plan until its apply (a tf.plan step's
    # "Hold the state until apply"): only that run's steps may lock or write it
    # meanwhile. Released when the run applies, has nothing to apply or ends, or
    # on a force unlock.
    held_by_run_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    held_by_step_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    held_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    __table_args__ = (UniqueConstraint("org_id", "name", name="uq_tf_states_org_name"),)


class TfStateVersion(Base):
    """One stored version of a state: compressed, encrypted, with its wrapped data key.

    Writes made under one lock (an apply persists the state every few
    seconds) update a single version, so the history has one entry per
    operation rather than one per write.
    """

    __tablename__ = "tf_state_versions"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    state_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tf_states.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    serial: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    lineage: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # SHA-256 and size of the plaintext state.
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    wrapped_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    # Which key wrapped ``wrapped_key``: ``transit:<backend id>:<key>`` or ``local:<fingerprint>``.
    key_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    # The lock this version was written under (writes under one lock coalesce).
    lock_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # run | user | rollback | import
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    run_id: Mapped[UUIDType | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    step_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, default=lambda: datetime.now(UTC), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)

    __table_args__ = (
        UniqueConstraint("state_id", "version", name="uq_tf_state_versions_state_version"),
    )


class TfStateEvent(Base):
    """One thing that happened to a managed state's lock or hold.

    ``kind`` holds a ``TfStateEventKind`` value: ``locked``, ``unlocked`` (by a
    caller, forced or not), ``released`` (by the platform: the step's container
    is gone, the run ended, or a dead step's lock was taken over) or ``refused``
    (a lock, unlock, write or read the state turned down). ``operation`` holds
    a ``TfStateEventOperation`` value, what the entry is about or what was
    asked for: ``lock``, ``hold``, ``unlock``, ``write`` or ``read``. This is
    the state's own activity, shown to everyone who may
    view the state, where the audit log is admin-only. A child row of the
    state: it goes with it, and is never written for a state that does not
    exist. The newest ``HEGEMONY_TF_STATE_KEEP_EVENTS`` rows per state are kept.
    """

    __tablename__ = "tf_state_events"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    state_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tf_states.id", ondelete="CASCADE"), nullable=False
    )
    ts: Mapped[datetime] = mapped_column(
        DateTimeTZ, default=lambda: datetime.now(UTC), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    # The tool's own operation name from the lock document ("OperationTypeApply").
    tool_operation: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Who acted: ``run:<id>/<step>`` or a username; None for the platform itself.
    actor: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # No foreign key to runs: a row written inside a state's transaction would
    # take a share lock on the run, the reverse of the order in which a run's
    # end releases the state, and the two would deadlock. A deleted run leaves
    # its id behind, as the audit log does.
    run_id: Mapped[UUIDType | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    step_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    lock_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    forced: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # A refusal's HTTP status and reason, and who held the state at the time.
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    holder: Mapped[str | None] = mapped_column(String(255), nullable=True)
    holder_run_id: Mapped[UUIDType | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Refusals of the same kind by the same caller that were counted, not
    # recorded, before this entry (the refusal window).
    suppressed_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)

    __table_args__ = (
        Index("ix_tf_state_events_state_ts", "state_id", "ts"),
        Index("ix_tf_state_events_run_id", "run_id"),
    )


class RunAccessToken(Base):
    """Short-lived token a run step uses to reach one platform resource.

    Minted when the worker asks for a step's access (a ``tf.*`` step's managed
    state, a container step's registry pulls) and revoked when the step ends;
    a run's end shortens it to the run-end grace (``services/run_tokens``).
    Only an HMAC digest is stored, like personal access tokens. The token acts
    for the run's organization and is limited to ``scope`` (e.g.
    ``tf_state:network-core``, ``registry:step:<org slug>``).
    """

    __tablename__ = "run_access_tokens"

    id: Mapped[UUIDType] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUIDType] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    step_id: Mapped[str] = mapped_column(String(100), nullable=False)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True)
    display_prefix: Mapped[str] = mapped_column(String(32), nullable=False)
    scope: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTimeTZ, nullable=False, default=lambda: datetime.now(UTC), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTimeTZ, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTimeTZ, nullable=True)
    # A lock this token takes also holds the resource for the run until it
    # applies (used by managed state's "hold the state until apply").
    hold_until_apply: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )


# ============================================================
# Connection tests
# ============================================================

#: The columns a connection test's outcome depends on.
CONNECTION_TEST_INPUTS: dict[type[SecretBackend] | type[FileRepository], tuple[str, ...]] = {
    SecretBackend: ("type", "scheme", "config", "enabled"),
    FileRepository: ("kind", "endpoint_url", "bucket", "prefix", "config"),
}


@event.listens_for(SecretBackend, "before_update")
@event.listens_for(FileRepository, "before_update")
def _forget_outdated_connection_test(
    _mapper: Any, _connection: Any, target: SecretBackend | FileRepository
) -> None:
    """Drop the last test outcome when what it tested changes.

    An event, so that every writer is covered: the settings API, bundle imports
    and the reconciliation of managed rows from the environment.
    """
    attributes = inspect(target).attrs
    if any(attributes[name].history.has_changes() for name in CONNECTION_TEST_INPUTS[type(target)]):
        for name in ("last_tested_at", "last_test_ok", "last_test_error"):
            setattr(target, name, None)
            # Written even when it was loaded as NULL: a test of the old settings
            # may have been kept since, and an unchanged column is left out.
            flag_modified(target, name)
