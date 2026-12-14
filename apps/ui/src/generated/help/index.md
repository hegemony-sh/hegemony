<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/index.md (transformed for the in-app Help drawer).
-->

# Documentation Index

Everything Hegemony documents about itself, grouped by who needs it.

Read in this order:

1. [Demo Environment](demo.md) - run Hegemony on one machine.
2. [Architecture Overview](architecture/overview.md) - how it is put together.
3. [Production Hardening](deployment/production-hardening.md) - what to change before it serves anyone.

## Start Here

- [Demo Environment](demo.md)
- [Glossary](glossary.md)

## Using Hegemony

Task-shaped guides to the screens in the application. Read these if you are running flows rather than deploying or extending the platform. They are also what the in-app help drawer shows.

- [API Tokens](guides/api-tokens.md)
- [Approvals](guides/approvals.md)
- [Approving Changes in Jira](guides/jira-approvals.md)
- [Approving Changes in ServiceNow](guides/servicenow-approvals.md)
- [Binary Artifacts](guides/binary-artifacts.md)
- [Building Flows](guides/flows.md)
- [Configuration Exchange](guides/configuration-exchange.md)
- [Devices](guides/devices.md)
- [File Repositories](guides/file-repositories.md)
- [Home Dashboard](guides/home.md)
- [Installed Plugins](guides/plugins.md)
- [Inventory Providers](guides/inventory-providers.md)
- [Organizations](guides/organizations.md)
- [Platform Environment Variables](guides/flow-environment-variables.md)
- [Provider Inventory](guides/inventory-objects.md)
- [Running Flows](guides/runs.md)
- [Sites](guides/sites.md)
- [Variables](guides/variables.md)

## Features in Depth

How individual subsystems behave, including the parts you configure once and the semantics you need when a feature surprises you.

- [Audit Log](features/audit-log.md)
- [Connectivity Monitors](features/connectivity-monitor.md)
- [Container Registries](features/container-registries.md)
- [Extensions](features/extensions.md)
- [External Approvals](features/external-approvals.md)
- [File Repository Storage and Connections](features/file-repositories.md)
- [Flow Interface Builder](features/flow-interface-builder.md)
- [Flow Run Limits](features/run-limits.md)
- [Git Integration](features/git-integration.md)
- [Internal Maintenance Jobs](features/maintenance.md)
- [Internal OpenBao Lifecycle](features/openbao-internal.md)
- [Maintenance Windows](features/maintenance-windows.md)
- [Managed Terraform and OpenTofu State](features/terraform-state.md)
- [Manual Run Control](features/manual-run-control.md)
- [Notifications](features/notifications.md)
- [Platform Configuration](features/platform-configuration.md)
- [SSH Host Keys](features/ssh-host-keys.md)
- [Schedules](features/schedules.md)
- [Secrets Management](features/secrets.md)
- [Step Mode](features/step-mode.md)
- [Trusted CAs](features/trusted-cas.md)
- [Webhooks](features/webhooks.md)

## Reference

Generated from the code on every change - environment variables, route permissions, enumerations, step handlers, maintenance jobs, developer commands, and the cryptography inventory. Never edited by hand.

- [Audit Events](reference/audit-events.md)
- [Configuration Exchange Format](reference/configuration-exchange.md)
- [Cryptography](reference/cryptography.md)
- [Developer Commands](reference/commands.md)
- [Environment Variables](reference/environment-variables.md)
- [Legacy SSH Algorithms](reference/legacy-ssh-algorithms.md)
- [Maintenance Jobs](reference/maintenance-jobs.md)
- [Permissions (RBAC)](reference/rbac.md)
- [Permissions (RBAC)](reference/rbac.md)
- [Permissions (RBAC)](reference/rbac.md)
- [Step Handler Catalog](reference/step-handlers.md)
- [Vocabulary](reference/vocabulary.md)

## Architecture

How the platform is put together, for readers changing it.

- [Architecture Overview](architecture/overview.md)
- [Container Sandbox](architecture/container-sandbox.md)
- [Keycloak OIDC Authentication](architecture/auth.md)
- [Multi-Tenancy](architecture/multi-tenancy.md)
- [Schema Enforcement](architecture/schema-enforcement.md)
- [Step Output Streaming](architecture/output-streaming.md)
- [Threat Model and Risk Assessment](architecture/threat-model.md)

## Deployment

Getting a real instance up, and what to change before it serves anyone.

- [Instance Bootstrap](instance-bootstrap.md)
- [Log Shipping](deployment/log-shipping.md)
- [Personal Data Inventory](deployment/personal-data.md)
- [Production Hardening](deployment/production-hardening.md)
- [Self-Hosted Evaluation](deployment/evaluation.md)

## Operations

Runbooks and operational guidance for a running deployment.

- [Backup and Restore](operations/backup-and-restore.md)
- [Compatibility and Deprecation Policy](operations/compatibility-policy.md)
- [IdP → Organization Mapping](operations/idp-org-mapping.md)
- [Intended Use and Limitations](operations/intended-use.md)
- [Product Information Template](operations/product-information-template.md)
- [Removing Hegemony](operations/removal.md)
- [Temporal Admin Access](operations/temporal-admin-access.md)
- [Temporal Retention & History Limits](operations/temporal-history-limits.md)
- [Upgrading Temporal](operations/temporal-upgrade.md)

## Development

Conventions, tooling, and design records for contributors.

- [AI-Assisted Development](development/ai-assisted-development.md)
- [Audit Logging](development/audit-logging.md)
- [Compatibility Rules](development/compatibility.md)
- [Database Migrations](development/migrations.md)
- [Documentation System](development/documentation-system.md)
- [Extension Development](development/extensions.md)
- [Flow End-to-End Tests](development/flow-e2e-tests.md)
- [Fuzzing](development/fuzzing.md)
- [Inventory Plugin Development](development/inventory-plugins.md)
- [Performance Testing](development/performance-testing.md)
- [Personal Access Tokens (PATs)](development/api-tokens.md)
- [Release Process](development/release-process.md)
- [Software Bill of Materials](development/sbom.md)
- [UI Design System](development/ui-design-system.md)
- [UI Quality Tooling](development/ui-quality.md)
