// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Re-exports from generated OpenAPI types.
 *
 * This is the SINGLE SOURCE OF TRUTH for type names across the UI.
 * All components should import from here, not from api-types.ts directly.
 *
 * Schema names now match across DB, Backend, API, and UI:
 * - Device, Site, FlowDefinition, Run, StepRun, etc.
 * - Request types: EntityCreate, EntityUpdate
 */

import type { components, operations } from './generated/api-types';

// ============================================================
// Type aliases - now using clean names that match backend
// ============================================================

// --- Secrets (backend-stored) ---
export type SecretRead = components['schemas']['SecretRead'];
export type SecretCreate = components['schemas']['SecretCreate'];
export type SecretUpdate = components['schemas']['SecretUpdate'];
export type SecretBackendInfo = components['schemas']['SecretBackendInfo'];
export type SecretBackendRead = components['schemas']['SecretBackendRead'];
export type SecretBackendCreate = components['schemas']['SecretBackendCreate'];
export type SecretBackendUpdate = components['schemas']['SecretBackendUpdate'];
export type SecretBackendTypeInfo = components['schemas']['SecretBackendTypeInfo'];
export type SecretBackendTypesResponse = components['schemas']['SecretBackendTypesResponse'];
export type StepHandlerTypeInfo = components['schemas']['StepHandlerTypeInfo'];
export type StepHandlerTypesResponse = components['schemas']['StepHandlerTypesResponse'];
export type StepTagKeySuggestion = components['schemas']['StepTagKeySuggestion'];
export type StepTagSuggestionsResponse = components['schemas']['StepTagSuggestionsResponse'];
export type StepHandlerDocResponse = components['schemas']['StepHandlerDocResponse'];
export type SecretBackendItemsResponse = components['schemas']['SecretBackendItemsResponse'];
export type SecretBackendTestResponse = components['schemas']['SecretBackendTestResponse'];
export type DiscoveredSecretItem = components['schemas']['DiscoveredSecretItem'];
export type DiscoveredSecretsResponse = components['schemas']['DiscoveredSecretsResponse'];
export type StepSecretWritePolicyRead = components['schemas']['StepSecretWritePolicyRead'];
export type StepSecretWritePolicyUpdate = components['schemas']['StepSecretWritePolicyUpdate'];

// --- Managed Terraform/OpenTofu state (metadata only, never the content) ---
export type TfStateRead = components['schemas']['TfStateRead'];
export type TfStateLock = components['schemas']['TfStateLock'];
export type TfStateHold = components['schemas']['TfStateHold'];
export type TfStateVersionRead = components['schemas']['TfStateVersionRead'];
export type TfStateRollbackRequest = components['schemas']['TfStateRollbackRequest'];
export type TfStateEventRead = components['schemas']['TfStateEventRead'];

// --- Environment variable discovery (names only, never values) ---
export type EnvironmentVariableEntry = components['schemas']['EnvironmentVariableEntry'];
export type WorkerEnvironmentReport = components['schemas']['WorkerEnvironmentReport'];
export type EnvironmentVariablesAdminResponse =
  components['schemas']['EnvironmentVariablesAdminResponse'];

// --- Platform configuration (every setting, secrets masked) ---
export type PlatformSettingRead = components['schemas']['PlatformSettingRead'];
export type PlatformSettingGroup = components['schemas']['PlatformSettingGroup'];
export type PlatformConfigurationResponse = components['schemas']['PlatformConfigurationResponse'];
export type PlatformSettingUpdate = components['schemas']['PlatformSettingUpdate'];
export type PlatformSettingProblem = components['schemas']['PlatformSettingProblem'];

// --- Maintenance jobs admin view ---
export type MaintenanceJobHealth = components['schemas']['MaintenanceJobHealth'];
export type MaintenanceJobStatus = components['schemas']['MaintenanceJobStatus'];
export type MaintenanceJobRead = components['schemas']['MaintenanceJobRead'];
export type MaintenanceJobsResponse = components['schemas']['MaintenanceJobsResponse'];

// --- Platform Sync (export to Git) ---
export type PlatformSyncProfileListItem = components['schemas']['PlatformSyncProfileListItem'];
export type PlatformSyncProfileRead = components['schemas']['PlatformSyncProfileRead'];
export type PlatformSyncProfileCreate = components['schemas']['PlatformSyncProfileCreate'];
export type PlatformSyncProfileUpdate = components['schemas']['PlatformSyncProfileUpdate'];
export type PlatformSyncRunListItem = components['schemas']['PlatformSyncRunListItem'];
export type PlatformSyncRunRead = components['schemas']['PlatformSyncRunRead'];
export type PlatformSyncOperationResponse = components['schemas']['PlatformSyncOperationResponse'];
export type PlatformSyncResourceFamily = components['schemas']['PlatformSyncResourceFamily'];
export type PlatformSyncRunStatus = components['schemas']['PlatformSyncRunStatus'];
export type PlatformSyncOperation = components['schemas']['PlatformSyncOperation'];
export type PlatformSyncTriggerSource = components['schemas']['PlatformSyncTriggerSource'];

