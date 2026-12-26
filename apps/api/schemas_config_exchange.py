# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Pydantic schemas for Configuration Exchange.

This module is the single source of truth for:
- CX façade request/response models
- Single-YAML import/export envelope + payload models
- Import preview/apply summary models
"""

from __future__ import annotations

import re
from datetime import datetime
from functools import lru_cache
from types import GenericAlias
from typing import Any, Literal, cast
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationInfo,
    create_model,
    field_validator,
    model_validator,
)

from packages.core.defaults import (
    DEFAULT_DEVICE_MGMT_PORT,
    DEFAULT_DEVICE_PLATFORM,
    DEFAULT_FLOW_NOTIFICATION_SUBSCRIPTION_ENABLED,
    DEFAULT_GIT_REPOSITORY_BRANCH,
    DEFAULT_GIT_REPOSITORY_SYNC_STALE_SECONDS,
    DEFAULT_NOTIFICATION_DESTINATION_ENABLED,
    DEFAULT_PLATFORM_SYNC_PROFILE_ENABLED,
    DEFAULT_PLATFORM_SYNC_PROFILE_SCHEDULE_ENABLED,
    DEFAULT_SCHEDULE_ENABLED,
    DEFAULT_SCHEDULE_TIMEZONE,
    DEFAULT_WEBHOOK_AUTH_MODE,
    DEFAULT_WEBHOOK_ENABLED,
    DEFAULT_WEBHOOK_RATE_LIMIT_PER_MINUTE,
    DEFAULT_WEBHOOK_REPLAY_WINDOW_SECONDS,
)
from packages.core.enums import (
    ConfigExchangeActorKind,
    ConfigExchangeLayout,
    ConfigExchangeOperation,
    ConfigExchangePlanStatus,
    ConfigExchangeScope,
    ConfigExchangeTransport,
    NotificationEvent,
    PlatformSyncResourceFamily,
    ScheduleType,
    SyncMode,
    WebhookAuthMode,
)
from packages.core.flow_definition import graph_size_error
from packages.core.settings import current_setting_name

from .device_attributes import DeviceAttributes
from .schemas import (
    ORG_SLUG_PATTERN,
    OrgRole,
    PermissionPolicyName,
    SecretRef,
    normalize_registry_host,
    reject_invalid_gnmi,
    reject_invalid_winrm,
    reject_non_boolean_legacy_ssh,
    reject_reserved_org_slug,
    validate_git_secret_ref,
    validate_registry_password_ref,
)
from .schemas_platform_sync import (
    PLATFORM_SYNC_MIN_SCHEDULE_INTERVAL_SECONDS,
    _validate_and_normalize_base_path,
    drop_legacy_mode_keys,
)

# Version 3 exports use definition.form. Version 2 imports remain supported
# and their interface_graph key is normalized at the flow input boundary.
CURRENT_SCHEMA_VERSION = 3
SUPPORTED_SCHEMA_VERSIONS = {2, 3}


class StrictBaseModel(BaseModel):
    """Base for bundle schemas, rejecting unknown keys.

    Bundles are written by hand, so a misspelled key must fail the import
    rather than being silently dropped.
    """

    model_config = ConfigDict(extra="forbid")


class SiteBundle(StrictBaseModel):
    """A site in an exchange bundle; ``parent`` names another site."""

    name: str = Field(..., min_length=1, max_length=255, description="Unique site name")
    description: str | None = Field(None, description="Optional description")
    location: str | None = Field(None, description="Optional location string")
    tags: dict[str, Any] | None = Field(None, description="Optional key-value tags")
    parent: str | None = Field(
        None,
        description='Full path of the parent site, e.g. "Global/Europe"; omit for root sites',
    )


class DeviceBundle(StrictBaseModel):
    """A device in an exchange bundle; ``site`` names a site."""

    attributes: DeviceAttributes = Field(
        default_factory=dict,
        description="Typed local inventory facts; up to 256 KiB of JSON and 12 nested levels",
    )
    mgmt_ips: list[str] = Field(
        default_factory=list, description="Additional management addresses used by monitoring"
    )
    name: str = Field(..., min_length=1, max_length=255, description="Unique device name")
    hostname: str | None = Field(None, description="DNS hostname")
    mgmt_host: str = Field(..., min_length=1, description="Management IP address or host")
    mgmt_port: int = Field(
        DEFAULT_DEVICE_MGMT_PORT, ge=1, le=65535, description="SSH port. Defaults to 22."
    )
    site: str | None = Field(None, description="Full path of the site the device belongs to")
    access_config: dict[str, Any] | None = Field(
        None,
        description=(
            "Access settings per protocol (e.g. ssh, enable), with credentials as "
            "*_ref template strings, never raw values"
        ),
    )
    platform: str = Field(
        DEFAULT_DEVICE_PLATFORM,
        min_length=1,
        max_length=100,
        description="Device platform. Defaults to ios-xe.",
    )
    tags: dict[str, Any] | None = Field(None, description="Optional key-value tags")

    @field_validator("platform", mode="before")
    @classmethod
    def normalize_platform(cls, value: object) -> object:
        """Map ``None`` to :data:`DEFAULT_DEVICE_PLATFORM` and strip string values."""
        if value is None:
            return DEFAULT_DEVICE_PLATFORM
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("access_config")
    @classmethod
    def legacy_ssh_flags_are_booleans(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        """An imported legacy SSH opt-in is ``true`` or ``false``, never text.

        Imported ``winrm`` and ``gnmi`` sections pass the same checks as ones
        saved through the device API.
        """
        reject_non_boolean_legacy_ssh(value, "access_config")
        reject_invalid_gnmi(value, "access_config")
        return reject_invalid_winrm(value, "access_config")


class EmbeddedNotificationSubscription(StrictBaseModel):
    """A notification subscription written inline in its flow's entry."""

    destination: str = Field(..., description="Name of the destination to notify")
    event: NotificationEvent = Field(
        ..., description="Event that triggers the notification (e.g. run.failed)"
    )
    enabled: bool = Field(
        DEFAULT_FLOW_NOTIFICATION_SUBSCRIPTION_ENABLED,
        description="Whether the subscription is active. Defaults to true.",
    )
    filters_json: dict[str, Any] | None = Field(None, description="Optional event filters")


