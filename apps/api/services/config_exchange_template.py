# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Assemble the Configuration Exchange YAML schema template.

The template the **Load Template** button shows (and ``GET
/config-exchange/schema`` serves) is generated here instead of being a
hand-written literal in the router. What is derived, so it cannot drift:

- the set and order of sections — every envelope section must have a spec
  (building the template raises for a missing one, and a stale spec for a
  removed section raises too), and the resource sections are ordered by
  :data:`~apps.api.services.sync.serialization.layouts.single_yaml.\
_SINGLE_YAML_APPLY_ORDER`, the order the importer actually applies them in;
- the header's import-order line, from that same constant;
- default values (device management port, git branch, ...) — the example
  blocks interpolate the real constants;
- per-field completeness — any model field an example block does not show is
  appended as a commented ``field: ...`` stub carrying the field's pydantic
  ``description``, so a new field can never ship undocumented.

The example blocks themselves stay authored, right here next to the envelope
contract: their value is the cross-referencing tutorial (secrets consumed by
destinations, a git repository shared by flows and sync profiles) that no
schema introspection can invent. ``tests/docs/test_config_exchange_template.py``
holds the whole assembly to the import schema: the rendered template must
validate against ``ImportBundle``, and every model field must carry a
``description`` for the stub text to draw on.
"""

from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass
from functools import lru_cache

import yaml
from pydantic import BaseModel

from packages.core.defaults import (
    DEFAULT_DEVICE_MGMT_PORT,
    DEFAULT_DEVICE_PLATFORM,
    DEFAULT_GIT_REPOSITORY_BRANCH,
    DEFAULT_GIT_REPOSITORY_SYNC_STALE_SECONDS,
)

from ..schemas_config_exchange import (
    CURRENT_SCHEMA_VERSION,
    SINGLE_YAML_IMPORT_ONLY_SECTION_FAMILIES,
    SINGLE_YAML_SECTION_FAMILIES,
    SINGLE_YAML_SECTION_MODELS,
    FlowAttachmentBundle,
    OrganizationBundle,
    SecretBundle,
)
from .flow_serializer import FLOW_DEFAULTS
from .sync._shared.yaml_safe import YAML_NO_WRAP
from .sync.serialization.layouts.single_yaml import _SINGLE_YAML_APPLY_ORDER

#: YAML section key per family value, covering import-only families too.
_SECTION_BY_FAMILY: dict[str, str] = {
    **{family: section for section, family in SINGLE_YAML_SECTION_FAMILIES.items()},
    **{family: section for section, family in SINGLE_YAML_IMPORT_ONLY_SECTION_FAMILIES.items()},
}


def field_shown_pattern(name: str) -> str:
    """Regex matching ``name`` shown as an item-level key in an example block.

    A field counts as documented when it appears as a key, a commented-out key,
    or the first key of a list item. Indentation is bounded to item level (a
    section's own keys sit at most four spaces in) so a *nested* key cannot mark
    a top-level field as documented: without that bound, a future ``enabled``
    field on a section whose example nests ``enabled:`` under another mapping
    would silently ship with no stub.
    """
    return rf"^ {{0,4}}(?:# ?)?(?:- )?{re.escape(name)}:"


@dataclass(frozen=True)
class TemplateSection:
    """One top-level section of the template: its authored example and its model."""

    key: str
    #: The literal commented-YAML block, starting with the ``key:`` line and
    #: including the intro comment lines above it.
    example: str
    #: Item model whose fields the example must cover (None for scalar or
    #: free-form sections such as ``organization`` and ``flow_defaults``).
    model: type[BaseModel] | None = None


def _stub_lines(model: type[BaseModel], shown_in: str) -> list[str]:
    """Commented stubs for model fields the example block does not show."""
    lines: list[str] = []
    for name, field in model.model_fields.items():
        if re.search(field_shown_pattern(name), shown_in, re.MULTILINE):
            continue
        description = (field.description or "").strip().rstrip(".")
        wrapped = textwrap.wrap(f"{name}: ...  # {description}" if description else f"{name}: ...")
        lines.extend(
            f"#   {line}" if index == 0 else f"#     {line}" for index, line in enumerate(wrapped)
        )
    if lines:
        lines.insert(0, "#   Also accepted:")
    return lines


def _flow_defaults_block() -> str:
    """Render the platform's real node/edge defaults as the example block.

    Exports emit ``FLOW_DEFAULTS`` verbatim, so a hand-written stand-in would
    document a different contract than the one an export produces.
    """
    body = yaml.safe_dump(
        {"flow_defaults": FLOW_DEFAULTS},
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=YAML_NO_WRAP,
    ).rstrip("\n")
    return body


def _import_order_comment() -> str:
    """The header's import-order line, from the importer's real apply order."""
    ordered = [_SECTION_BY_FAMILY[family.value] for family in _SINGLE_YAML_APPLY_ORDER]
    body = " → ".join(ordered)
    wrapped = textwrap.wrap(f"Import order: {body}", width=76, subsequent_indent="  ")
    return "\n".join(f"# {line}" for line in wrapped)


def _sections() -> tuple[TemplateSection, ...]:
    """The authored example blocks, in the order the template presents them."""
    return (
        TemplateSection(
            key="organization",
            example="""\
# Organization the resource sections below belong to (slug). Exports stamp the
# active organization; imports apply every resource into this organization
# (creating it first from the organizations directory below if needed).
# Omit for pre-tenancy bundles: they import into the caller's active org.
organization: default""",
        ),
        TemplateSection(
            key="organizations",
            model=OrganizationBundle,
            example="""\
# Platform organization directory: organizations with their memberships and
# IdP mappings. Upserted by slug before any resources are applied. Members
# reference users by IdP subject; unknown subjects are skipped with a warning
# (users are provisioned by the identity provider, never by an import).
organizations:
  - slug: default             # Immutable identifier (required)
    name: Default             # Display name (required)
    description: ""           # Optional
    is_active: true
    is_shared: false          # Designated shared org (at most one entry)
    members:
      - user: 6f1e...-keycloak-subject
        username: alice       # Informational only
        role: admin           # admin | editor | operator | approver | auditor | viewer
        source: manual        # manual | idp
    idp_mappings:
      - claim: groups         # Must match HEGEMONY_ORG_IDP_GROUP_CLAIM
        value: /orgs/default
        role: viewer
        is_active: true""",
        ),
        TemplateSection(
            key="secret_backends",
            model=SINGLE_YAML_SECTION_MODELS["secret_backends"],
            example="""\
# Secret backends the secrets below resolve through. Upserted by 'tag'.
# 'config' uses *_ref template strings, never raw secret values, so backends
# round-trip safely.
secret_backends:
  - tag: vault_internal      # Unique identifier referenced by secrets.backend_ref
    scheme: vault            # URI scheme secret refs use ("vault://...")
    name: Internal OpenBao   # Display name (optional)
    type: openbao            # Backend type from the secret-backend registry
    schema_type: vault_approle  # Schema variant; the bundled backend requires this
    is_default: true         # At most one entry; used when a secret names no backend
    enabled: true
    read_only: false         # true blocks writes, for a backend you only read from
    description: Bundled OpenBao instance
    config:                  # Type-specific settings, refs only
      address: https://openbao:8200
      ca_cert_file: /openbao/tls/ca.crt
  - tag: vault_external      # A second backend, addressed by its own scheme
    scheme: vault_external   # ...so its refs read "vault_external://..."
    name: External Vault
    type: vault              # OpenBao and HashiCorp Vault are separate types
    is_default: false
    config:
      address: https://vault.example.com:8200
      token_ref: "{{ env('VAULT_TOKEN') }}\"""",
        ),
        TemplateSection(
            key="secrets",
            model=SecretBundle,
            example="""\
# Secrets: where each one lives and which keys it holds. Exports list the key
# names only, never the values. On import, "values" writes values to the
# backend, and "keys" alone creates the listed keys empty when the backend lacks
# them, for you to fill in afterwards. Use backend_ref/backend_scheme/backend_name
# to select a backend, or omit them to use the default backend. A backend named
# here must exist on the importing instance.
secrets:
  - name: shoutrrr-url        # Unique identifier (required)
    description: Shoutrrr notification URL (referenced by ops-shoutrrr below)
    backend_ref: vault_internal  # Optional backend tag
    folder: orgs/default/secrets/shoutrrr
    values:                   # Optional: one or more keys with their values
      url: discord://example-token@123456789
  - name: api-token           # As exported: key names, no values
    backend_ref: vault_internal
    folder: orgs/default/secrets/api-token
    claimed: false            # true: registers data that already was in the backend
    keys: [token]             # Created empty if the backend lacks them
  - name: discord-webhook
    description: Discord bot token (referenced by ops-discord below)
    # backend_scheme/backend_name select a backend instead of backend_ref, for
    # bundles written before backends had tags. backend_ref wins if both appear.
    backend_scheme: vault
    backend_name: vault_internal
    folder: orgs/default/secrets/discord
    values:
      token: example-discord-bot-token
  - name: github-webhook-hmac
    description: Inbound webhook credential (referenced by github-deploy below)
    folder: orgs/default/secrets/github-webhook
    values:
      # An inbound webhook reads the first of value/secret/hmac/hmac_key/token/key
      # found in its secret's folder.
      secret: example-hmac-signing-key""",
        ),
        TemplateSection(
            key="file_repositories",
            model=SINGLE_YAML_SECTION_MODELS["file_repositories"],
            example="""\
# File repositories: the shared file store flows read firmware, scripts, and
# other assets from. Credential values are never part of this format - config
# carries template refs that resolve at use time - and neither are the stored
# files themselves: reattach the repository to the same bucket, or copy the
# objects at the storage level. An export with the file catalog included adds
# files and folders, which the import uses to claim those objects.
file_repositories:
  - name: artifacts          # Unique identifier (required)
    kind: s3                 # Storage kind
    endpoint_url: https://s3.example.invalid
    bucket: hegemony-artifacts
    prefix: shared/          # Optional key prefix within the bucket
    config:                  # Kind-specific connection settings; omit to use
                             # the deployment's own object storage
      access_key_id_ref: "{{ secret('vault://orgs/acme/secrets/s3/access-key') }}"
      secret_access_key_ref: "{{ secret('vault://orgs/acme/secrets/s3/secret-key') }}"
      region: us-east-1
      # direct_download_url: http://s3-branch.example.invalid:8080/hegemony-artifacts
      #                      # Download steps send targets here, WITHOUT a login,
      #                      # instead of the API's short-lived link
    is_default: true         # At most one entry; the browser opens this one
    files:                   # Optional catalog: claims objects already in the
                             # bucket so they show up in the file browser.
                             # Exported only with the file catalog included.
                             # An import checks each object is in the bucket,
                             # under the prefix, at this size; it never removes
                             # entries the bundle does not list.
      - filename: baseline-config.txt
        object_key: shared/golden/baseline-config.txt
        sha256: "3b1f2c9d4e5a6b7c8d9e0f1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e"
        size_bytes: 512
        folder_path: golden  # Optional folder the entry appears under
    folders:                 # Optional: file browser folders, empty ones too
      - golden""",
        ),
        TemplateSection(
            key="registry_credentials",
            model=SINGLE_YAML_SECTION_MODELS["registry_credentials"],
            example="""\
# Registry credentials: logins for external container registries. Container
# steps in the organization use the credential whose host matches their image
# automatically. The password is a secret reference, never a value.
registry_credentials:
  - host: ghcr.io            # Registry host as written in image references
                             # (with an optional :port; docker.io for Docker Hub)
    username: robot-account
    password_ref: "{{ secret('vault://orgs/acme/secrets/ghcr/token') }}"
    description: Pulls the team's private runner images""",
        ),
        TemplateSection(
            key="sites",
            model=SINGLE_YAML_SECTION_MODELS["sites"],
            example="""\
# Sites form a hierarchy (use path for unique identification)
# Path format: "Parent/Child/GrandChild" - e.g., "Global/Europe/Prague"
# Only local sites travel in a bundle. Sites synced from an inventory provider
# are never exported, a bundle path that lands on one fails with
# OPERATOR_ACTION_REQUIRED, and a local site cannot name one as its parent.
sites:
  - name: Global              # Unique identifier (required)
    description: Global root  # Optional description
    location: ""              # Optional location string
    tags:                     # Optional key-value tags
      type: root
  - name: Europe
    parent: Global            # Parent path (just "Global" for root children)
  - name: Prague
    description: Prague datacenter
    location: Ukázková 4, Praha 4
    tags:
      region: emea
      env: prod
    parent: Global/Europe     # Full path to parent site""",
        ),
        TemplateSection(
            key="devices",
            model=SINGLE_YAML_SECTION_MODELS["devices"],
            example=f"""\
# Devices belong to sites and use access_config references
devices:
  - name: router-1            # Unique identifier (required)
    hostname: router-1.lab    # DNS hostname (optional)
    mgmt_host: 192.168.1.1    # Management IP (required if no hostname)
    mgmt_port: {DEFAULT_DEVICE_MGMT_PORT}             # SSH port (default: {DEFAULT_DEVICE_MGMT_PORT})
    mgmt_ips: [192.168.1.2]   # Additional management addresses (optional)
    attributes:              # Typed inventory facts, independent of connection settings
      vendor: Cisco
      model: CSR1000v
      current_version: 17.3.4a
      asset_tag: EDGE-001
      critical: true
      service_priority: 1
      custodians: [Network Operations]
    site: Global/Europe/Prague  # Full path to site
    access_config:            # Secret refs only: env()/file() are platform configuration
      ssh:
        username_ref: "{{{{ secret('vault://orgs/default/secrets/network/ssh/username') }}}}"
        password_ref: "{{{{ secret('vault://orgs/default/secrets/network/ssh/password') }}}}"
      enable:
        password_ref: "{{{{ secret('vault://orgs/default/secrets/network/enable/password') }}}}"
    platform: {DEFAULT_DEVICE_PLATFORM}          # Platform: {DEFAULT_DEVICE_PLATFORM} (default)
    tags:                     # Optional key-value tags
      role: edge""",
        ),
        TemplateSection(
            key="git_repositories",
            model=SINGLE_YAML_SECTION_MODELS["git_repositories"],
            example=f"""\
# Git repository connections for flow export/import from Git
# Secret references are resolved at runtime by workers
git_repositories:
  - name: infra-repo          # Unique identifier (required)
    url: https://github.com/org/infra-configs.git  # Clone URL (required)
    branch: {DEFAULT_GIT_REPOSITORY_BRANCH}              # Default branch (default: {DEFAULT_GIT_REPOSITORY_BRANCH})
    auth_secret_ref: "{{{{ secret('vault://orgs/default/secrets/git/infra/token') }}}}"   # HTTPS auth token secret ref
    # ssh_key_secret_ref: "{{{{ secret('vault://orgs/default/secrets/git/infra/ssh_key') }}}}"  # SSH key secret ref (mutually exclusive with auth_secret_ref)
    sync_stale_seconds: {DEFAULT_GIT_REPOSITORY_SYNC_STALE_SECONDS}   # Cache stale threshold (default: {DEFAULT_GIT_REPOSITORY_SYNC_STALE_SECONDS}, 0 = always sync)
    # allow_insecure_url: true  # Per-repo opt-in for http:///private remotes (disables the
    #                           # SSRF guard for THIS repo only; e.g. an internal demo Gitea)""",
        ),
        TemplateSection(
            key="inventory_providers",
            model=SINGLE_YAML_SECTION_MODELS["inventory_providers"],
            example=f"""\
# External inventory providers. The provider type comes from an installed inventory
# provider plugin; GET /inventory/provider-types lists what this instance has.
# netbox and git are the first-party plugins.
# 'config' uses *_ref template strings (env / vault refs), never raw secrets.
# Imported providers can be temporarily disabled while operators verify
# credentials and connectivity.
inventory_providers:
  - name: netbox-prod         # Slug ([a-z0-9][a-z0-9_-]*)
    provider_type: netbox     # A registered provider type (see /inventory/provider-types)
    description: Production NetBox   # Optional
    enabled: false            # Default false on first import; flip on after testing
    sync_interval_seconds: 1800   # Automatic sync cadence; 0 = manual sync only (default 1800)
    delta_sync_enabled: false    # Use incremental reads when the provider supports them
    full_reconcile_interval_seconds: 86400   # Full reconciliation cadence; 0 = every sync
    step_sync_enabled: false     # Let a flow step (inventory.sync) start a sync of this provider
    # object_types: [ip_prefix, vlan]   # Types beyond devices/sites to sync; omit = every type the plugin serves
    config:
      url: https://netbox.example.invalid
      token_ref: "{{{{ env('NETBOX_TOKEN') }}}}"
  - name: git-inventory       # Slug ([a-z0-9][a-z0-9_-]*)
    provider_type: git        # A registered provider type (see /inventory/provider-types)
    enabled: false            # Default false on first import; flip on after testing
    config:
      # Portable name reference to a git_repositories entry above; resolved to the
      # target instance's repository UUID on import (never export the raw git_repo_id).
      git_repository: infra-repo
      branch: {DEFAULT_GIT_REPOSITORY_BRANCH}
      path: inventory""",
        ),
        TemplateSection(
            key="variables",
            model=SINGLE_YAML_SECTION_MODELS["variables"],
            example="""\
# Global variables resolved via {{ vars.NAME }}
variables:
  - name: DEFAULT_TIMEOUT     # Variable name (letters, digits, underscore)
    value: 300                 # Supports string/int/bool/float/list/dict
    description: Default timeout for operations""",
        ),
        TemplateSection(
            key="notification_destinations",
            model=SINGLE_YAML_SECTION_MODELS["notification_destinations"],
            example="""\
# Notification destinations define where to send alerts.
# 'type' is a base transport (email, shoutrrr, outgoing_webhook) or any
# installed preset destination type (e.g. discord, slack, teams_power_automate);
# preset types carry their own friendly config fields and are validated against
# the notification registry on import.
notification_destinations:
  - name: ops-shoutrrr        # Raw base transport (arbitrary Shoutrrr URL)
    type: shoutrrr
    enabled: true             # Whether destination is active (default: true)
    config_json:              # Type-specific configuration (required)
      url_secret: "{{ secret('vault://orgs/default/secrets/shoutrrr/url') }}"
      title: Hegemony
  - name: ops-discord         # Preset destination type (friendly fields)
    type: discord
    enabled: true
    config_json:
      token: "{{ secret('vault://orgs/default/secrets/discord/token') }}"
      webhook_id: "123456789\"""",
        ),
        TemplateSection(
            key="flows",
            model=SINGLE_YAML_SECTION_MODELS["flows"],
            example="""\
# Flows define automation workflows
flows:
  - name: Simple Check
    description: Basic connectivity check flow
    tags:                     # Optional key-value tags; the flow list groups by them
      team: netops
      risk: low
    pinned: true              # Pin to the top of the flow list for everyone
    manual_runs_enabled: false  # Automation-only: a schedule, a webhook or another
                                # flow's Run Flow step may start it; nobody by
                                # hand, except an admin forcing one audited run
    definition:
      schema_version: 1
      form:
        nodes:
          - id: interface
            kind: field
            position_x: 80
            position_y: 80
            data:
              field_id: interface
              field_type: core.text
              label: Interface
              required: true
              default_value: GigabitEthernet0/1
              description: Interface to check
          - id: device
            kind: field
            position_x: 320
            position_y: 80
            data:
              field_id: device
              field_type: inventory.device
              label: Primary target device
              required: true
              config:
                role: default
                multiple: false
                option_source:
                  kind: inventory.devices
        edges: []
    # Optional Git link. Naming a git_repositories entry above puts the flow
    # under version control; sync_mode 'readonly' also makes it uneditable in
    # the UI.
    git_repository: infra-repo
    git_path: flows/simple-check.yaml
    git_branch: main
    sync_mode: synced         # synced | readonly | detached
    auto_commit: true         # Push each commit of the flow automatically
    # Notification subscriptions can be written inline here instead of in the
    # flow_subscriptions section below; both forms are accepted.
    notifications:
      - destination: ops-discord
        event: run.failed
        enabled: true
        filters_json: {}""",
        ),
        TemplateSection(
            key="flow_defaults",
            example=(
                "# Root-level defaults merged into every flow's nodes and edges on import, so\n"
                "# the definitions above only need to carry what differs. These are the\n"
                "# platform's current defaults, which is exactly what an export emits; an\n"
                "# explicit field on a node always wins. An export also leaves out any other\n"
                "# field at its default and writes whole-number canvas positions without\n"
                '# ".0", so a flow exports the same whether it was imported or saved.\n'
                "# Omit the section to use the platform defaults.\n" + _flow_defaults_block()
            ),
        ),
        TemplateSection(
            key="flow_attachments",
            model=FlowAttachmentBundle,
            example="""\
# Flow attachments (scripts, templates, configs)
flow_attachments:
  - flow: Simple Check        # Flow name reference
    filename: scripts/check.py  # Filename (path-like ok)
    content: |                 # File content (text)
      #!/usr/bin/env python3
      print("hello")
    # Where this file lives when the flow is Git-linked
    git_repository: infra-repo
    git_file_path: flows/simple-check/scripts/check.py""",
        ),
        TemplateSection(
            key="schedules",
            model=SINGLE_YAML_SECTION_MODELS["schedules"],
            example="""\
# Schedules trigger flow runs on a schedule
# Note: schedules are imported as DISABLED for safety
schedules:
  - name: nightly-check       # Unique identifier (required)
    flow: Simple Check        # Flow name reference (required)
    schedule_type: recurring  # one_time or recurring (required)
    cron_expression: "0 2 * * *"  # Cron for recurring
    # interval_seconds: 3600  # Alternative to cron for recurring (minimum 60)
    # run_at: 2026-01-01T02:00:00Z  # Required for schedule_type: one_time
    timezone: UTC             # IANA timezone (default: UTC)
    related_targets:          # Device targets per flow role
      default:
        - name: router-1      # A local device: no inventory
        - inventory: netbox-prod  # A provider's device: the provider's name
          name: core-r1
    params: {}                # Optional run parameters
    enabled: true             # Whether schedule is active""",
        ),
        TemplateSection(
            key="webhooks",
            model=SINGLE_YAML_SECTION_MODELS["webhooks"],
            example="""\
# Webhook endpoints for inbound triggers
# Auth material travels as secret_ref (a secret NAME); secret values and path
# tokens are never exported. The first import assigns a path token; later
# imports keep it, so the endpoint URL survives updates.
webhooks:
  - name: github-deploy       # Unique identifier (required)
    description: GitHub deploy webhook
    flow: Simple Check        # Flow name reference (required)
    auth_mode: hmac_sha256    # hmac_sha256, hmac_sha512 (NetBox's signature) or bearer
    secret_ref: github-webhook-hmac  # Secret holding the signing key / bearer token
    replay_window_seconds: 300
    rate_limit_per_minute: 60
    # flow_version: 3         # Pin to one committed version; omit to use the latest
    allowed_source_ips:       # Optional allowlist (CIDR or plain address)
      - 203.0.113.0/24
    payload_mapping: {}       # Optional map from request payload to flow parameters
    enabled: true""",
        ),
        TemplateSection(
            key="flow_subscriptions",
            model=SINGLE_YAML_SECTION_MODELS["flow_subscriptions"],
            example="""\
# Flow notification subscriptions bind destinations to flow events
flow_subscriptions:
  - flow: Simple Check        # Flow name reference (required)
    destination: ops-discord  # Destination name reference (required)
    event: run.failed         # Event type (see the notification event vocabulary)
    enabled: true             # Whether subscription is active (default: true)
    filters_json: {}          # Optional event filters""",
        ),
        TemplateSection(
            key="permission_overrides",
            model=SINGLE_YAML_SECTION_MODELS["permission_overrides"],
            example="""\
# Route permission overrides: pin one method and path to a policy, overriding
# the route's action (and any action-level override below).
permission_overrides:
  - method: POST
    path: /runs
    policy: operator         # A policy from actions.yaml, or 'disabled' to switch it off""",
        ),
        TemplateSection(
            key="permission_action_overrides",
            model=SINGLE_YAML_SECTION_MODELS["permission_action_overrides"],
            example="""\
# Action permission overrides: reallocate a whole resource:verb action to a
# policy; every route of the action follows unless a route override above
# pins it. Structural (public/internal/custom) actions cannot be overridden,
# and 'disabled' switches an action off for every caller until another policy
# is assigned (the actions the console needs to recover refuse it).
permission_action_overrides:
  - action: run:trigger      # An action key from apps/api/auth/actions.yaml
    policy: admin            # A policy from actions.yaml, or 'disabled'""",
        ),
        TemplateSection(
            key="permission_step_up_overrides",
            model=SINGLE_YAML_SECTION_MODELS["permission_step_up_overrides"],
            example="""\
# Step-up authentication overrides: whether an action asks for a recent
# sign-in, in place of what actions.yaml declares. true asks on every route of
# the action that changes something (and refuses access tokens and service
# accounts there); false asks on none. permission:manage and actions whose
# policy signs nobody in (public/internal/custom) cannot be switched.
permission_step_up_overrides:
  - action: secret:manage    # An action key from apps/api/auth/actions.yaml
    required: true           # true or false""",
        ),
        TemplateSection(
            key="platform_settings",
            model=SINGLE_YAML_SECTION_MODELS["platform_settings"],
            example="""\
# Platform settings changed under Settings -> Platform Configuration: each value
# wins over the environment variable in every process. Only settings the page
# marks editable can be set, never a secret, and a value is checked together
# with every other setting before it is stored. Platform admins only.
platform_settings:
  - key: maintenance_run_event_retention_days   # HEGEMONY_ name, lower case
    value: 30""",
        ),
        TemplateSection(
            key="platform_sync_profiles",
            model=SINGLE_YAML_SECTION_MODELS["platform_sync_profiles"],
            example=f"""\
# Platform sync profiles: the profiles that export this platform's configuration
# to a Git repository. A profile only exports; Git never applies configuration
# back to the platform. Exporting the profiles is what lets a restored instance
# keep exporting without being reconfigured by hand. They are also part of
# Platform Sync's default "all families" export; add platform_sync_profile to
# excluded_families when a particular profile should omit these definitions.
platform_sync_profiles:
  - name: prod-backup        # Unique identifier (required)
    description: Nightly configuration backup
    git_repository: infra-repo  # Name reference to a git_repositories entry above
    branch: {DEFAULT_GIT_REPOSITORY_BRANCH}
    base_path: platform/prod    # Directory within the repository
    enabled: true
    schedule_enabled: true
    schedule_interval_seconds: 3600  # Required when schedule_enabled is true (minimum 60)
    included_families:       # Empty means every supported family
      - flow
      - site
      - device
    excluded_families: []    # Must not overlap included_families""",
        ),
    )