// --- Variables ---
export type Variable = components['schemas']['VariableRead'];
export type VariableCreate = components['schemas']['VariableCreate'];
export type VariableUpdate = components['schemas']['VariableUpdate'];

// --- Bulk resource actions ---
export type BulkResourceActionRequest = components['schemas']['BulkResourceActionRequest'];
export type BulkResourceActionResult = components['schemas']['BulkResourceActionResult'];
export type BulkResourceActionResponse = components['schemas']['BulkResourceActionResponse'];

// --- Sites ---
export type Site = components['schemas']['Site'];
export type SiteCreate = components['schemas']['SiteCreate'];
export type SiteUpdate = components['schemas']['SiteUpdate'];
export type SiteTreeNode = components['schemas']['SiteTreeNode'];

// --- Devices ---
export type Device = components['schemas']['Device'];
export type DeviceCreate = components['schemas']['DeviceCreate'];
export type DeviceUpdate = components['schemas']['DeviceUpdate'];
export type DeviceOverlayUpdate = components['schemas']['DeviceOverlayUpdate'];
export type DeviceListResponse = components['schemas']['DeviceListResponse'];
export type DeviceSelectionResponse = components['schemas']['DeviceSelectionResponse'];
export type DeviceAccessConfig = NonNullable<Device['access_config']>;
export type TagFilters = components['schemas']['TagFilters'];
export type DeviceSearchParams = NonNullable<
  operations['search_devices_devices_search_get']['parameters']['query']
> & {
  limit?: number;
};

// --- Inventory Providers ---
export type InventoryProviderTypeInfo = components['schemas']['InventoryProviderTypeInfo'];
export type InventoryProviderTypesResponse =
  components['schemas']['InventoryProviderTypesResponse'];
export type InventoryProviderConfigCreate = components['schemas']['InventoryProviderConfigCreate'];
export type InventoryProviderConfigUpdate = components['schemas']['InventoryProviderConfigUpdate'];
export type InventoryProviderConfigRead = components['schemas']['InventoryProviderConfigRead'];
export type InventoryProviderConfigListResponse =
  components['schemas']['InventoryProviderConfigListResponse'];
export type InventoryProviderInventorySummary =
  components['schemas']['InventoryProviderInventorySummary'];
export type InventoryProviderInventorySummaryListResponse =
  components['schemas']['InventoryProviderInventorySummaryListResponse'];
export type InventoryProviderInventoryPurgeResponse =
  components['schemas']['InventoryProviderInventoryPurgeResponse'];
export type InventoryObjectTypeManifest = components['schemas']['InventoryObjectTypeManifest'];
export type InventoryObjectTypesResponse = components['schemas']['InventoryObjectTypesResponse'];
export type InventoryObjectTypeCountsResponse =
  components['schemas']['InventoryObjectTypeCountsResponse'];
export type InventoryObjectRead = components['schemas']['InventoryObjectRead'];
export type InventoryObjectListResponse = components['schemas']['InventoryObjectListResponse'];
export type InventoryReferencedBy = components['schemas']['InventoryReferencedBy'];
export type InventoryReferenceGroup = components['schemas']['InventoryReferenceGroup'];
export type InventoryReferencingObject = components['schemas']['InventoryReferencingObject'];
export type InventoryReferencingListResponse =
  components['schemas']['InventoryReferencingListResponse'];
export type InventoryObjectListParams = NonNullable<
  operations['list_inventory_objects_inventory_objects__object_type__get']['parameters']['query']
> & {
  filters?: Record<string, string>;
};
export type InventoryPluginInfo = components['schemas']['InventoryPluginInfo'];
export type InventoryPluginsResponse = components['schemas']['InventoryPluginsResponse'];

// --- Installed plugins overview (all entry-point groups) ---
export type InstalledPluginInfo = components['schemas']['InstalledPluginInfo'];
export type InstalledPluginTypeInfo = components['schemas']['InstalledPluginTypeInfo'];
export type InstalledPluginGroup = components['schemas']['InstalledPluginGroup'];
export type InstalledPluginsResponse = components['schemas']['InstalledPluginsResponse'];