class FlowBundle(StrictBaseModel):
    """A flow in an exchange bundle, with its graph definition and any Git link."""

    name: str = Field(..., min_length=1, max_length=255, description="Unique flow name")
    description: str | None = Field(None, description="Optional description")
    tags: dict[str, Any] | None = Field(None, description="Optional key-value tags")
    pinned: bool | None = Field(
        None, description="Pin the flow to the top of the flow list for the organization"
    )
    manual_runs_enabled: bool | None = Field(
        None,
        description=(
            "Set false to make the flow automation-only: only a schedule, a webhook or "
            "another flow's Run Flow step may start it, never a person by hand. Absent "
            "means manual runs are allowed."
        ),
    )
    definition: dict[str, Any] = Field(..., description="Flow graph definition (nodes and edges)")
    git_repository: str | None = Field(
        None,
        description=(
            "Name of a git_repositories entry; naming one puts the flow under version control"
        ),
    )
    git_path: str | None = Field(None, description="Path of the flow file within the repository")
    git_branch: str | None = Field(None, description="Git branch the flow syncs with")
    sync_mode: SyncMode | None = Field(
        None,
        description="Git sync mode: synced, readonly (also uneditable in the UI), or detached",
    )
    auto_commit: bool | None = Field(None, description="Push each commit of the flow automatically")
    notifications: list[EmbeddedNotificationSubscription] | None = Field(
        None,
        description=(
            "Notification subscriptions written inline; equivalent to entries in "
            "the flow_subscriptions section"
        ),
    )

    @field_validator("definition")
    @classmethod
    def _graph_within_size_limits(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Refuse a definition whose graph has more nodes or edges than allowed.

        Accepts both layouts the importer reads: a nested ``graph`` or nodes
        and edges at the top level of the definition.
        """
        graph = value.get("graph")
        error = graph_size_error(graph if isinstance(graph, dict) else value)
        if error:
            raise ValueError(error)
        return value


class NotificationDestinationBundle(StrictBaseModel):
    """A notification destination in an exchange bundle.

    ``type`` is validated against the live notification registry on import
    rather than a closed enum, so plugin-supplied preset types round-trip.
    """

    name: str = Field(..., min_length=1, max_length=255, description="Unique destination name")
    # Base transports (email/shoutrrr/outgoing_webhook) plus any plugin-supplied
    # preset destination type (e.g. discord, slack, teams_power_automate). The
    # value is validated against the live notification registry on import so the
    # closed base enum no longer blocks preset destinations from round-tripping.
    type: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description=(
            "A base transport (email, shoutrrr, outgoing_webhook) or any installed "
            "preset destination type (e.g. discord, slack)"
        ),
    )
    enabled: bool = Field(
        DEFAULT_NOTIFICATION_DESTINATION_ENABLED,
        description="Whether the destination is active. Defaults to true.",
    )
    config_json: dict[str, Any] = Field(..., description="Type-specific configuration")


class FlowNotificationSubscriptionBundle(StrictBaseModel):
    """A flow-to-destination notification subscription written as a top-level entry."""

    flow: str = Field(..., description="Name of the flow whose events are watched")
    destination: str = Field(..., description="Name of the destination to notify")
    event: NotificationEvent = Field(
        ..., description="Event that triggers the notification (e.g. run.failed)"
    )
    enabled: bool = Field(
        DEFAULT_FLOW_NOTIFICATION_SUBSCRIPTION_ENABLED,
        description="Whether the subscription is active. Defaults to true.",
    )
    filters_json: dict[str, Any] | None = Field(None, description="Optional event filters")


class VariableBundle(StrictBaseModel):
    """A global variable in an exchange bundle."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*$",
        description="Variable name (letters, digits, underscore)",
    )
    value: Any = Field(
        ..., description="Variable value; supports string, int, bool, float, list, and dict"
    )
    description: str | None = Field(None, description="Optional description")


class DeviceTargetRef(StrictBaseModel):
    """A device named portably: device names are unique only within one inventory."""

    inventory: str | None = Field(
        None,
        pattern=r"\S",
        description="The inventory provider's name; leave it out for a local device",
    )
    name: str = Field(..., pattern=r"\S", description="The device's name in that inventory")


class ScheduleBundle(StrictBaseModel):
    """A schedule in an exchange bundle; ``flow`` names the flow it triggers."""

    name: str = Field(..., min_length=1, max_length=255, description="Unique schedule name")
    flow: str = Field(..., description="Name of the flow to run")
    schedule_type: ScheduleType = Field(..., description="one_time or recurring")
    run_at: datetime | None = Field(None, description="Run time; required for one_time schedules")
    cron_expression: str | None = Field(None, description="Cron expression for recurring schedules")
    interval_seconds: int | None = Field(
        None, ge=60, description="Alternative to cron for recurring schedules (minimum 60)"
    )
    timezone: str = Field(
        DEFAULT_SCHEDULE_TIMEZONE, max_length=64, description="IANA timezone. Defaults to UTC."
    )
    related_targets: dict[str, list[DeviceTargetRef | str]] | None = Field(
        None,
        description=(
            "Device targets per flow role, each as {inventory, name}; a bare device name "
            "from an older bundle is read when only one device has it"
        ),
    )
    params: dict[str, Any] | None = Field(None, description="Optional run parameters")
    enabled: bool = Field(DEFAULT_SCHEDULE_ENABLED, description="Whether the schedule is active")