@lru_cache(maxsize=1)
def build_yaml_schema_template() -> str:
    """Render the full template: generated header, then every section in order."""
    sections = _sections()

    spec_keys = [section.key for section in sections]
    envelope_keys = set(_SECTION_BY_FAMILY.values()) | {
        "organization",
        "organizations",
        "flow_attachments",
        "flow_defaults",
    }
    missing = envelope_keys - set(spec_keys)
    stale = set(spec_keys) - envelope_keys
    if missing or stale:
        raise RuntimeError(
            "Template specs out of step with the import envelope - "
            f"missing: {sorted(missing)}, stale: {sorted(stale)}. "
            "Update _sections() in apps/api/services/config_exchange_template.py."
        )

    parts = [
        f"# Hegemony Import/Export Schema (v{CURRENT_SCHEMA_VERSION})",
        "# ==========================================",
        _import_order_comment(),
        "# Upsert by 'name' field - existing items are updated, new items are created.",
        "",
        f"schema_version: {CURRENT_SCHEMA_VERSION}",
        "# exported_at is set automatically on export (ISO-8601 UTC timestamp)",
        "",
    ]
    for section in sections:
        parts.append(section.example)
        if section.model is not None:
            parts.extend(_stub_lines(section.model, section.example))
        parts.append("")
    return "\n".join(parts)