// --- Extensions (optional platform parts shipped as their own packages) ---
export type ExtensionRead = components['schemas']['ExtensionRead'];
export type ExtensionListResponse = components['schemas']['ExtensionListResponse'];
export type ExtensionPageRead = components['schemas']['ExtensionPageRead'];
export type ExtensionPageColumnRead = components['schemas']['ExtensionPageColumnRead'];
export type ExtensionPageInputRead = components['schemas']['ExtensionPageInputRead'];
export type ExtensionPageLinkRead = components['schemas']['ExtensionPageLinkRead'];
export type ExtensionPageActionRead = components['schemas']['ExtensionPageActionRead'];
export type ExtensionMenuItemRead = components['schemas']['ExtensionMenuItemRead'];
export type ExtensionAdminRead = components['schemas']['ExtensionAdminRead'];
export type ExtensionAdminListResponse = components['schemas']['ExtensionAdminListResponse'];
export type ExtensionUpdate = components['schemas']['ExtensionUpdate'];
export type InventoryProviderTestResponse = components['schemas']['InventoryProviderTestResponse'];
export type InventoryProviderDiscoveryResponse =
  components['schemas']['InventoryProviderDiscoveryResponse'];
export type InventorySyncHistoryItem = components['schemas']['InventorySyncHistoryItem'];
export type InventoryProviderSyncTriggerResponse =
  components['schemas']['InventoryProviderSyncTriggerResponse'];
export type InventoryProviderSyncHistoryResponse =
  components['schemas']['InventoryProviderSyncHistoryResponse'];

// --- Flows ---
export type FlowDefinition = components['schemas']['FlowDefinition'];
export type FlowDefinitionListItem = components['schemas']['FlowDefinitionListItem'];
export type FlowDefinitionCreate = components['schemas']['FlowDefinitionCreate'];
export type StepPolicy = components['schemas']['StepPolicy'];
export type FlowOutputDefinition = components['schemas']['FlowOutputDefinition'];
export type FlowRunLimits = components['schemas']['FlowRunLimits'];
export type FlowManualRunsUpdate = components['schemas']['FlowManualRunsUpdate'];
export type FlowEgressPolicy = components['schemas']['FlowEgressPolicy'];
export type FlowNetworkPolicy = components['schemas']['FlowNetworkPolicy'];
export type FlowOutputType = FlowOutputDefinition['type'];
export type FlowLaunchContract = components['schemas']['FlowLaunchContract'];

// --- Flow Versions ---
export type FlowVersionSummary = components['schemas']['FlowVersionSummary'];
export type FlowVersionDetail = components['schemas']['FlowVersionDetail'];
export type FlowVersionComparison = components['schemas']['FlowVersionComparison'];
export type FlowCommitRequest = components['schemas']['FlowCommitRequest'];
export type FlowCommitResponse = components['schemas']['FlowCommitResponse'];
export type FlowDeleteReference = components['schemas']['FlowDeleteReference'];
export type FlowDeleteConflictDetail = components['schemas']['FlowDeleteConflictDetail'];
export type FlowDeleteConflictResponse = components['schemas']['FlowDeleteConflictResponse'];

// --- Flow Graph ---
export type FlowGraphDefinition = components['schemas']['FlowGraphDefinition'];
export type FlowGraphNode = components['schemas']['FlowGraphNode'];
export type FlowGraphNodeType = components['schemas']['FlowGraphNodeType'];
export type ExecutionAffinity = components['schemas']['ExecutionAffinity'];
export type WorkerInfo = components['schemas']['WorkerInfo'];
export type FlowGraphEdge = components['schemas']['FlowGraphEdge'];
export type PortAnchor = components['schemas']['PortAnchor'];
export type EdgeWaypoint = components['schemas']['EdgeWaypoint'];
export type FlowAnnotation = components['schemas']['FlowAnnotation'];
export type FlowAnnotationColor = components['schemas']['FlowAnnotationColor'];
export type FlowGraphStats = components['schemas']['FlowGraphStats'];
export type BranchCase = components['schemas']['BranchCase'];
export type BranchMode = components['schemas']['BranchMode'];
export type DecisionOption = components['schemas']['DecisionOption'];
export type LoopMode = components['schemas']['LoopMode'];
export type LoopBodyFailurePolicy = components['schemas']['LoopBodyFailurePolicy'];
export type ParallelIterationFailurePolicy =
  components['schemas']['ParallelIterationFailurePolicy'];
export type SetVarAssignment = components['schemas']['SetVarAssignment'];

// Typed structure for definition_json (stored as JSONB in backend)
// Graph-based flow definition @contract-manual
export interface FlowDefinitionJson {
  graph: FlowGraphDefinition; // Graph definition (required)
  target_selector?: TargetSelector;
  step_timeout_seconds?: number | null;
  execution_affinity?: ExecutionAffinity;
  execution_worker?: string | null;
  /** Per-flow override of the default run-event notification templates. */
  notification_templates?: FlowNotificationTemplateOverride | null;
  /** Form interface builder authoring graph (versioned with the flow). */
  form?: InterfaceGraph | null;
  /** Named flow outputs evaluated after the flow completes. */
  outputs?: Record<string, FlowOutputDefinition>;
  /** Per-flow run admission limits (concurrency, rate, cooldown). */
  run_limits?: FlowRunLimits | null;
  /** Flow-level egress policy for container.run steps. */
  network_policy?: FlowNetworkPolicy | null;
  policy?: {
    parallel?: boolean;
    stop_on_failure?: boolean;
    max_concurrency?: number;
  };
}