class WebhookEndpointBundle(StrictBaseModel):
    """A webhook endpoint in an exchange bundle.

    Authentication material travels as a ``secret_ref`` — the name of a secret
    in the bundle or on the instance — exactly like a git repository's
    ``auth_secret_ref``; the secret's value is never part of this format. The
    path token is instance-derived and is not exported: an endpoint imported
    for the first time is assigned one, and later imports keep it, so the
    endpoint's URL survives updates.
    """

    name: str = Field(..., min_length=1, max_length=255, description="Unique endpoint name")
    description: str | None = Field(None, description="Optional description")
    flow: str = Field(..., min_length=1, description="Name of the flow the endpoint triggers")
    secret_ref: str | None = Field(
        None,
        max_length=255,
        description=(
            "Name of the secret (unique within the organization) holding the HMAC "
            "signing key or bearer token; its own backend and folder apply. The "
            "endpoint reads the first of the keys value, secret, hmac, hmac_key, "
            "token, key found there, or the only key when there is just one. Every "
            "auth mode needs one before the endpoint can accept a delivery."
        ),
    )
    auth_mode: WebhookAuthMode = Field(
        DEFAULT_WEBHOOK_AUTH_MODE,
        description=(
            "hmac_sha256 (Hegemony's signature over the timestamp and body), hmac_sha512 "
            "(NetBox's X-Hook-Signature over the body) or bearer"
        ),
    )
    replay_window_seconds: int = Field(
        DEFAULT_WEBHOOK_REPLAY_WINDOW_SECONDS,
        ge=0,
        le=3600,
        description="Replay window in seconds (0 disables replay protection)",
    )
    rate_limit_per_minute: int = Field(
        DEFAULT_WEBHOOK_RATE_LIMIT_PER_MINUTE,
        ge=1,
        le=1000,
        description="Maximum accepted requests per minute",
    )
    flow_version: int | None = Field(
        None, ge=1, description="Pin to one committed flow version; omit to use the latest"
    )
    allowed_source_ips: list[str] | None = Field(
        None, description="Optional source allowlist (CIDR or plain address)"
    )
    payload_mapping: dict[str, Any] | None = Field(
        None, description="Optional map from request payload to flow parameters"
    )
    enabled: bool = Field(DEFAULT_WEBHOOK_ENABLED, description="Whether the endpoint is active")

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_flows_list(cls, data: Any) -> Any:
        """Accept the pre-single-flow ``flows:`` list with exactly one entry.

        Webhook endpoints target exactly one flow; older bundles carried a
        ``flows`` list. A single-entry list maps onto ``flow``; a multi-entry
        list is rejected with guidance instead of silently dropping targets.
        """
        if isinstance(data, dict) and "flows" in data and "flow" not in data:
            data = dict(data)
            legacy_flows = data.pop("flows")
            if not isinstance(legacy_flows, list) or not legacy_flows:
                raise ValueError(
                    f"webhook '{data.get('name', '?')}': 'flows' must be a non-empty list"
                )
            if len(legacy_flows) > 1:
                raise ValueError(
                    f"webhook '{data.get('name', '?')}': multi-flow webhooks are no longer "
                    "supported; split into one endpoint per flow, or point the endpoint at "
                    "a parent flow with flow.run child steps"
                )
            data["flow"] = legacy_flows[0]
        return data


class FlowAttachmentBundle(StrictBaseModel):
    """A file attached to a flow, with its contents carried inline."""

    flow: str = Field(..., description="Name of the flow the file is attached to")
    filename: str = Field(
        ..., min_length=1, max_length=512, description="Filename (path-like values accepted)"
    )
    content: str = Field(..., description="File content (text)")
    git_repository: str | None = Field(
        None, description="Repository holding the file when the flow is Git-linked"
    )
    git_file_path: str | None = Field(
        None, description="Path of the file within the repository when the flow is Git-linked"
    )


class GitRepositoryBundle(StrictBaseModel):
    """A Git repository in an exchange bundle.

    Credentials travel as secret references, never as values.
    """

    name: str = Field(..., min_length=1, max_length=255, description="Unique repository name")
    url: str = Field(..., max_length=1024, description="Clone URL")
    branch: str = Field(
        DEFAULT_GIT_REPOSITORY_BRANCH,
        max_length=255,
        description="Default branch. Defaults to main.",
    )
    auth_secret_ref: SecretRef | None = Field(None, description="HTTPS auth token secret reference")
    ssh_key_secret_ref: SecretRef | None = Field(
        None, description="SSH key secret reference (mutually exclusive with auth_secret_ref)"
    )
    sync_stale_seconds: int = Field(
        DEFAULT_GIT_REPOSITORY_SYNC_STALE_SECONDS,
        ge=0,
        description="Cache stale threshold. Defaults to 300; 0 means always sync.",
    )
    allow_insecure_url: bool = Field(
        False,
        description=(
            "Opt-in for http:// or private-network remotes; disables the SSRF guard "
            "for this repository only"
        ),
    )

    @field_validator("auth_secret_ref", "ssh_key_secret_ref")
    @classmethod
    def validate_secret_refs(cls, v: str | None, info: ValidationInfo) -> str | None:
        """Refuse anything but a ``{{ secret('…') }}`` reference, as the API does."""
        return validate_git_secret_ref(v, str(info.field_name))


class InventoryProviderConfigBundle(StrictBaseModel):
    """Single-YAML payload for an :class:`InventoryProviderConfig` row.

    Provider ``config`` values use ``*_ref`` template strings (env / vault
    refs), never raw secrets, so the dict is exported verbatim. Note that
    the ``git`` provider stores ``git_repo_id`` as a UUID; that UUID is not
    portable across instances and must be remapped on import.

    ``provider_type`` is an open set validated against the live inventory
    provider registry on import, not a closed enum, so plugin-supplied provider
    types round-trip. Every provider type except the core-managed ``local`` one
    ships as an out-of-tree wheel, so a closed set here both blocked new plugins
    and made whether a bundle parses depend on which wheels a given instance
    happens to have installed -- including on export, where an unregistered type
    raised ValidationError instead of a routed error.
    """

    name: str = Field(
        ...,
        min_length=1,
        max_length=100,
        pattern=r"^[a-z0-9][a-z0-9_-]*$",
        description="Unique provider slug (lowercase letters, digits, hyphen, underscore)",
    )
    # Open set: any registered provider type, built-in or plugin-supplied. The
    # constraints mirror InventoryProviderConfigCreate in apps/api/schemas.py and the
    # String(50) column; registry membership is enforced on import by
    # InventoryProviderConfigAdapter._is_importable_provider_type, which also rejects
    # the core-managed "local" provider.
    provider_type: str = Field(
        ...,
        min_length=1,
        max_length=50,
        pattern=r"^[a-z0-9][a-z0-9_-]*$",
        description=(
            "Registered inventory provider type from an installed provider plugin "
            "(e.g. netbox, git); validated against the live provider "
            "registry on import"
        ),
    )
    enabled: bool = Field(True, description="Whether the provider is active")
    description: str | None = Field(None, description="Optional description")
    config: dict[str, Any] = Field(
        default_factory=dict,
        description="Provider settings, with secrets as *_ref template strings, never raw values",
    )
    sync_interval_seconds: int = Field(
        1800,
        ge=0,
        description=(
            "Automatic sync interval in seconds; 0 means manual sync only. Carried so a "
            "manual-only or custom-interval provider stays that way after import"
        ),
    )
    delta_sync_enabled: bool = Field(False, description="Enable incremental inventory sync")
    full_reconcile_interval_seconds: int = Field(
        86400,
        ge=0,
        le=86400 * 7,
        description="Maximum interval between full inventory reconciliations; 0 means every sync",
    )
    step_sync_enabled: bool = Field(
        False,
        description="Let a flow step (inventory.sync) start a sync of this provider",
    )
    object_types: list[str] | None = Field(
        None,
        description=(
            "Object types beyond devices and sites the provider syncs (e.g. ip_prefix, "
            "vlan); null means every type the provider serves. Validated against the "
            "installed plugin on import"
        ),
    )


