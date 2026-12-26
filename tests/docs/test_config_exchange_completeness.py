# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every persisted model is either exportable or excluded for a stated reason.

Configuration Exchange exists so a platform can be recreated one-to-one from
its export. That promise silently breaks the day someone adds a configurable
model without a bundle section. This gate enumerates the ORM registry and
requires every model to be classified: either COVERED (it round-trips through
a named envelope section) or EXCLUDED with a reason a maintainer can defend.
A new model fails the test until its author decides which it is.

The classification mirrors the audience of an export: configuration travels,
run history does not, credentials cannot, provider-synced caches are rebuilt,
and environment-level settings live outside the database by design (the
[environment variables reference](../../docs/reference/environment-variables.md)
documents those).
"""

from __future__ import annotations

from apps.api.db import Base

#: Model -> envelope section its rows round-trip through.
COVERED: dict[str, str] = {
    "Organization": "organizations",
    "OrgMembership": "organizations",  # members: entries (source=manual)
    "OrgIdpMapping": "organizations",  # idp_mappings: entries
    "SecretBackend": "secret_backends",
    "Secret": "secrets",  # metadata; values are written on import, never exported
    "Variable": "variables",
    "Site": "sites",
    "Device": "devices",
    "GitRepository": "git_repositories",
    "InventoryProviderConfig": "inventory_providers",
    "FlowDefinition": "flows",
    "FlowAttachment": "flow_attachments",
    "NotificationDestination": "notification_destinations",
    "FlowNotificationSubscription": "flow_subscriptions",
    "Schedule": "schedules",
    "WebhookEndpoint": "webhooks",
    "FileRepository": "file_repositories",
    # The file catalog: metadata only, exported on request (include_file_catalog);
    # the objects themselves move at the storage level.
    "StoredFile": "file_repositories",  # files: entries
    "FileRepositoryFolder": "file_repositories",  # folders: entries
    "RegistryCredential": "registry_credentials",
    "PermissionOverride": "permission_overrides",
    "PermissionActionOverride": "permission_action_overrides",
    "PermissionStepUpOverride": "permission_step_up_overrides",
    "PlatformSettingOverride": "platform_settings",
    "PlatformSyncProfile": "platform_sync_profiles",
}

#: Model -> why an export deliberately does not carry it.
EXCLUDED: dict[str, str] = {
    "PlatformExtension": (
        "An extension's switch: enabling one runs its own setup hook in the API, which a "
        "bundle apply would skip; a platform admin re-enables it once the package is installed."
    ),
    "InventorySchemaCache": "Refreshable source API schema metadata; rebuilt on discovery.",
    # Run history - records of what happened, not configuration.
    "Run": "run history",
    "RunTarget": "run history (per-run target provenance)",
    "StepRun": "run history",
    "RunEvent": "run history (event stream)",
    "RunArtifact": "run history (collected evidence)",
    "RunSource": "run history (Git folders pinned at run start)",
    "Monitor": "run history (monitor instances live under runs)",
    "MonitorSample": "run history (probe time series)",
    "ApprovalRequest": "run history (the gate definition lives in the flow)",
    "AuditLog": "audit journal - immutable by design",
    "AuditLogSequence": "audit journal bookkeeping - the highest seq given, never imported",
    "AuditSink": (
        "platform audit stream destinations: their delivery position belongs to this "
        "deployment's journal, so a platform admin recreates them under Settings"
    ),
    "AuditStreamLease": "audit stream leader bookkeeping, never imported",
    # Operational history and derived state - rebuilt or re-earned, never imported.
    "InventorySyncHistory": "sync history",
    "GitSyncHistory": "sync history and async-push queue",
    "PlatformSyncRun": "sync history",
    "ConfigExchangeLock": "derived layout-ownership claims",
    "ConfigExchangeRun": "config-exchange audit trail",
    "FileUpload": "unfinished resumable uploads: they expire within hours",
    "ConfigExchangeImportPlan": "derived, TTL-bound plan state",
    "WebhookDelivery": "inbound delivery journal",
    "MaintenanceJob": "runtime job claims and last-run state",
    "InternalIdempotencyKey": "kept answers of services' retried writes, pruned within a day",
    "WorkerHeartbeat": "runtime worker liveness",
    # Caches and identities that other systems own.
    "InventoryDiscoveredObjectType": (
        "a provider's description of one live instance; re-earned by running "
        "discovery against it, and meaningless against any other"
    ),
    "InventorySyncWatermark": (
        "how far a sync of one live instance got; a claim about a read that happened "
        "against that instance, so exporting it would tell another deployment it had "
        "already seen records it never has"
    ),
    "InventoryObject": "provider-synced cache; rebuilt by provider sync",
    "User": "provisioned by the identity provider on first login; IdP subjects are realm-specific",
    "PersonalAccessToken": "only a salted digest is stored; tokens must be re-issued",
    "RunAccessToken": "short-lived, per-step credential; only a digest is stored",
    "SshHostKey": (
        "trust in a host's identity, earned by this deployment connecting to it or "
        "pinned by an admin after checking the key; another deployment must earn or "
        "pin its own rather than inherit a claim it never verified"
    ),
    "SshHostKeyRefusal": (
        "the last key a host presented to this deployment's steps: run history a member "
        "accepts from, not configuration"
    ),
    "SshHostKeyExemption": (
        "switches the host key check off for a host; another deployment's admin decides "
        "that for its own hosts rather than inherit trust it never granted"
    ),
    "TrustedCa": (
        "TLS trust an organization's admin granted to a CA after checking it; another "
        "deployment's admin adds the CAs it trusts rather than inherit trust it never granted"
    ),
    # Infrastructure state - data about live infrastructure, encrypted under a
    # key the target deployment does not hold; moved with `tofu init -migrate-state`.
    "TfState": "Terraform/OpenTofu state: live infrastructure data, not configuration",
    "TfStateVersion": "Terraform/OpenTofu state history, encrypted under this deployment's key",
    "TfStateEvent": "a state's lock activity (locks taken, released, refused): operational history, not configuration",
    # Version history - the import commits the imported definition, which
    # recreates the committed-version pointer; older snapshots are history.
    "FlowDefinitionVersion": "flow version history",
    "FlowAttachmentVersion": "flow version history",
}


def _orm_models() -> set[str]:
    """Every mapped ORM class name in the registry."""
    return {mapper.class_.__name__ for mapper in Base.registry.mappers}


def test_every_model_is_classified() -> None:
    """A new persisted model must be covered by a section or excluded with a reason."""
    models = _orm_models()
    classified = set(COVERED) | set(EXCLUDED)
    unclassified = sorted(models - classified)
    assert not unclassified, (
        f"Persisted models with no Configuration Exchange classification: "
        f"{', '.join(unclassified)}. If the model is configuration an operator "
        "would need to recreate the instance, give it a bundle section (see "
        "apps/api/schemas_config_exchange.py) and add it to COVERED; otherwise "
        "add it to EXCLUDED here with the reason an export can live without it."
    )


def test_no_stale_classifications() -> None:
    """Entries for deleted models rot the map - remove them with the model."""
    models = _orm_models()
    stale = sorted((set(COVERED) | set(EXCLUDED)) - models)
    assert not stale, f"Classified names no longer in the ORM registry: {', '.join(stale)}"


def test_no_double_classification() -> None:
    """Covered and excluded must stay disjoint - a model is one or the other."""
    both = sorted(set(COVERED) & set(EXCLUDED))
    assert not both, f"Models classified as both covered and excluded: {', '.join(both)}"


def test_covered_sections_exist_in_the_envelope() -> None:
    """A covered model must point at a real envelope section."""
    from apps.api.schemas_config_exchange import ImportBundle

    sections = set(ImportBundle.model_fields)
    bad = sorted(
        f"{model} -> {section}" for model, section in COVERED.items() if section not in sections
    )
    assert not bad, f"COVERED entries pointing at unknown envelope sections: {', '.join(bad)}"