// Extended FlowDefinitionListItem with typed definition_json (optional in list view) @contract-manual
export interface FlowListItemTyped extends Omit<FlowDefinitionListItem, 'definition_json'> {
  definition_json?: FlowDefinitionJson | null;
}

// Extended FlowDetail with typed definition_json @contract-manual
export interface FlowDetailTyped extends Omit<FlowDefinition, 'definition_json'> {
  definition_json: FlowDefinitionJson;
}

// Compatibility aliases for UI (migrate to canonical names)
export type Flow = FlowListItemTyped; // Use typed version
export type FlowDetail = FlowDetailTyped; // Use typed version
export type FlowCreate = FlowDefinitionCreate;

// --- Audit log ---
export type AuditLogFilterOptions = components['schemas']['AuditLogFilterOptions'];
export type AuditSinkRead = components['schemas']['AuditSinkRead'];
export type AuditSinkCreate = components['schemas']['AuditSinkCreate'];
export type AuditSinkUpdate = components['schemas']['AuditSinkUpdate'];
export type AuditSinkTypeRead = components['schemas']['AuditSinkTypeRead'];
export type AuditSinkTestResponse = components['schemas']['AuditSinkTestResponse'];

// --- Dashboard (Home page) ---
export type DashboardStats = components['schemas']['DashboardStats'];
export type DashboardRecentRun = components['schemas']['DashboardRecentRun'];
export type DashboardRunDay = components['schemas']['DashboardRunDay'];

export type DashboardMyWork = components['schemas']['DashboardMyWork'];
export type DashboardApproval = components['schemas']['DashboardApproval'];
export type DashboardUpcomingRun = components['schemas']['DashboardUpcomingRun'];

// --- Organization health (org-admin snapshot of their own tenant) ---
export type OrgHealth = components['schemas']['OrgHealth'];

// --- Platform health (admin-only deployment snapshot) ---
export type PlatformHealth = components['schemas']['PlatformHealth'];

// --- Runs ---
export type Run = components['schemas']['Run'];
export type RunListItem = components['schemas']['RunListItem'];
export type RunFilterOptions = components['schemas']['RunFilterOptions'];
export type RunDetail = components['schemas']['RunDetail'];
export type RunForkState = components['schemas']['RunForkState'];
export type RunJoinState = components['schemas']['RunJoinState'];
export type NestedRunSummary = components['schemas']['NestedRunSummary'];
export type RunDescendantRef = components['schemas']['RunDescendantRef'];
export type RunDescendantSummary = components['schemas']['RunDescendantSummary'];
export type RunTree = components['schemas']['RunTree'];
export type RunSourceInfo = components['schemas']['RunSourceInfo'];
export type RunWindowUpdateRequest = components['schemas']['RunWindowUpdateRequest'];
export type RunWindowResponse = components['schemas']['RunWindowResponse'];
export type RunMaintenanceWindow = components['schemas']['RunMaintenanceWindow'];
export type RunTreeNode = components['schemas']['RunTreeNode'];
export type CreateRunRequest = components['schemas']['RunCreate'];
export type CreateRunResponse = components['schemas']['CreateRunResponse'];

// --- Flow Attachments ---
export type FlowAttachmentRead = components['schemas']['FlowAttachmentRead'];
export type FlowAttachmentDetail = components['schemas']['FlowAttachmentDetail'];
export type FlowAttachmentCreate = components['schemas']['FlowAttachmentCreate'];
export type FlowAttachmentUpdate = components['schemas']['FlowAttachmentUpdate'];

export type BulkAttachmentCreateRequest = components['schemas']['BulkAttachmentCreateRequest'];
export type BulkAttachmentResult = components['schemas']['BulkAttachmentResult'];
export type BulkAttachmentCreateResponse = components['schemas']['BulkAttachmentCreateResponse'];

// --- Schedules ---
export type ScheduleType = components['schemas']['ScheduleType'];
export type ScheduleStatus = components['schemas']['ScheduleStatus'];
export type ScheduleListItem = components['schemas']['ScheduleListItem'];
export type ScheduleCreate = components['schemas']['ScheduleCreate'];
export type ScheduleUpdate = components['schemas']['ScheduleUpdate'];
export type Schedule = components['schemas']['Schedule'];
export type ScheduleTriggerResponse = components['schemas']['ScheduleTriggerResponse'];
// DueSchedulesResponse is internal API only - not needed by UI

// --- Webhooks ---
export type WebhookAuthMode = components['schemas']['WebhookAuthMode'];
export type WebhookEndpoint = components['schemas']['WebhookEndpoint'];
export type WebhookEndpointListItem = components['schemas']['WebhookEndpointListItem'];
export type WebhookEndpointCreate = components['schemas']['WebhookEndpointCreate'];
export type WebhookEndpointUpdate = components['schemas']['WebhookEndpointUpdate'];
export type WebhookRotateSecretRequest = components['schemas']['WebhookRotateSecretRequest'];
export type WebhookTestResponse = components['schemas']['WebhookTestResponse'];
export type WebhookDeliveryRead = components['schemas']['WebhookDeliveryRead'];
export type WebhookTriggerResponse = components['schemas']['WebhookTriggerResponse'];