_SECRET_KEY_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*$")


def _check_secret_key_name(key: str) -> None:
    if not _SECRET_KEY_PATTERN.match(key):
        raise ValueError(
            f"Key '{key}' is invalid. Keys must start with a letter and contain only "
            "letters, numbers, and underscores."
        )


class SecretBundle(StrictBaseModel):
    """Single-YAML payload for a secret: where it lives and which keys it holds.

    Exports carry the location and the key names, never the values. An import
    may add ``values`` to write them to the backend; ``keys`` alone creates
    the listed keys with empty values when the backend does not have them yet,
    so an operator fills them in afterwards.
    """

    name: str = Field(..., min_length=1, max_length=255, description="Unique secret name")
    description: str | None = Field(None, description="Optional description")
    backend_ref: str | None = Field(
        None,
        description="Tag of the secret backend to write to; omit to use the default backend",
    )
    backend_scheme: str | None = Field(
        None,
        description=(
            "Backend URI scheme, selecting a backend together with backend_name for "
            "bundles written before backends had tags; backend_ref wins if both appear"
        ),
    )
    backend_name: str | None = Field(
        None,
        description=(
            "Backend name, selecting a backend together with backend_scheme for "
            "bundles written before backends had tags; backend_ref wins if both appear"
        ),
    )
    folder: str | None = Field(
        None,
        # Matches Secret.folder, so every stored folder exports.
        max_length=1000,
        description="Backend path/folder. Defaults to orgs/<org>/secrets/<slug-name>.",
    )
    claimed: bool = Field(
        False,
        description=(
            "The secret registers data that already existed in the backend, so deleting "
            "it later removes only the Hegemony entry, not the backend data"
        ),
    )
    keys: list[str] | None = Field(
        None,
        description=(
            "Key names the secret holds. Exported without values; on import, keys the "
            "backend lacks are created empty"
        ),
    )
    values: dict[str, str] | None = Field(
        None,
        description="Secret key-value pairs to write to the backend on import. Never exported.",
    )

    @field_validator("keys")
    @classmethod
    def validate_keys(cls, value: list[str] | None) -> list[str] | None:
        """Refuse empty key names.

        Unlike ``values``, no naming pattern applies: these are the names a
        backend already holds, and a claimed secret keeps whatever names its
        backend uses (``api-key``, ``client.secret``).
        """
        for key in value or []:
            if not key.strip():
                raise ValueError("Key names cannot be empty.")
        return value

    @field_validator("values")
    @classmethod
    def validate_values(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        """Validate secret keys and values consistently with the public Secrets API."""
        if value is None:
            return value
        if not value:
            raise ValueError("values must hold at least one key; omit it to write no values")
        for key, secret_value in value.items():
            _check_secret_key_name(key)
            if not secret_value:
                raise ValueError(f"Value for key '{key}' cannot be empty.")
        return value


# Former name, from when the section was import-only.
SecretImportBundle = SecretBundle


class SecretBackendBundle(StrictBaseModel):
    """Single-YAML payload for a :class:`SecretBackend` row.

    ``config`` holds backend connection settings expressed with ``*_ref``
    template strings (env / vault refs), never raw secret values, so it is
    exported verbatim.
    """

    tag: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="Unique identifier referenced by secrets' backend_ref",
    )
    scheme: str | None = Field(
        None, description='URI scheme secret references use (e.g. "vault://...")'
    )
    name: str | None = Field(None, description="Display name")
    type: str | None = Field(None, description="Backend type from the secret-backend registry")
    schema_type: str | None = Field(None, description="Type-specific schema variant")
    is_default: bool = Field(
        False, description="At most one entry; used when a secret names no backend"
    )
    enabled: bool = Field(True, description="Whether the backend is active")
    read_only: bool = Field(False, description="Blocks writes, for a backend you only read from")
    description: str | None = Field(None, description="Optional description")
    config: dict[str, Any] | None = Field(
        None,
        description=(
            "Backend connection settings, with secrets as *_ref template strings, never raw values"
        ),
    )


class FileRepositoryBundleFile(StrictBaseModel):
    """Metadata-only catalog entry for an object in the repository's bucket.

    An export writes one per stored file when asked to include the file
    catalog. An import claims the object: it lists it in the repository
    without copying anything, once it has checked that the object is in the
    bucket, under the repository's prefix, at the size given here. The bytes
    themselves move at the storage level (the same bucket, or a copy of it).
    """

    filename: str = Field(
        ..., min_length=1, max_length=255, description="Display name shown in the file browser"
    )
    object_key: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Key of the existing object within the repository's bucket",
    )
    sha256: str = Field(
        ..., pattern=r"^[0-9a-f]{64}$", description="Hex SHA-256 digest of the object's contents"
    )
    size_bytes: int = Field(..., ge=0, description="Object size in bytes")
    type: str = Field(
        "file", min_length=1, max_length=50, description='Catalog entry type. Defaults to "file".'
    )
    folder_path: str | None = Field(
        None, max_length=500, description="Optional folder the entry appears under"
    )
    content_type: str | None = Field(None, max_length=100, description="Optional MIME type")
    md5: str | None = Field(
        None, pattern=r"^[0-9a-f]{32}$", description="Optional hex MD5 digest of the contents"
    )
    sha512: str | None = Field(
        None,
        pattern=r"^[0-9a-f]{128}$",
        description="Optional hex SHA-512 digest of the contents",
    )
    tags: dict[str, str] | None = Field(
        None,
        description=(
            "Optional key=value tags of the file; an import that leaves them out "
            "keeps what the file already has"
        ),
    )
    attributes: dict[str, Any] | None = Field(
        None,
        description=(
            "Optional attributes of the file (flow input rules can test them); "
            "an import that leaves them out keeps what the file already has"
        ),
    )


