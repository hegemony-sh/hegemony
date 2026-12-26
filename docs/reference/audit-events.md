<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

<!-- GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate. Sources: apps/api/audit_coverage.yaml, apps/api/audit_coverage.py, extensions/registry/src/hegemony_registry/permissions.py -->

# Audit Events

Which API routes write an entry to the [audit log](../features/audit-log.md), and with what. Every route that can change state (POST, PUT, PATCH, DELETE) is classified in `apps/api/audit_coverage.yaml`; the test suite fails when a route is missing from it or an entry names a route that no longer exists, and the *known gaps* list may only shrink. Values come from the [vocabulary reference](vocabulary.md).

## Audited routes

*Snapshot* says which states the entry records: the object before the change, after it, both (an update, so the entry carries a field-level diff), or none (the entry's details describe the event instead). Mixed means the route emits entries with different snapshot shapes. Resource types and actions list all entries a route may emit, including secondary objects such as a webhook's started run or the objects changed by configuration import/apply. For a route emitting several kinds of entry, snapshots vary by event: operation summaries have none, creates have after-state, deletes have before-state, and updates can have both.

| Method | Path | Resource type | Actions | Snapshot |
| --- | --- | --- | --- | --- |
| `POST` | `/binary-artifacts/bulk-delete` | `binary_artifact` | `purge` | both |
| `DELETE` | `/binary-artifacts/{artifact_id}` | `binary_artifact` | `purge` | both |
| `POST` | `/file-repositories/ensure-default` | `file_repository` | `create` | after |
| `POST` | `/file-repositories/{file_repository_id}/folders` | `file_repository_folder` | `create` | after |
| `POST` | `/file-repositories/{file_repository_id}/folders/rename` | `file_repository_folder` | `rename` | both |
| `DELETE` | `/file-repositories/{file_repository_id}/folders` | `file_repository_folder` | `delete` | before |
| `POST` | `/files/{file_id}/move` | `stored_file` | `move` | both |
| `PATCH` | `/files/{file_id}` | `stored_file` | `update` | both |
| `POST` | `/audit-logs/cleanup` | `audit_log` | `prune` | none |
| `POST` | `/api-tokens` | `personal_access_token` | `create` | after |
| `DELETE` | `/api-tokens/by-user/{username}` | `personal_access_token` | `revoke` | none |
| `DELETE` | `/api-tokens/{token_id}` | `personal_access_token` | `revoke` | none |
| `POST` | `/approvals/{approval_id}/decision` | `approval` | `approve`, `reject`, `decide` | mixed |
| `POST` | `/approvals/{approval_id}/override` | `approval` | `approve`, `reject`, `decide` | mixed |
| `POST` | `/config-exchange/operations` | `config_exchange`, `secret`, `site`, `device`, `flow`, `notification_destination`, `flow_notification_subscription`, `variable`, `schedule`, `webhook_endpoint`, `flow_attachment`, `git_repository`, `inventory_provider_config`, `permission_override`, `permission_action_override`, `permission_step_up_override`, `platform_setting` | `import`, `apply`, `create`, `update`, `delete` | mixed |
| `POST` | `/devices` | `device` | `create` | after |
| `POST` | `/devices/bulk/delete` | `device` | `soft_delete` | before |
| `POST` | `/devices/bulk/permanent` | `device` | `permanent_delete` | before |
| `POST` | `/devices/bulk/restore` | `device` | `restore` | after |
| `DELETE` | `/devices/{device_id}` | `device` | `soft_delete` | before |
| `PUT` | `/devices/{device_id}` | `device` | `update` | both |
| `PATCH` | `/devices/{device_id}/overlay` | `device` | `annotate` | both |
| `POST` | `/devices/{device_id}/duplicate` | `device` | `duplicate` | after |
| `DELETE` | `/devices/{device_id}/permanent` | `device` | `permanent_delete` | before |
| `POST` | `/devices/{device_id}/restore` | `device` | `restore` | after |
| `POST` | `/file-repositories` | `file_repository` | `create` | after |
| `DELETE` | `/file-repositories/{file_repository_id}` | `file_repository` | `delete` | before |
| `PATCH` | `/file-repositories/{file_repository_id}` | `file_repository` | `update` | both |
| `POST` | `/registry-credentials` | `registry_credential` | `create` | after |
| `PATCH` | `/registry-credentials/{credential_id}` | `registry_credential` | `update` | both |
| `DELETE` | `/registry-credentials/{credential_id}` | `registry_credential` | `delete` | before |
| `POST` | `/ssh-host-keys` | `ssh_host_key` | `create` | after |
| `DELETE` | `/ssh-host-keys/{key_id}` | `ssh_host_key` | `delete` | before |
| `PUT` | `/ssh-host-keys/policy` | `organization` | `update` | both |
| `POST` | `/ssh-host-keys/accept` | `ssh_host_key` | `update` | both |
| `POST` | `/ssh-host-keys/exemptions` | `ssh_host_key_exemption` | `create` | after |
| `DELETE` | `/ssh-host-keys/exemptions/{exemption_id}` | `ssh_host_key_exemption` | `delete` | before |
| `POST` | `/trusted-cas` | `trusted_ca` | `create` | after |
| `PATCH` | `/trusted-cas/{ca_id}` | `trusted_ca` | `update` | both |
| `DELETE` | `/trusted-cas/{ca_id}` | `trusted_ca` | `delete` | before |
| `POST` | `/internal/runs/{run_id}/ssh-host-keys/learn` | `ssh_host_key` | `create`, `update`, `access` | after |
| `POST` | `/internal/runs/{run_id}/ssh-host-keys/mismatch` | `ssh_host_key` | `access` | none |
| `POST` | `/file-repositories/{file_repository_id}/files/import` | `stored_file` | `import` | after |
| `POST` | `/file-repositories/{file_repository_id}/files/upload` | `stored_file` | `upload`, `restore` | mixed |
| `PATCH` | `/file-repositories/{file_repository_id}/uploads/{upload_id}` | `stored_file` | `upload`, `restore` | mixed |
| `POST` | `/file-repositories/{file_repository_id}/set-default` | `file_repository` | `set_default` | both |
| `DELETE` | `/files/{file_id}` | `stored_file` | `permanent_delete` | before |
| `POST` | `/flows` | `flow` | `create` | after |
| `DELETE` | `/flows/{flow_id}` | `flow` | `soft_delete` | before |
| `PUT` | `/flows/{flow_id}` | `flow` | `update` | both |
| `PUT` | `/flows/{flow_id}/yaml` | `flow` | `update` | both |
| `POST` | `/flows/{flow_id}/attachments` | `flow_attachment` | `create` | after |
| `POST` | `/flows/{flow_id}/attachments/bulk` | `flow_attachment` | `bulk_create`, `create`, `update` | after |
| `POST` | `/flows/{flow_id}/attachments/bulk-rename` | `flow_attachment` | `bulk_rename`, `rename` | both |
| `DELETE` | `/flows/{flow_id}/attachments/folder` | `flow_attachment` | `delete` | before |
| `DELETE` | `/flows/{flow_id}/attachments/{attachment_id}` | `flow_attachment` | `delete` | before |
| `PATCH` | `/flows/{flow_id}/attachments/{attachment_id}` | `flow_attachment` | `update` | both |
| `POST` | `/flows/{flow_id}/commit` | `flow` | `commit` | none |
| `PATCH` | `/flows/{flow_id}/git` | `flow` | `link_git`, `clear_git`, `update_git`, `detach_git` | both |
| `POST` | `/flows/{flow_id}/git/detach` | `flow` | `detach_git` | both |
| `PATCH` | `/flows/{flow_id}/pin` | `flow` | `update` | both |
| `PATCH` | `/flows/{flow_id}/manual-runs` | `flow` | `update` | both |
| `DELETE` | `/flows/{flow_id}/permanent` | `flow` | `permanent_delete` | before |
| `POST` | `/flows/{flow_id}/draft` | `flow` | `update` | both |
| `POST` | `/flows/{flow_id}/duplicate` | `flow` | `duplicate` | after |
| `POST` | `/flows/{flow_id}/notifications/subscriptions` | `flow_notification_subscription` | `create` | after |
| `PATCH` | `/flows/{flow_id}/notifications/subscriptions/{subscription_id}` | `flow_notification_subscription` | `update` | both |
| `DELETE` | `/flows/{flow_id}/notifications/subscriptions/{subscription_id}` | `flow_notification_subscription` | `delete` | before |
| `POST` | `/flows/{flow_id}/push-to-git` | `flow` | `export` | none |
| `POST` | `/flows/{flow_id}/restore` | `flow` | `restore` | after |
| `POST` | `/flows/{flow_id}/restore/{version}` | `flow` | `restore` | both |
| `POST` | `/flows/{flow_id}/revert-draft` | `flow` | `restore` | both |
| `POST` | `/flows/{flow_id}/sync-from-git` | `flow` | `sync` | none |
| `POST` | `/git-repositories/{repo_id}/sync` | `git_repository` | `sync` | none |
| `POST` | `/platform-sync/profiles` | `platform_sync_profile` | `create` | after |
| `PATCH` | `/platform-sync/profiles/{profile_id}` | `platform_sync_profile` | `update` | both |
| `DELETE` | `/platform-sync/profiles/{profile_id}` | `platform_sync_profile` | `soft_delete` | both |
| `POST` | `/git-repositories` | `git_repository` | `create` | after |
| `DELETE` | `/git-repositories/{repo_id}` | `git_repository` | `soft_delete` | before |
| `PATCH` | `/git-repositories/{repo_id}` | `git_repository` | `update` | both |
| `POST` | `/hooks/{path_token}` | `webhook_endpoint`, `run` | `trigger`, `start` | mixed |
| `POST` | `/internal/schedules/{schedule_id}/trigger` | `run`, `schedule` | `start` | mixed |
| `PATCH` | `/internal/approvals/{approval_id}` | `approval` | `approve`, `reject`, `expire`, `cancel`, `update` | both |
| `POST` | `/internal/approvals/{approval_id}/external-check` | `approval` | `approve`, `reject`, `decide` | mixed |
| `POST` | `/internal/runs/{run_id}/approvals` | `approval` | `request` | after |
| `POST` | `/inventory/providers` | `inventory_provider_config` | `create` | after |
| `DELETE` | `/inventory/providers/{provider_id}` | `inventory_provider_config` | `soft_delete` | both |
| `PATCH` | `/inventory/providers/{provider_id}` | `inventory_provider_config` | `update` | both |
| `DELETE` | `/inventory/providers/{provider_id}/permanent` | `inventory_provider_config` | `permanent_delete` | before |
| `POST` | `/inventory/providers/{provider_id}/purge-inventory` | `inventory_provider_inventory` | `purge` | both |
| `POST` | `/inventory/providers/{provider_id}/restore` | `inventory_provider_config` | `restore` | both |
| `POST` | `/inventory/providers/{provider_id}/sync` | `inventory_provider_config` | `sync` | after |
| `POST` | `/inventory/providers/{provider_id}/discover` | `inventory_provider_config` | `discover` | both |
| `GET` | `/inventory/object-types` | `inventory_provider_config` | `discover` | both |
| `POST` | `/notifications/destinations` | `notification_destination` | `create` | after |
| `DELETE` | `/notifications/destinations/{destination_id}` | `notification_destination` | `soft_delete` | before |
| `PATCH` | `/notifications/destinations/{destination_id}` | `notification_destination` | `update` | both |
| `POST` | `/notifications/destinations/{destination_id}/duplicate` | `notification_destination` | `duplicate` | after |
| `DELETE` | `/notifications/destinations/{destination_id}/permanent` | `notification_destination` | `permanent_delete` | before |
| `POST` | `/notifications/destinations/{destination_id}/restore` | `notification_destination` | `restore` | both |
| `POST` | `/notifications/destinations/{destination_id}/test` | `notification_destination` | `test` | after |
| `POST` | `/orgs` | `organization` | `create` | after |
| `DELETE` | `/orgs/{org_ref}` | `organization` | `delete` | before |
| `PATCH` | `/orgs/{org_ref}` | `organization` | `update` | both |
| `POST` | `/orgs/{org_ref}/idp-mappings` | `org_idp_mapping` | `create` | after |
| `DELETE` | `/orgs/{org_ref}/idp-mappings/{mapping_id}` | `org_idp_mapping` | `delete` | before |
| `PATCH` | `/orgs/{org_ref}/idp-mappings/{mapping_id}` | `org_idp_mapping` | `update` | after |
| `POST` | `/orgs/{org_ref}/members` | `org_membership` | `create` | after |
| `DELETE` | `/orgs/{org_ref}/members/{user_id}` | `org_membership` | `delete` | before |
| `PATCH` | `/orgs/{org_ref}/members/{user_id}` | `org_membership` | `update` | both |
| `POST` | `/platform-sync/profiles/{profile_id}/export` | `platform_sync_profile` | `export` | none |
| `POST` | `/runs` | `run` | `start` | after |
| `DELETE` | `/runs/{run_id}` | `run` | `soft_delete` | before |
| `PATCH` | `/runs/{run_id}` | `run` | `update` | both |
| `POST` | `/runs/{run_id}/approvals/{approval_id}/decision` | `approval` | `approve`, `reject`, `decide` | mixed |
| `POST` | `/runs/{run_id}/cancel` | `run` | `cancel` | both |
| `POST` | `/runs/{run_id}/pause` | `run` | `pause` | both |
| `DELETE` | `/runs/{run_id}/permanent` | `run` | `permanent_delete` | before |
| `POST` | `/runs/{run_id}/restore` | `run` | `restore` | after |
| `POST` | `/runs/{run_id}/resume` | `run` | `resume` | both |
| `DELETE` | `/runs/{run_id}/step-mode` | `run` | `update` | both |
| `POST` | `/runs/{run_id}/window` | `run` | `update` | both |
| `POST` | `/runs/{run_id}/window/start-now` | `run` | `start` | both |
| `POST` | `/schedules` | `schedule` | `create` | after |
| `DELETE` | `/schedules/{schedule_id}` | `schedule` | `soft_delete` | before |
| `PATCH` | `/schedules/{schedule_id}` | `schedule` | `update` | both |
| `DELETE` | `/schedules/{schedule_id}/permanent` | `schedule` | `permanent_delete` | before |
| `POST` | `/schedules/{schedule_id}/restore` | `schedule` | `restore` | after |
| `POST` | `/schedules/{schedule_id}/run` | `run` | `start` | after |
| `POST` | `/secrets` | `secret` | `create` | after |
| `DELETE` | `/secrets/{secret_id}` | `secret` | `delete` | before |
| `PATCH` | `/secrets/{secret_id}` | `secret` | `update` | both |
| `PUT` | `/secrets/step-writes` | `organization` | `update` | both |
| `POST` | `/internal/runs/{run_id}/secrets/write` | `secret` | `create`, `update` | after |
| `POST` | `/internal/runs/{run_id}/secrets/delete` | `secret` | `delete` | before |
| `POST` | `/internal/runs/{run_id}/file-links` | `stored_file` | `access` | none |
| `POST` | `/internal/runs/{run_id}/inventory/sync` | `inventory_provider_config` | `sync` | after |
| `POST` | `/internal/runs/{run_id}/secrets/read` | `secret` | `access` | none |
| `PUT` | `/settings/platform-configuration/{key}` | `platform_setting` | `create`, `update` | both |
| `DELETE` | `/settings/platform-configuration/{key}` | `platform_setting` | `delete` | before |
| `PUT` | `/settings/extensions/{extension_id}` | `platform_extension` | `update` | both |
| `DELETE` | `/settings/permissions/actions/override` | `permission_action_override` | `delete` | before |
| `DELETE` | `/settings/permissions/actions/step-up` | `permission_step_up_override` | `delete` | before |
| `DELETE` | `/settings/permissions/override` | `permission_override` | `delete` | before |
| `PUT` | `/settings/permissions/actions/step-up` | `permission_step_up_override` | `create`, `update` | both |
| `PUT` | `/settings/permissions/actions/override` | `permission_action_override` | `create`, `update` | both |
| `PUT` | `/settings/permissions/override` | `permission_override` | `create`, `update` | both |
| `POST` | `/settings/audit-sinks` | `audit_sink` | `create` | after |
| `DELETE` | `/settings/audit-sinks/{sink_id}` | `audit_sink` | `delete` | before |
| `PATCH` | `/settings/audit-sinks/{sink_id}` | `audit_sink` | `update` | both |
| `POST` | `/settings/secrets-backends` | `secret_backend` | `create` | after |
| `DELETE` | `/settings/secrets-backends/{backend_id}` | `secret_backend` | `delete` | before |
| `PATCH` | `/settings/secrets-backends/{backend_id}` | `secret_backend` | `update` | both |
| `POST` | `/sites` | `site` | `create` | after |
| `POST` | `/sites/bulk/delete` | `site` | `soft_delete` | before |
| `POST` | `/sites/bulk/permanent` | `site` | `permanent_delete` | before |
| `POST` | `/sites/bulk/restore` | `site` | `restore` | after |
| `DELETE` | `/sites/{site_id}` | `site` | `soft_delete` | before |
| `PATCH` | `/sites/{site_id}` | `site` | `update` | both |
| `POST` | `/sites/{site_id}/duplicate` | `site` | `duplicate` | after |
| `DELETE` | `/sites/{site_id}/permanent` | `site` | `permanent_delete` | before |
| `POST` | `/sites/{site_id}/restore` | `site` | `restore` | after |
| `DELETE` | `/tf-states/{name}` | `tf_state` | `delete` | before |
| `POST` | `/tf-states/{name}/force-unlock` | `tf_state` | `unlock` | after |
| `DELETE` | `/tf-states/{name}/lock` | `tf_state` | `unlock` | after |
| `POST` | `/tf-states/{name}/lock` | `tf_state` | `lock` | after |
| `POST` | `/tf-states/{name}/rollback` | `tf_state` | `rollback` | both |
| `POST` | `/tf-states/{name}/import` | `tf_state` | `import` | after |
| `POST` | `/tf-states/{name}/state` | `tf_state` | `update` | after |
| `GET` | `/tf-states/{name}/versions/{version}/content` | `tf_state` | `export` | after |
| `GET` | `/platform/access-review` | `user` | `export` | none |
| `POST` | `/variables` | `variable` | `create` | after |
| `DELETE` | `/variables/{variable_id}` | `variable` | `soft_delete` | before |
| `PATCH` | `/variables/{variable_id}` | `variable` | `update` | both |
| `DELETE` | `/variables/{variable_id}/permanent` | `variable` | `permanent_delete` | before |
| `POST` | `/variables/{variable_id}/restore` | `variable` | `restore` | after |
| `POST` | `/webhooks` | `webhook_endpoint` | `create` | after |
| `DELETE` | `/webhooks/{webhook_id}` | `webhook_endpoint` | `soft_delete` | before |
| `PATCH` | `/webhooks/{webhook_id}` | `webhook_endpoint` | `update` | both |
| `DELETE` | `/webhooks/{webhook_id}/permanent` | `webhook_endpoint` | `permanent_delete` | before |
| `POST` | `/webhooks/{webhook_id}/restore` | `webhook_endpoint` | `restore` | after |
| `POST` | `/webhooks/{webhook_id}/rotate-secret` | `webhook_endpoint` | `rotate` | both |
| `DELETE` | `/images/repository` | `container_image` | `delete` | before |
| `DELETE` | `/images/repository/tag` | `container_image` | `delete` | before |
| `DELETE` | `/platform/images/repository` | `container_image` | `delete` | before |
| `DELETE` | `/platform/images/repository/tag` | `container_image` | `delete` | before |
| `POST` | `/images/transfers/upload` | `container_image` | `import` | after |
| `POST` | `/platform/images/transfers/upload` | `container_image` | `import` | after |
| `GET` | `/images/repository/archive` | `container_image` | `export` | after |
| `GET` | `/platform/images/repository/archive` | `container_image` | `export` | after |
| `PUT` | `/platform/images/retention` | `container_image_retention` | `update` | both |
| `POST` | `/platform/images/retention/run` | `container_image_retention` | `trigger` | after |

## Exempt routes

Routes that change nothing durable, or whose effects another record already captures (run events, monitor samples). Each carries its reason.

| Method | Path | Reason |
| --- | --- | --- |
| `POST` | `/file-repositories/{file_repository_id}/uploads` | starts a resumable upload, which holds no file yet; the chunk that finishes it audits the stored file |
| `DELETE` | `/file-repositories/{file_repository_id}/uploads/{upload_id}` | cancels a resumable upload, which never held a file; a finished upload's file stays and is deleted on its own route |
| `POST` | `/api/v1/monitor-samples/batch` | high-volume worker telemetry; the monitor samples themselves are the record |
| `POST` | `/api/v1/monitors` | worker monitor lifecycle; run_events and the monitor rows are the record |
| `PATCH` | `/api/v1/monitors/{monitor_db_id}` | worker monitor lifecycle; run_events and the monitor rows are the record |
| `POST` | `/api/v1/monitors/finalize-for-run/{run_id}` | worker monitor lifecycle; run_events and the monitor rows are the record |
| `POST` | `/api/v1/monitors/set-status-for-run/{run_id}` | worker monitor lifecycle; run_events and the monitor rows are the record |
| `POST` | `/auth/bff/ticket` | short-lived stream ticket; the stream's target resource is audited on its own routes |
| `POST` | `/binary-artifacts/bulk-download` | read-only download (POST carries the id list) |
| `POST` | `/config-exchange/operations/{correlation_id}/cancel` | always answers 409; nothing changes |
| `POST` | `/config-exchange/transfer/bundle` | read-only; builds a bundle whose import through /config-exchange/operations is audited |
| `POST` | `/file-repositories/{file_repository_id}/test-connection` | connectivity probe; only last_tested_* and last_connected_at bookkeeping changes |
| `POST` | `/registry-credentials/{credential_id}/test` | login probe; only last_connected_at bookkeeping changes |
| `POST` | `/internal/runs/{run_id}/ssh-host-keys/trust` | read-only query carried in a POST body (the keys a step checks a host against) |
| `POST` | `/files/{file_id}/download-url` | read-only presigned URL issuance |
| `POST` | `/flows/{flow_id}/interface/options` | read-only query carried in a POST body |
| `POST` | `/flows/{flow_id}/interface/preview-resolve` | read-only dry run |
| `POST` | `/flows/{flow_id}/interface/validate` | read-only validation |
| `POST` | `/flows/{flow_id}/validate` | read-only validation |
| `POST` | `/flows/{flow_id}/yaml/check` | read-only dry run |
| `POST` | `/git-repositories/{repo_id}/test-connection` | connectivity probe; only last_connected_at bookkeeping changes |
| `POST` | `/internal/maintenance/tick` | runs the maintenance jobs; each job audits its own effects |
| `PATCH` | `/internal/runs/{run_id}` | worker run lifecycle; run_events is the record |
| `POST` | `/internal/runs` | engine-spawned subflow run; the parent run's start entry and run_events are the record |
| `POST` | `/internal/runs/{run_id}/artifacts` | worker run lifecycle; run_events is the record |
| `POST` | `/internal/runs/{run_id}/artifacts/upload` | worker run lifecycle; run_events is the record |
| `POST` | `/internal/runs/{run_id}/assign-shared-worker` | worker placement bookkeeping; run_events is the record |
| `POST` | `/internal/runs/{run_id}/cancel` | engine-initiated cancellation cascade; run_events is the record (user cancellations are audited on POST /runs/{run_id}/cancel) |
| `POST` | `/internal/runs/{run_id}/events` | worker run lifecycle; run_events is the record |
| `PUT` | `/internal/runs/{run_id}/run-vars` | worker run lifecycle; run_events is the record |
| `POST` | `/internal/runs/{run_id}/step-runs` | worker run lifecycle; run_events is the record |
| `DELETE` | `/internal/runs/{run_id}/file-links/{token_id}` | revokes a step's download link early; it expires on its own and the run's end ends it anyway |
| `POST` | `/internal/runs/{run_id}/tf-state-access` | issues a step's short-lived token for one state; what the step does with it is audited on the state routes, naming the run |
| `DELETE` | `/internal/runs/{run_id}/tf-state-access/{token_id}` | revokes a step's short-lived token early; the run's end revokes it anyway |
| `POST` | `/internal/runs/{run_id}/tf-state-hold/release` | ends a run's own hold early when its apply has nothing to apply; the run's end ends it anyway, and the state's lock activity records it |
| `POST` | `/internal/runs/{run_id}/step-access` | issues a container step's short-lived access (the platform registry's token, an extension's grants); what the step pulls, caches or builds and pushes is in its run events and evidence |
| `DELETE` | `/internal/runs/{run_id}/step-access/{provider}` | revokes a container step's short-lived access early; the run's end revokes the registry's token anyway |
| `PATCH` | `/internal/step-runs/{step_run_id}` | worker run lifecycle; run_events is the record |
| `POST` | `/internal/step-runs/{step_run_id}/window-wait/settle` | worker run lifecycle; run_events is the record |
| `POST` | `/internal/runtime/env-keys` | in-process registry; nothing durable changes |
| `DELETE` | `/internal/runtime/env-keys/{worker_id}` | in-process registry; nothing durable changes |
| `POST` | `/internal/workers/heartbeat` | liveness only; nothing durable changes |
| `POST` | `/inventory/providers/{provider_id}/test-connection` | connectivity probe; only last_tested_* bookkeeping changes |
| `POST` | `/notifications/destinations/test-config` | read-only probe of a submitted config |
| `POST` | `/schedules/validate-cron` | read-only validation |
| `POST` | `/secrets/{secret_id}/duplicate` | not implemented; answers 501 |
| `POST` | `/settings/audit-sinks/{sink_id}/test` | connectivity probe; sends no audit events and nothing changes |
| `POST` | `/settings/secrets-backends/{backend_id}/test` | connectivity probe; only last_tested_* bookkeeping changes |
| `POST` | `/variable-contexts` | read-only query carried in a POST body |
| `POST` | `/variable-contexts/validate` | read-only validation |
| `POST` | `/webhooks/{webhook_id}/test` | read-only validation |
| `POST` | `/registry/token` | Always 404: tells a registry client to use GET. Changes nothing. |

## Known gaps

Routes that change state and do not record an entry yet. Each names the change that closes it; this list only shrinks.

| Method | Path | Closing change |
| --- | --- | --- |