// --- Approvals ---
export type ApprovalStatus = components['schemas']['ApprovalStatus'];
export type ApprovalKind = components['schemas']['ApprovalKind'];
export type ApprovalSource = components['schemas']['ApprovalSource'];
export type ApprovalRequest = components['schemas']['ApprovalRequest'];
export type ApprovalListItem = components['schemas']['ApprovalListItem'];
export type ApprovalDecisionRequest = components['schemas']['ApprovalDecisionRequest'];
export type ApprovalNodeDefaultsResponse = components['schemas']['ApprovalNodeDefaultsResponse'];
export type ApprovalProviderResponse = components['schemas']['ApprovalProviderResponse'];
export type FlowNotificationDefaultsResponse =
  components['schemas']['FlowNotificationDefaultsResponse'];
export type ApprovalNotificationTemplates = components['schemas']['ApprovalNotificationTemplates'];
export type FlowNotificationTemplateOverride =
  components['schemas']['FlowNotificationTemplateOverride'];

// --- Step Runs ---
export type StepRun = components['schemas']['StepRun'];

// --- Events & Artifacts ---
export type RunEvent = components['schemas']['RunEvent'];
export type RunArtifact = components['schemas']['RunArtifact'];
export type EventKind = components['schemas']['EventKind'];
export type ArtifactKind = components['schemas']['ArtifactKind'];
export type BinaryArtifactListItem = components['schemas']['BinaryArtifactListItem'];
export type BinaryArtifactListResponse = components['schemas']['BinaryArtifactListResponse'];

// --- Monitors ---
export type Monitor = components['schemas']['Monitor'];
export type MonitorSample = components['schemas']['MonitorSample'];
export type MonitorStatus = components['schemas']['MonitorStatus'];
export type MonitorCheckId = components['schemas']['MonitorCheckId'];
export type MonitorListResponse = components['schemas']['MonitorListResponse'];
export type MonitorSamplesResponse = components['schemas']['MonitorSamplesResponse'];
export type ResolvedTarget = components['schemas']['ResolvedTarget'];

// UI-only: Typed metrics structure (backend returns dict[str, Any]) @contract-manual
export interface MonitorSampleMetrics {
  rtt_ms?: number;
  rtt_min_ms?: number;
  rtt_max_ms?: number;
  rtt_mdev_ms?: number;
  jitter_ms?: number;
  connect_ms?: number;
  packets_sent?: number;
  packets_received?: number;
  packet_loss_pct?: number;
  port?: number;
  [key: string]: unknown;
}

// --- Enums ---
export type RunStatus = components['schemas']['RunStatus'];
export type StepStatus = components['schemas']['StepStatus'];

// --- Validation ---
export type FlowValidation = components['schemas']['FlowValidation'];
export type FlowYamlCheck = components['schemas']['FlowYamlCheck'];
export type FlowVersioningInfo = components['schemas']['FlowVersioningInfo'];
export type FlowYamlIssue = components['schemas']['FlowYamlIssue'];
export type FlowYamlCheckRequest = components['schemas']['FlowYamlCheckRequest'];
export type FlowYamlApplyRequest = components['schemas']['FlowYamlApplyRequest'];

// --- Configuration Exchange ---
export type ConfigExchangeActorKind = components['schemas']['ConfigExchangeActorKind'];
export type ConfigExchangeLayout = components['schemas']['ConfigExchangeLayout'];
export type ConfigExchangeOperation = components['schemas']['ConfigExchangeOperation'];
export type ConfigExchangeScope = components['schemas']['ConfigExchangeScope'];
export type ConfigExchangeTransport = components['schemas']['ConfigExchangeTransport'];
export type ConfigExchangeOperationRequest =
  components['schemas']['ConfigExchangeOperationRequest'];
export type ConfigExchangeSchemaResponse = components['schemas']['ConfigExchangeSchemaResponse'];
export type ResourceFamiliesResponse = components['schemas']['ResourceFamiliesResponse'];
export type ResourceFamilyInfo = components['schemas']['ResourceFamilyInfo'];
export type ConfigExchangeOperationRecord = components['schemas']['ConfigExchangeOperationRecord'];
export type ConfigExchangeOperationListResponse =
  components['schemas']['ConfigExchangeOperationListResponse'];