class FileRepositoryBundle(StrictBaseModel):
    """A file repository in an exchange bundle.

    ``config`` holds kind-specific settings including credential template refs
    — template expressions (``{{ secret('…') }}``), never resolved values — so
    it exports and imports verbatim, like secret backend configs.
    """

    name: str = Field(..., min_length=1, max_length=255, description="Unique repository name")
    kind: str | None = Field(None, description='Storage kind (e.g. "s3")')
    endpoint_url: str | None = Field(None, description="Storage service endpoint URL")
    bucket: str | None = Field(None, description="Bucket name")
    prefix: str | None = Field(None, description="Optional key prefix within the bucket")
    config: dict[str, Any] | None = Field(
        None,
        description=(
            "Kind-specific connection settings; credential fields hold template "
            "refs, never resolved values"
        ),
    )
    is_default: bool = Field(
        False, description="At most one entry; the file browser opens this one"
    )
    files: list[FileRepositoryBundleFile] | None = Field(
        None,
        description=(
            "Catalog entries claiming objects already in the bucket; exported "
            "only when the file catalog is included. An import adds or updates "
            "these entries and never removes others"
        ),
    )
    folders: list[str] | None = Field(
        None,
        description=(
            "Folder paths of the file browser, including empty ones; exported "
            "only when the file catalog is included. An import adds the missing "
            "ones and never removes others"
        ),
    )


class RegistryCredentialBundle(StrictBaseModel):
    """A login for an external container registry in an exchange bundle.

    The password travels as a secret reference (``{{ secret('…') }}``), never
    as a value; imports refuse anything else, as the API does.
    """

    host: str = Field(
        ...,
        min_length=1,
        max_length=261,
        description=(
            "Registry host as written in image references, with an optional port "
            "(ghcr.io, registry.example.com:5000; docker.io for Docker Hub)"
        ),
    )
    username: str = Field(..., min_length=1, max_length=255, description="Registry login name")
    password_ref: SecretRef = Field(
        ..., description="Password or token as a secret reference, never a plaintext value"
    )
    description: str | None = Field(None, max_length=1000, description="Optional note")

    @field_validator("host")
    @classmethod
    def validate_host(cls, v: str) -> str:
        """Normalize the host the way the API does, so preview, diff and apply agree."""
        return normalize_registry_host(v)

    @field_validator("password_ref")
    @classmethod
    def validate_password_ref(cls, v: str) -> str:
        """Refuse anything but a ``{{ secret('…') }}`` reference, as the API does."""
        return validate_registry_password_ref(v)


class PermissionOverrideBundle(StrictBaseModel):
    """A route permission override: one method and path bound to a policy."""

    method: str = Field(
        ..., min_length=1, max_length=16, description="HTTP method the override matches"
    )
    path: str = Field(
        ..., min_length=1, max_length=2048, description="Route path the override matches"
    )
    policy: PermissionPolicyName = Field(
        ...,
        description="A policy name from apps/api/auth/actions.yaml, or 'disabled' to switch the endpoint off",
    )


class PermissionActionOverrideBundle(StrictBaseModel):
    """An action permission override: one ``resource:verb`` action bound to a policy."""

    action: str = Field(
        ...,
        min_length=3,
        max_length=100,
        pattern=r"^[a-z][a-z0-9_]*:[a-z][a-z0-9_]*$",
        description="Action key (resource:verb) from apps/api/auth/actions.yaml",
    )
    policy: PermissionPolicyName = Field(
        ...,
        description="A policy name from apps/api/auth/actions.yaml, or 'disabled' to switch the endpoint off",
    )


class PermissionStepUpOverrideBundle(StrictBaseModel):
    """A step-up authentication override: whether one action asks for a recent sign-in."""

    action: str = Field(
        ...,
        min_length=3,
        max_length=100,
        pattern=r"^[a-z][a-z0-9_]*:[a-z][a-z0-9_]*$",
        description="Action key (resource:verb) from apps/api/auth/actions.yaml",
    )
    required: StrictBool = Field(
        ...,
        description=(
            "true: every route of the action that changes something asks for a recent "
            "sign-in, as do the routes the registry marks. false: no route of the action asks."
        ),
    )


class PlatformSettingBundle(StrictBaseModel):
    """A platform setting changed under Settings -> Platform Configuration.

    The value wins over the environment variable in every process. Only a
    setting the platform marks editable can be imported, never a secret; the
    value is validated together with every other setting, as in the UI.
    """

    key: str = Field(
        ...,
        min_length=1,
        max_length=100,
        pattern=r"^[a-z][a-z0-9_]*$",
        description="Setting name, the environment variable without HEGEMONY_, in lower case",
    )
    value: StrictBool | StrictInt | StrictFloat | StrictStr | None = Field(
        ...,
        description="The value; null for a setting whose type allows unset",
    )

    @field_validator("key")
    @classmethod
    def _current_name(cls, value: str) -> str:
        """Take a setting an older export names by its former name."""
        return current_setting_name(value)


class OrgMemberBundle(StrictBaseModel):
    """One organization membership, keyed by the user's IdP subject.

    Users themselves are provisioned from the identity provider and are never
    created by an import; a membership whose subject has no local user row is
    skipped with a warning.
    """

    user: str = Field(..., min_length=1, max_length=255, description="IdP subject (sub)")
    username: str | None = Field(default=None, description="Informational display name")
    role: OrgRole = Field(
        "viewer", description="admin, editor, operator, approver, auditor, or viewer"
    )
    source: Literal["manual", "idp"] = Field(
        "manual", description="How the membership was granted: manual or idp"
    )


class OrgIdpMappingBundle(StrictBaseModel):
    """A rule granting an organization role to holders of an identity-provider claim value."""

    claim: str = Field(
        "groups",
        min_length=1,
        max_length=100,
        description="IdP claim to match; must match HEGEMONY_ORG_IDP_GROUP_CLAIM",
    )
    value: str = Field(
        ..., min_length=1, max_length=255, description="Claim value that grants the role"
    )
    role: OrgRole = Field("viewer", description="Organization role granted to matching users")
    is_active: bool = Field(True, description="Whether the mapping is active")


class OrganizationBundle(StrictBaseModel):
    """An organization with its memberships and IdP mappings.

    Organizations are platform-global, so they travel at the envelope level —
    never inside a per-org resource section.
    """

    slug: str = Field(
        ...,
        min_length=2,
        max_length=63,
        pattern=ORG_SLUG_PATTERN,
        description="URL- and secret-path-safe identifier; matches the org create API",
    )
    name: str = Field(..., min_length=1, max_length=255, description="Display name")
    description: str | None = Field(None, description="Optional description")
    is_active: bool = Field(True, description="Whether the organization is active")
    is_shared: bool = Field(
        False,
        description="Designated shared org: while active, its resources are "
        "readable (read-only) from every other organization. At most one "
        "entry may carry the flag; the import applies it authoritatively.",
    )
    members: list[OrgMemberBundle] = Field(
        default_factory=list,
        description="Organization memberships, keyed by IdP subject",
    )
    idp_mappings: list[OrgIdpMappingBundle] = Field(
        default_factory=list,
        description="Rules granting roles to holders of identity-provider claim values",
    )

    @field_validator("slug")
    @classmethod
    def _slug_not_reserved(cls, value: str) -> str:
        return reject_reserved_org_slug(value)


class PlatformSyncProfileBundle(StrictBaseModel):
    """Portable form of a Platform Sync profile.

    Mirrors ``PlatformSyncProfileBase`` but references its git repository by
    ``git_repository`` name (resolved to an id on import) instead of a raw
    ``git_repo_id``, and omits all runtime state (last_*_sha, last_run_*). The
    same base_path / schedule / family-overlap invariants are enforced so an
    imported profile is as valid as one created via the API.
    """

    name: str = Field(..., min_length=1, max_length=255, description="Unique profile name")
    description: str | None = Field(None, max_length=4000, description="Optional description")
    git_repository: str = Field(
        ..., min_length=1, max_length=255, description="Name of a git_repositories entry"
    )
    branch: str = Field(..., min_length=1, max_length=255, description="Git branch to sync with")
    base_path: str = Field(
        ..., min_length=1, max_length=1024, description="Directory within the repository"
    )
    enabled: bool = Field(
        DEFAULT_PLATFORM_SYNC_PROFILE_ENABLED, description="Whether the profile is active"
    )
    schedule_enabled: bool = Field(
        DEFAULT_PLATFORM_SYNC_PROFILE_SCHEDULE_ENABLED,
        description="Whether the profile runs on a schedule",
    )
    schedule_interval_seconds: int | None = Field(
        None,
        ge=PLATFORM_SYNC_MIN_SCHEDULE_INTERVAL_SECONDS,
        description="Seconds between scheduled runs; required when schedule_enabled is true",
    )
    included_families: list[PlatformSyncResourceFamily] = Field(
        default_factory=list,
        description="Resource families to sync; empty means every supported family",
    )
    excluded_families: list[PlatformSyncResourceFamily] = Field(
        default_factory=list,
        description="Resource families to leave out; must not overlap included_families",
    )

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_mode_keys(cls, data: Any) -> Any:
        """Accept a profile from a bundle written while profiles had a mode.

        See :func:`drop_legacy_mode_keys`: an exporting mode imports as the
        export-only profile, and ``mode: mirror`` is refused.
        """
        return drop_legacy_mode_keys(data)

    @field_validator("base_path")
    @classmethod
    def _validate_base_path(cls, value: str) -> str:
        return _validate_and_normalize_base_path(value)

    @model_validator(mode="after")
    def _validate_semantics(self) -> PlatformSyncProfileBundle:
        if self.schedule_enabled and self.schedule_interval_seconds is None:
            raise ValueError("schedule_interval_seconds is required when schedule_enabled=true")
        if not self.schedule_enabled:
            self.schedule_interval_seconds = None
        overlap = set(self.included_families).intersection(set(self.excluded_families))
        if overlap:
            overlap_values = ", ".join(sorted(member.value for member in overlap))
            raise ValueError(f"included_families and excluded_families overlap: {overlap_values}")
        return self


SINGLE_YAML_SECTION_FAMILIES = {
    "sites": "site",
    "devices": "device",
    "flows": "flow",
    "notification_destinations": "notification_destination",
    "flow_subscriptions": "flow_notification_subscription",
    "variables": "variable",
    "schedules": "schedule",
    "webhooks": "webhook_endpoint",
    "git_repositories": "git_repository",
    "inventory_providers": "inventory_provider_config",
    "secret_backends": "secret_backend",
    "secrets": "secret",
    "file_repositories": "file_repository",
    "registry_credentials": "registry_credential",
    "permission_overrides": "permission_override",
    "permission_action_overrides": "permission_action_override",
    "permission_step_up_overrides": "permission_step_up_override",
    "platform_settings": "platform_setting",
    "platform_sync_profiles": "platform_sync_profile",
}

# Sections an import reads but an export never writes. Empty since secrets are
# exported (without their values).
SINGLE_YAML_IMPORT_ONLY_SECTION_FAMILIES: dict[str, str] = {}

# The dict below is the literal envelope contract. The strict export
# model for each family is also exposed by the corresponding adapter
# via ``export_payload_model()`` and the two are pinned to match by
# ``tests/sync/serialization/test_envelope_matches_adapters.py``.
# Do not import the adapter registry here: adapters import these
# bundles, so a reverse import would create a load-order cycle.
SINGLE_YAML_SECTION_MODELS: dict[str, type[BaseModel]] = {
    "sites": SiteBundle,
    "devices": DeviceBundle,
    "flows": FlowBundle,
    "notification_destinations": NotificationDestinationBundle,
    "flow_subscriptions": FlowNotificationSubscriptionBundle,
    "variables": VariableBundle,
    "schedules": ScheduleBundle,
    "webhooks": WebhookEndpointBundle,
    "git_repositories": GitRepositoryBundle,
    "inventory_providers": InventoryProviderConfigBundle,
    "secret_backends": SecretBackendBundle,
    "secrets": SecretBundle,
    "file_repositories": FileRepositoryBundle,
    "registry_credentials": RegistryCredentialBundle,
    "permission_overrides": PermissionOverrideBundle,
    "permission_action_overrides": PermissionActionOverrideBundle,
    "permission_step_up_overrides": PermissionStepUpOverrideBundle,
    "platform_settings": PlatformSettingBundle,
    "platform_sync_profiles": PlatformSyncProfileBundle,
}