export type ConfigExchangePlanStatus = components['schemas']['ConfigExchangePlanStatus'];
export type ConfigExchangePlanCounts = components['schemas']['ConfigExchangePlanCounts'];
export type FieldChange = components['schemas']['FieldChange'];
export type EntityDiff = components['schemas']['EntityDiff'];
export type ConfigExchangePlanResponse = components['schemas']['ConfigExchangePlanResponse'];
export type ConfigExchangeApplyResponse = components['schemas']['ConfigExchangeApplyResponse'];
export type ConfigExchangeTransferFlowsResponse =
  components['schemas']['ConfigExchangeTransferFlowsResponse'];
export type ConfigExchangeTransferRequest = components['schemas']['ConfigExchangeTransferRequest'];
export type ConfigExchangeTransferItem = components['schemas']['ConfigExchangeTransferItem'];
export type ConfigExchangeTransferResponse =
  components['schemas']['ConfigExchangeTransferResponse'];

/** @contract-manual — query params for /config-exchange/projection. */
export interface ConfigExchangeProjectionFilters {
  operation?: ConfigExchangeOperation | string;
  transport?: ConfigExchangeTransport | string;
  layout?: ConfigExchangeLayout | string;
  scope?: ConfigExchangeScope | string;
  status?: string;
  trigger_source?: string;
  actor?: string;
  profile_id?: string;
  flow_id?: string;
  git_repo_id?: string;
  correlation_id?: string;
  native_record_kind?: string;
  started_at_from?: string;
  started_at_to?: string;
  cursor?: string;
  limit?: number;
}

// ============================================================
// UI-only types (not in OpenAPI schema)
// These are used for local state/rendering that doesn't cross the wire.
// ============================================================

// Target selector for device resolution (embedded in definition_json) @contract-manual
export interface TargetSelector {
  type: 'devices' | 'site' | 'tags' | 'role' | 'ip' | 'and';
  device_ids?: string[];
  site_id?: string;
  include_children?: boolean;
  match?: Record<string, string>;
  role?: string;
  ip?: string;
  selectors?: TargetSelector[];
}

// ============================================================
// Notifications - now using generated OpenAPI types
// ============================================================

// Destination type is now an open string (built-in or plugin-supplied); see
// GET /notifications/destination-types for the registered set.
export type NotificationDestinationType = components['schemas']['NotificationDestination']['type'];
export type NotificationDestinationTypeInfo =
  components['schemas']['NotificationDestinationTypeInfo'];
export type NotificationDestinationTypesResponse =
  components['schemas']['NotificationDestinationTypesResponse'];
export type NotificationEvent = components['schemas']['NotificationEvent'];
export type NotificationDestination = components['schemas']['NotificationDestination'];
export type NotificationDestinationCreate = components['schemas']['NotificationDestinationCreate'];
export type NotificationDestinationUpdate = components['schemas']['NotificationDestinationUpdate'];
export type NotificationDestinationListItem =
  components['schemas']['NotificationDestinationListItem'];
export type NotificationTestResult = components['schemas']['NotificationTestResult'];
export type FlowNotificationSubscription = components['schemas']['FlowNotificationSubscription'];
export type FlowNotificationSubscriptionCreate =
  components['schemas']['FlowNotificationSubscriptionCreate'];
export type FlowNotificationSubscriptionUpdate =
  components['schemas']['FlowNotificationSubscriptionUpdate'];

// ============================================================
// Re-export the full components for advanced usage
// ============================================================
export type { components, paths, operations } from './generated/api-types';

// ============================================================
// Runtime field defaults (values, not types) derived from the OpenAPI spec.
// Re-exported here so forms can seed state from a single source of truth
// without importing from generated/ directly.
// ============================================================
export { apiDefaults } from './generated/api-defaults';

// --- File Repositories (Files) ---
// Re-export from generated types
export type FileRepository = components['schemas']['FileRepository'];
export type FileRepositoryCreate = components['schemas']['FileRepositoryCreate'];
export type FileRepositoryUpdate = components['schemas']['FileRepositoryUpdate'];
export type FileRepositoryKindInfo = components['schemas']['FileRepositoryKindInfo'];
export type FileRepositoryKindsResponse = components['schemas']['FileRepositoryKindsResponse'];
export type FileRepositoryTestConnectionResult =
  components['schemas']['FileRepositoryTestConnectionResult'];
export type FileRepositoryFolder = components['schemas']['FileRepositoryFolder'];
export type FileRepositoryFolderCreate = components['schemas']['FileRepositoryFolderCreate'];
export type FileRepositoryFolderSummary = components['schemas']['FileRepositoryFolderSummary'];
export type FileRepositoryFolderRenameRequest =
  components['schemas']['FileRepositoryFolderRenameRequest'];
export type FileUsageResponse = components['schemas']['FileUsageResponse'];
export type StoredFile = components['schemas']['StoredFile'];
export type StoredFileSummary = components['schemas']['StoredFileSummary'];
export type FileUploadStatus = components['schemas']['FileUploadStatus'];
export type StoredFileUpdate = components['schemas']['StoredFileUpdate'];
export type FileImportRequest = components['schemas']['FileImportRequest'];
export type FileDownloadUrlResponse = components['schemas']['FileDownloadUrlResponse'];
export type FileMoveRequest = components['schemas']['FileMoveRequest'];