SINGLE_YAML_IMPORT_ONLY_SECTION_MODELS: dict[str, type[BaseModel]] = {}

# Every adapter family now has a canonical single-YAML section so exports cover
# the full configurable surface. New families MUST be added to
# SINGLE_YAML_SECTION_FAMILIES (or the import-only map) rather than omitted.
SINGLE_YAML_OMITTED_FAMILIES: set[str] = set()


def _build_config_exchange_envelope_fields(
    *, include_import_only_sections: bool = True
) -> dict[str, tuple[Any, Any]]:
    """Build dynamic envelope fields for the single-YAML section models."""
    fields: dict[str, tuple[Any, Any]] = {
        "schema_version": (
            Literal[2, 3] if include_import_only_sections else Literal[3],
            Field(default=CURRENT_SCHEMA_VERSION),
        ),
        "exported_at": (datetime | None, Field(default=None)),
        # Slug of the organization the resource sections below belong to.
        # Exports stamp it; imports bind all resource applies to it. Absent in
        # pre-tenancy bundles, which import into the caller's ambient org.
        "organization": (str | None, Field(default=None)),
        # Platform-global directory of organizations with their memberships
        # and IdP mappings — restorable alongside any org's resources.
        "organizations": (list[OrganizationBundle], Field(default_factory=list)),
    }

    for section_name in SINGLE_YAML_SECTION_FAMILIES:
        payload_model = SINGLE_YAML_SECTION_MODELS[section_name]
        fields[section_name] = (GenericAlias(list, (payload_model,)), Field(default_factory=list))

    if include_import_only_sections:
        for section_name in SINGLE_YAML_IMPORT_ONLY_SECTION_FAMILIES:
            payload_model = SINGLE_YAML_IMPORT_ONLY_SECTION_MODELS[section_name]
            fields[section_name] = (
                GenericAlias(list, (payload_model,)),
                Field(default_factory=list),
            )

    # Flow attachment payloads share the FLOW adapter but are represented as a
    # dedicated section in the canonical single-YAML contract.
    fields["flow_attachments"] = (list[FlowAttachmentBundle], Field(default_factory=list))
    fields["flow_defaults"] = (
        dict[str, dict[str, Any]] | None,
        Field(default=None),
    )
    return fields


@lru_cache(maxsize=8)
def get_config_exchange_envelope_model(
    model_name: str = "ConfigExchangeEnvelope",
    *,
    include_import_only_sections: bool = True,
) -> type[BaseModel]:
    """Return the dynamic envelope model used by SINGLE_YAML import/export."""

    field_definitions = cast(
        dict[str, Any],
        _build_config_exchange_envelope_fields(
            include_import_only_sections=include_import_only_sections
        ),
    )
    return create_model(
        model_name,
        __base__=StrictBaseModel,
        **field_definitions,
    )


ConfigExchangeEnvelope = get_config_exchange_envelope_model("ConfigExchangeEnvelope")
ImportBundle = get_config_exchange_envelope_model("ImportBundle")
ExportBundle = get_config_exchange_envelope_model(
    "ExportBundle", include_import_only_sections=False
)


class FieldChange(StrictBaseModel):
    """One field's before and after value in an import preview."""

    field: str
    old: Any | None = None
    new: Any | None = None


class EntityDiff(StrictBaseModel):
    """What an import would do to one entity, and which of its fields would change."""

    name: str
    action: str
    fields: list[str] = Field(default_factory=list)
    field_changes: list[FieldChange] = Field(default_factory=list)


class ImportSummary(StrictBaseModel):
    """One section's import outcome: counts, errors, and per-entity diffs."""

    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    diffs: list[EntityDiff] = Field(default_factory=list)


class ImportResult(StrictBaseModel):
    """The outcome of an import, with one summary per resource section."""

    success: bool
    dry_run: bool = False
    # Slug of the organization the resource sections were applied into
    # (the bundle's `organization`, or the caller's ambient org).
    organization: str | None = None
    organizations: ImportSummary = Field(default_factory=ImportSummary)
    secrets: ImportSummary = Field(default_factory=ImportSummary)
    sites: ImportSummary = Field(default_factory=ImportSummary)
    devices: ImportSummary = Field(default_factory=ImportSummary)
    flows: ImportSummary = Field(default_factory=ImportSummary)
    notification_destinations: ImportSummary = Field(default_factory=ImportSummary)
    flow_subscriptions: ImportSummary = Field(default_factory=ImportSummary)
    variables: ImportSummary = Field(default_factory=ImportSummary)
    schedules: ImportSummary = Field(default_factory=ImportSummary)
    webhooks: ImportSummary = Field(default_factory=ImportSummary)
    flow_attachments: ImportSummary = Field(default_factory=ImportSummary)
    git_repositories: ImportSummary = Field(default_factory=ImportSummary)
    inventory_providers: ImportSummary = Field(default_factory=ImportSummary)
    secret_backends: ImportSummary = Field(default_factory=ImportSummary)
    file_repositories: ImportSummary = Field(default_factory=ImportSummary)
    registry_credentials: ImportSummary = Field(default_factory=ImportSummary)
    permission_overrides: ImportSummary = Field(default_factory=ImportSummary)
    permission_action_overrides: ImportSummary = Field(default_factory=ImportSummary)
    permission_step_up_overrides: ImportSummary = Field(default_factory=ImportSummary)
    platform_settings: ImportSummary = Field(default_factory=ImportSummary)
    platform_sync_profiles: ImportSummary = Field(default_factory=ImportSummary)
    warnings: list[str] = Field(default_factory=list)


class ImportRequest(StrictBaseModel):
    """Request schema for importing a bundle.

    With ``dry_run`` the import is previewed and nothing is written.
    """

    yaml_content: str
    dry_run: bool = False