// ============================================================
// Git Repositories
// ============================================================

export type GitRepositoryRead = components['schemas']['GitRepositoryRead'];
export type GitRepositoryCreate = components['schemas']['GitRepositoryCreate'];
export type GitRepositoryUpdate = components['schemas']['GitRepositoryUpdate'];
export type RegistryCredential = components['schemas']['RegistryCredential'];
export type RegistryCredentialCreate = components['schemas']['RegistryCredentialCreate'];
export type RegistryCredentialUpdate = components['schemas']['RegistryCredentialUpdate'];
export type RegistryCredentialTestResult = components['schemas']['RegistryCredentialTestResult'];
export type TrustedCa = components['schemas']['TrustedCa'];
export type TrustedCaCreate = components['schemas']['TrustedCaCreate'];
export type TrustedCaUpdate = components['schemas']['TrustedCaUpdate'];
export type SshHostKey = components['schemas']['SshHostKeyRead'];
export type SshHostKeyPin = components['schemas']['SshHostKeyPin'];
export type SshHostKeyPolicy = components['schemas']['SshHostKeyPolicyRead'];
export type SshHostKeyMode = SshHostKeyPolicy['mode'];
export type SshHostKeyRefusal = components['schemas']['SshHostKeyRefusalRead'];
export type SshHostKeyAccept = components['schemas']['SshHostKeyAccept'];
export type SshHostKeyExemption = components['schemas']['SshHostKeyExemptionRead'];
export type SshHostKeyExemptionCreate = components['schemas']['SshHostKeyExemptionCreate'];
export type GitTestConnectionResult = components['schemas']['GitTestConnectionResult'];
export type GitTreeEntry = components['schemas']['GitTreeEntry'];
export type GitTreeResponse = components['schemas']['GitTreeResponse'];
export type GitFileResponse = components['schemas']['GitFileResponse'];

// --- Git Sync (Phases 2–4) ---
export type FlowGitSection = components['schemas']['FlowGitSection'];
export type FlowGitConfigUpdate = components['schemas']['FlowGitConfigUpdate'];
export type FlowSyncFromGitRequest = components['schemas']['FlowSyncFromGitRequest'];
export type FlowSyncFromGitResponse = components['schemas']['FlowSyncFromGitResponse'];
export type FlowPushToGitRequest = components['schemas']['FlowPushToGitRequest'];
export type FlowPushToGitResponse = components['schemas']['FlowPushToGitResponse'];
export type GitRepositorySyncRequest = components['schemas']['GitRepositorySyncRequest'];
export type GitRepositorySyncResponse = components['schemas']['GitRepositorySyncResponse'];
export type GitSyncHistoryItem = components['schemas']['GitSyncHistoryItem'];
export type GitSyncHistoryListResponse = components['schemas']['GitSyncHistoryListResponse'];
export type GitPushStatus = components['schemas']['GitPushStatus'];

// 409 conflict detail — not in OpenAPI (error body only) @contract-manual
export interface FlowSyncConflictDetail {
  detail: string;
  flow_id: string;
  last_synced_at: string | null;
  draft_updated_at: string | null;
  conflict_policy: string;
  remote_head_sha: string | null;
}

// ============================================================
// Variable Contexts — picker insertion candidates
// ============================================================

export type VariableEntry = components['schemas']['VariableEntry'];
export type VariableGroup = components['schemas']['VariableGroup'];
export type VariableScope = components['schemas']['VariableScope'];
export type VariableContextResponse = components['schemas']['VariableContextResponse'];
export type TemplateValidateResponse = components['schemas']['TemplateValidateResponse'];

// --- Permissions (admin authz editor) ---
export type PermissionRow = components['schemas']['PermissionRow'];
export type PermissionsListResponse = components['schemas']['PermissionsListResponse'];
export type PermissionOverrideUpsertRequest =
  components['schemas']['PermissionOverrideUpsertRequest'];
export type PermissionOverrideUpsertResponse =
  components['schemas']['PermissionOverrideUpsertResponse'];
/** @contract-manual — DELETE endpoint uses query params, not a JSON body */
export type PermissionOverrideDeleteRequest = {
  method: PermissionOverrideUpsertRequest['method'];
  path: string;
};
export type PermissionOverrideDeleteResponse =
  components['schemas']['PermissionOverrideDeleteResponse'];

// --- Permissions: RBAC actions (resource:verb groups of routes) ---
export type ActionRow = components['schemas']['ActionRow'];
export type ActionsListResponse = components['schemas']['ActionsListResponse'];
export type ActionOverrideUpsertRequest = components['schemas']['ActionOverrideUpsertRequest'];
export type ActionOverrideUpsertResponse = components['schemas']['ActionOverrideUpsertResponse'];
/** @contract-manual — DELETE endpoint uses query params, not a JSON body */
export type ActionOverrideDeleteRequest = { action: string };
export type ActionOverrideDeleteResponse = components['schemas']['ActionOverrideDeleteResponse'];
export type ActionStepUpUpsertRequest = components['schemas']['ActionStepUpUpsertRequest'];
export type ActionStepUpResponse = components['schemas']['ActionStepUpResponse'];

// --- Personal Access Tokens (PATs) ---
export type PersonalAccessTokenItem = components['schemas']['PersonalAccessTokenItem'];
export type PersonalAccessTokenListResponse =
  components['schemas']['PersonalAccessTokenListResponse'];
export type PersonalAccessTokenCreateRequest =
  components['schemas']['PersonalAccessTokenCreateRequest'];
export type PersonalAccessTokenCreateResponse =
  components['schemas']['PersonalAccessTokenCreateResponse'];
export type PersonalAccessTokenRevokeResponse =
  components['schemas']['PersonalAccessTokenRevokeResponse'];
export type PATScope = NonNullable<PersonalAccessTokenCreateRequest['scopes']>[number];

// --- Flow Interface Builder ---
export type InterfaceGraph = components['schemas']['InterfaceGraph-Output'];
/** Mutable graph used in save/PUT payloads */
export type InterfaceGraphInput = components['schemas']['InterfaceGraph-Input'];
export type InterfaceNode = components['schemas']['InterfaceNode'];
export type InterfaceNodeData = components['schemas']['InterfaceNodeData'];
export type InterfaceEdge = components['schemas']['InterfaceEdge-Output'];
export type EdgeRelation = components['schemas']['EdgeRelation'];
export type InterfaceEdgeSemanticType = components['schemas']['InterfaceEdgeSemanticType'];
export type InterfaceViewport = components['schemas']['InterfaceViewport'];
export type CompiledInterfaceContract = components['schemas']['CompiledInterfaceContract'];
export type CompiledField = components['schemas']['CompiledField'];
export type CompiledSection = components['schemas']['CompiledSection'];
export type CompiledNote = components['schemas']['CompiledNote'];
export type CompiledOptionSource = components['schemas']['CompiledOptionSource'];
export type ConditionExpression = components['schemas']['ConditionExpression'];
export type FieldTypeManifest = components['schemas']['FieldTypeManifest'];
export type FieldTypeCapabilities = components['schemas']['FieldTypeCapabilities'];
export type ValidationOpSpec = components['schemas']['ValidationOpSpec'];
export type OptionSourceManifest = components['schemas']['OptionSourceManifest'];
export type ValidationProblem = components['schemas']['ValidationProblem'];
export type InterfaceGraphResponse = components['schemas']['InterfaceGraphResponse'];
export type InterfaceValidateResponse = components['schemas']['InterfaceValidateResponse'];
export type InterfaceOptionItem = components['schemas']['InterfaceOptionItem'];
export type InterfaceOptionsRequest = components['schemas']['InterfaceOptionsRequest'];
export type InterfaceOptionsResponse = components['schemas']['InterfaceOptionsResponse'];
export type InterfacePreviewResolveRequest =
  components['schemas']['InterfacePreviewResolveRequest'];
export type InterfacePreviewResolveResponse =
  components['schemas']['InterfacePreviewResolveResponse'];

// --- Auth capabilities (RBAC-driven UI gating) ---
export type CapabilityItem = components['schemas']['CapabilityItem'];
export type CapabilitiesResponse = components['schemas']['CapabilitiesResponse'];

// --- Version of the running instance ---
export type VersionInfo = components['schemas']['VersionInfo'];

// --- Organizations & multi-tenancy ---
export type OrganizationItem = components['schemas']['OrganizationItem'];
export type OrganizationListResponse = components['schemas']['OrganizationListResponse'];
export type OrganizationCreateRequest = components['schemas']['OrganizationCreateRequest'];
export type OrganizationUpdateRequest = components['schemas']['OrganizationUpdateRequest'];
export type OrgMemberItem = components['schemas']['OrgMemberItem'];
export type OrgMemberListResponse = components['schemas']['OrgMemberListResponse'];
export type OrgAddableUserItem = components['schemas']['OrgAddableUserItem'];
export type OrgAddableUsersResponse = components['schemas']['OrgAddableUsersResponse'];
export type OrgMemberAddRequest = components['schemas']['OrgMemberAddRequest'];
export type OrgMemberUpdateRequest = components['schemas']['OrgMemberUpdateRequest'];
export type OrgIdpMappingItem = components['schemas']['OrgIdpMappingItem'];
export type OrgIdpMappingListResponse = components['schemas']['OrgIdpMappingListResponse'];
export type OrgIdpMappingCreateRequest = components['schemas']['OrgIdpMappingCreateRequest'];
export type OrgIdpMappingUpdateRequest = components['schemas']['OrgIdpMappingUpdateRequest'];