class ConfigExchangeOperationRequest(StrictBaseModel):
    """Request body for ``POST /config-exchange/operations``.

    Field requirements depend on ``operation`` × ``transport`` and are
    enforced by ``apps.api.routers.config_exchange.dispatch_operation``.
    """

    operation: ConfigExchangeOperation
    layout: ConfigExchangeLayout
    transport: ConfigExchangeTransport
    scope: ConfigExchangeScope = ConfigExchangeScope.PLATFORM
    # Inline payloads: ``yaml_content`` for SINGLE_YAML INLINE; ignored otherwise.
    yaml_content: str | None = Field(
        default=None,
        description="YAML body for inline transport. Ignored for other transports.",
    )
    # Two-step apply parameters (techspec §9.3).
    plan_id: UUID | None = None
    content_sha256: str | None = None
    # Destructive gating for apply.
    confirm_destructive: bool = False
    # Profile/flow targets for git transports.
    profile_id: UUID | None = None
    flow_id: UUID | None = None
    include_file_catalog: bool = Field(
        default=False,
        description=(
            "EXPORT only: list each file repository's stored files and folders "
            "(metadata, never the file contents), so an import on an instance "
            "that reaches the same objects can claim them."
        ),
    )


class ConfigExchangeSchemaResponse(BaseModel):
    """Response body for the Configuration Exchange YAML schema template."""

    model_config = ConfigDict(populate_by_name=True)

    schema_text: str = Field(alias="schema")


class ResourceFamilyInfo(BaseModel):
    """A single configurable resource family supported by serialization."""

    value: str
    label: str


class ResourceFamiliesResponse(BaseModel):
    """Supported resource families shared by YAML export and platform sync UIs."""

    families: list[ResourceFamilyInfo] = Field(default_factory=list)


class ConfigExchangePlanCounts(BaseModel):
    """Aggregate counts across all sections of a SINGLE_YAML plan."""

    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: int = 0


class ConfigExchangePlanResponse(BaseModel):
    """Response body for a successful ``operation=PLAN`` dispatch."""

    plan_id: UUID
    correlation_id: str
    content_sha256: str
    expires_at: datetime
    layout: ConfigExchangeLayout
    transport: ConfigExchangeTransport
    scope: ConfigExchangeScope
    counts: ConfigExchangePlanCounts
    summary: dict[str, ConfigExchangePlanCounts] = Field(default_factory=dict)
    diffs: dict[str, list[EntityDiff]] = Field(default_factory=dict)
    conflicts: list[dict[str, Any]] = Field(default_factory=list)
    destructive_count: int = 0
    requires_destructive_confirmation: bool = False
    status: ConfigExchangePlanStatus = ConfigExchangePlanStatus.PENDING
    errors: list[str] = Field(
        default_factory=list,
        description="What each failing item would fail with, as '<family> '<name>': <reason>'",
    )
    warnings: list[str] = Field(default_factory=list)


class ConfigExchangeApplyResponse(BaseModel):
    """Response body for ``operation=APPLY`` dispatch."""

    plan_id: UUID | None
    correlation_id: str
    status: ConfigExchangePlanStatus
    counts: ConfigExchangePlanCounts
    summary: dict[str, ConfigExchangePlanCounts] = Field(default_factory=dict)
    errors: list[str] = Field(
        default_factory=list,
        description="What each failed item failed with, as '<family> '<name>': <reason>'",
    )
    warnings: list[str] = Field(default_factory=list)


class ConfigExchangeTransferFlow(BaseModel):
    """A flow that can be copied to another organization."""

    name: str
    description: str | None = None


class ConfigExchangeTransferFlowsResponse(BaseModel):
    """The flows of one organization, for the copy picker."""

    organization: str
    flows: list[ConfigExchangeTransferFlow] = Field(default_factory=list)


class ConfigExchangeTransferRequest(StrictBaseModel):
    """Request body for ``POST /config-exchange/transfer/bundle``."""

    source_organization: str = Field(
        ..., min_length=1, max_length=100, description="Slug of the organization to copy from"
    )
    target_organization: str = Field(
        ..., min_length=1, max_length=100, description="Slug of the organization to copy to"
    )
    flows: list[str] = Field(
        ..., min_length=1, max_length=500, description="Names of the flows to copy"
    )
    include_attached: bool = Field(
        False,
        description=(
            "Also copy the schedules, webhook endpoints and notification subscriptions "
            "of the copied flows, with the destinations they notify"
        ),
    )
    include_targets: bool = Field(
        False,
        description=(
            "Devices that the copied flows preselect or the copied schedules target are "
            "copied when the target organization lacks them. Set this to also replace "
            "the ones it already has with the source's version"
        ),
    )


class ConfigExchangeTransferItem(BaseModel):
    """One object in a transfer bundle."""

    section: str = Field(..., description="Bundle section the object is in, e.g. ``flows``")
    name: str
    reason: Literal["selected", "required", "attached"] = Field(
        ...,
        description=(
            "``selected``: picked by the caller; ``required``: something copied uses it; "
            "``attached``: it belongs to a copied flow"
        ),
    )


class ConfigExchangeTransferResponse(BaseModel):
    """A bundle that copies flows to another organization.

    Nothing is applied: pass ``yaml_content`` to ``POST /config-exchange/operations``
    to preview and import it.
    """

    source_organization: str
    target_organization: str
    yaml_content: str
    items: list[ConfigExchangeTransferItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ConfigExchangeOperationRecord(BaseModel):
    """Single row in the unified operations projection (techspec §10).

    Returned by ``GET /config-exchange/operations/{correlation_id}`` and the
    Phase H projection endpoint.
    """

    correlation_id: str
    operation: ConfigExchangeOperation | None = None
    scope: ConfigExchangeScope | None = None
    layout: ConfigExchangeLayout | None = None
    transport: ConfigExchangeTransport | None = None
    trigger_source: str | None = None
    actor: str | None = None
    actor_kind: ConfigExchangeActorKind | None = None
    status: str | None = None
    started_at: datetime
    finished_at: datetime | None = None
    duration_ms: int | None = None
    counts_json: dict[str, Any] = Field(default_factory=dict)
    git_repo_id: UUID | None = None
    git_branch: str | None = None
    git_path: str | None = None
    source_sha: str | None = None
    result_sha: str | None = None
    profile_id: UUID | None = None
    flow_id: UUID | None = None
    native_record_kind: str
    native_record_id: UUID | None = None


class ConfigExchangeOperationListResponse(BaseModel):
    """Paginated projection response."""

    items: list[ConfigExchangeOperationRecord]
    next_cursor: str | None = None
