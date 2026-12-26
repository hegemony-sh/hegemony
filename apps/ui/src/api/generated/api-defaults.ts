// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * AUTO-GENERATED - DO NOT EDIT
 *
 * Field defaults extracted from the API's OpenAPI specification.
 * Run `npm run generate:types` to regenerate.
 *
 * Use these to seed UI form state instead of re-hardcoding backend defaults,
 * e.g. `useState(apiDefaults.DeviceCreate.platform)`.
 */
export const apiDefaults = {
  ActionRow: {
    route_override_count: 0,
    step_up_editable: false,
  },
  ApprovalListItem: {
    kind: 'approval',
    source: 'internal',
  },
  ApprovalRequest: {
    kind: 'approval',
    source: 'internal',
  },
  AuditSinkCreate: {
    enabled: true,
    event_format: 'hegemony.v1',
    start_from: 'now',
  },
  AuditSinkRead: {
    pending: 0,
  },
  BinaryArtifactListItem: {
    content_deleted: false,
    run_deleted: false,
  },
  Body_upload_file_file_repositories__file_repository_id__files_upload_post: {
    file_type: 'file',
  },
  Body_upload_run_artifact_internal_internal_runs__run_id__artifacts_upload_post: {
    kind: 'downloadable_file',
  },
  BulkAttachmentCreateRequest: {
    on_conflict: 'skip',
  },
  BulkAttachmentItem: {
    content: '',
  },
  CompiledField: {
    multiple: false,
    required: false,
    routes_to: 'inputs',
  },
  CompiledInterfaceContract: {
    version: 1,
  },
  CompiledNote: {
    text: '',
    title: '',
  },
  CompiledOptionSource: {
    allow_clear: true,
  },
  CompiledSection: {
    collapsible: false,
    row_index: 0,
    runtime_layout: 'card',
    title: '',
  },
  ConditionExpression: {
    field_id: '',
    operator: 'truthy',
  },
  ConfigExchangeOperationRequest: {
    confirm_destructive: false,
    include_file_catalog: false,
    scope: 'platform',
  },
  ConfigExchangePlanCounts: {
    created: 0,
    errors: 0,
    skipped: 0,
    updated: 0,
  },
  ConfigExchangePlanResponse: {
    destructive_count: 0,
    requires_destructive_confirmation: false,
    status: 'pending',
  },
  ConfigExchangeTransferRequest: {
    include_attached: false,
    include_targets: false,
  },
  CreateApprovalPayload: {
    kind: 'approval',
    source: 'internal',
  },
  CreateMonitorPayload: {
    status: 'pending',
  },
  CronValidationRequest: {
    count: 5,
  },
  CronValidationResponse: {
    next_occurrences_utc: [],
  },
  DashboardActiveRuns: {
    paused: 0,
    pending: 0,
    running: 0,
    total: 0,
    waiting_approval: 0,
    waiting_window: 0,
  },
  DashboardMyWork: {
    active_runs: 0,
    failed_runs: 0,
    pending_approvals: 0,
  },
  DashboardResourceCounts: {
    devices: 0,
    flows: 0,
    git_repositories: 0,
    schedules: 0,
    schedules_active: 0,
    secrets: 0,
    sites: 0,
    variables: 0,
    webhooks: 0,
    webhooks_enabled: 0,
  },
  DashboardRunDay: {
    cancelled: 0,
    failed: 0,
    succeeded: 0,
  },
  DashboardRunWindow: {
    cancelled: 0,
    failed: 0,
    succeeded: 0,
    total: 0,
  },
  DashboardStats: {
    pending_approvals: 0,
  },
  Device: {
    maintenance_state: 'active',
    provider_id: 'local',
    shared: false,
    sync_status: 'active',
  },
  DeviceCreate: {
    mgmt_port: 22,
    platform: 'ios-xe',
  },
  DeviceSelectionResponse: {
    truncated: false,
  },
  DraftRequest: {
    schema_version: 2,
  },
  ExternalApprovalCheckPayload: {
    error_permanent: false,
  },
  FieldTypeCapabilities: {
    is_target_role: false,
    routes_to: 'inputs',
    supports_conditions: true,
    supports_default: true,
    supports_multiline: false,
    supports_multiple: false,
    supports_options: false,
    supports_subtype: false,
    supports_validation: true,
  },
  FieldTypeManifest: {
    icon: 'square',
  },
  FileImportRequest: {
    type: 'file',
  },
  FileLinkRequest: {
    ttl_seconds: 600,
  },
  FileLinkResponse: {
    direct: false,
  },
  FileRepository: {
    access_key_id_ref_set: false,
    managed: false,
    secret_access_key_ref_set: false,
    shared: false,
  },
  FileRepositoryCreate: {
    is_default: false,
    kind: 's3',
    prefix: 'files',
  },
  FileUploadStatus: {
    folder_path: '',
  },
  FileUsageResponse: {
    foreign_flow_count: 0,
  },
  FlowAnnotation: {
    color: 'yellow',
    kind: 'text',
    position_x: 0,
    position_y: 0,
    text: '',
  },
  FlowDefinition: {
    manual_runs_enabled: true,
    pinned: false,
    shared: false,
  },
  FlowDefinitionCreate: {
    execution_affinity: 'distributed',
  },
  FlowDefinitionListItem: {
    has_draft_changes: false,
    manual_runs_enabled: true,
    pinned: false,
    schedule_count: 0,
    shared: false,
    step_count: 0,
  },
  FlowDeleteConflictDetail: {
    code: 'flow_delete_blocked_by_references',
  },
  FlowEgressPolicy: {
    mode: 'open',
  },
  FlowGitSection: {
    auto_commit: true,
  },
  FlowGraphEdge: {
    type: 'execution',
  },
  FlowGraphNode: {
    position_x: 0,
    position_y: 0,
  },
  FlowGraphStats: {
    edge_count: 0,
    fork_count: 0,
    group_count: 0,
    has_cycle: false,
    has_unreachable_nodes: false,
    join_count: 0,
    node_count: 0,
  },
  FlowNotificationSubscriptionCreate: {
    enabled: true,
  },
  FlowOutputDefinition: {
    type: 'any',
  },
  FlowPushToGitRequest: {
    force: false,
  },
  FlowRunLimits: {
    cooldown_seconds: 0,
    max_concurrent_runs: 0,
    max_runs_per_window: 0,
    window_seconds: 3600,
  },
  FlowSyncFromGitRequest: {
    conflict_policy: 'reject_dirty',
    force: false,
    trigger_source: 'manual',
  },
  FlowSyncFromGitResponse: {
    attachments_added: 0,
    attachments_deleted: 0,
    attachments_updated: 0,
    auto_committed: false,
  },
  FlowValidation: {
    input_count: 0,
    step_count: 0,
  },
  FlowVersionComparison: {
    added_edges: [],
    added_nodes: [],
    modified_nodes: [],
    removed_edges: [],
    removed_nodes: [],
  },
  FlowYamlCheck: {
    changed: false,
  },
  FlowYamlIssue: {
    blocks_commit: false,
  },
  GitPushStatus: {
    mode: 'none',
    status: 'skipped',
  },
  GitRepositoryCreate: {
    allow_insecure_url: false,
    branch: 'main',
    sync_stale_seconds: 300,
  },
  GitRepositoryRead: {
    allow_insecure_url: false,
    auth_secret_ref_set: false,
    shared: false,
    ssh_key_secret_ref_set: false,
  },
  GitRepositorySyncRequest: {
    conflict_policy: 'reject_dirty',
    force: false,
    trigger_source: 'manual',
  },
  GitRepositorySyncSummary: {
    conflicts: 0,
    failed: 0,
    skipped: 0,
    succeeded: 0,
    total: 0,
  },
  GitTreeResponse: {
    truncated: false,
  },
  HostKeyTrustResponse: {
    exempt: false,
  },
  InstalledPluginInfo: {
    loaded: false,
    restart_required: false,
  },
  InstalledPluginTypeInfo: {
    has_docs: false,
    hidden: false,
  },
  InterfaceNode: {
    position_x: 0,
    position_y: 0,
  },
  InterfaceNodeData: {
    collapsible: false,
    required: false,
  },
  InterfaceOptionsRequest: {
    limit: 100,
  },
  InterfaceOptionsResponse: {
    total: 0,
    truncated: false,
  },
  InterfaceViewport: {
    x: 0,
    y: 0,
    zoom: 1,
  },
  InventoryObjectTypeRelationshipManifest: {
    many: false,
  },
  InventoryProjectionPlanEntry: {
    external_id_prefix: '',
    projects: 0,
    skipped: 0,
    source_objects: 0,
  },
  InventoryProjectionPlanTarget: {
    created: 0,
    existing: 0,
    kept: 0,
    superseded: 0,
  },
  InventoryProviderConfigCreate: {
    delta_sync_enabled: false,
    enabled: true,
    full_reconcile_interval_seconds: 86400,
    step_sync_enabled: false,
    sync_interval_seconds: 1800,
  },
  InventoryProviderConfigRead: {
    config_valid: true,
    delta_sync_enabled: false,
    full_reconcile_interval_seconds: 86400,
    step_sync_enabled: false,
    sync_interval_seconds: 0,
  },
  InventoryProviderInventoryPurgeResponse: {
    device_count: 0,
    object_count: 0,
    provider_deleted: false,
    site_count: 0,
    sync_history_count: 0,
    total_count: 0,
  },
  InventoryProviderInventorySummary: {
    device_count: 0,
    object_count: 0,
    provider_deleted: false,
    site_count: 0,
    sync_history_count: 0,
    total_count: 0,
  },
  InventoryProviderSyncTriggerResponse: {
    items_added: 0,
    items_restored: 0,
    items_stale: 0,
    items_unchanged: 0,
    items_updated: 0,
    sites_added: 0,
    sites_restored: 0,
    sites_stale: 0,
    sites_updated: 0,
  },
  InventorySyncHealth: {
    failing: 0,
    never_synced: 0,
    ok: 0,
    overdue: 0,
    partial: 0,
    running: 0,
    total: 0,
  },
  InventorySyncHistoryItem: {
    items_added: 0,
    items_restored: 0,
    items_stale: 0,
    items_unchanged: 0,
    items_updated: 0,
    sites_added: 0,
    sites_restored: 0,
    sites_stale: 0,
    sites_updated: 0,
  },
  LayoutOperationInProgressDetail: {
    code: 'OPERATION_IN_PROGRESS',
  },
  LayoutOverlapDetail: {
    code: 'LAYOUT_OVERLAP',
  },
  LayoutPathInvalidDetail: {
    code: 'LAYOUT_PATH_INVALID',
  },
  MaintenanceJobRead: {
    is_overdue: false,
    is_running_stale: false,
    last_affected: 0,
    last_duration_ms: 0,
    last_scanned: 0,
  },
  MaintenanceJobRunSummary: {
    affected: 0,
    duration_ms: 0,
    scanned: 0,
  },
  NotificationDestination: {
    shared: false,
  },
  NotificationDestinationCreate: {
    enabled: true,
  },
  NotificationDestinationListItem: {
    shared: false,
  },
  OptionSourceManifest: {
    supports_cascading: false,
    supports_search: false,
  },
  OrgHealthActivity: {
    contributors: 0,
    runs_by_automation: 0,
    runs_by_people: 0,
  },
  OrgHealthActor: {
    failed: 0,
    runs: 0,
  },
  OrgHealthApprovals: {
    pending: 0,
    unattended: false,
  },
  OrgHealthFlowFailures: {
    failed_24h: 0,
    finished_24h: 0,
  },
  OrgHealthMembers: {
    admins: 0,
    approvers: 0,
    dormant: 0,
    never_signed_in: 0,
    signed_in_recently: 0,
    total: 0,
  },
  OrgHealthSchedules: {
    active: 0,
    overdue: 0,
  },
  OrgIdpMappingCreateRequest: {
    claim: 'groups',
    is_active: true,
    role: 'viewer',
  },
  OrgMemberAddRequest: {
    role: 'viewer',
  },
  OrgMemberItem: {
    source: 'manual',
  },
  OrganizationCreateRequest: {
    is_shared: false,
  },
  OrganizationItem: {
    is_shared: false,
  },
  PaginatedEventsResponse: {
    has_more: false,
  },
  PauseRunRequest: {
    pause_monitors: false,
  },
  PlatformConfigurationResponse: {
    overrides_fingerprint: '',
  },
  PlatformMaintenance: {
    disabled: 0,
    failed: 0,
    healthy: 0,
    never_run: 0,
    overdue: 0,
    running: 0,
    stale_running: 0,
    total: 0,
  },
  PlatformOrgUsage: {
    active_runs: 0,
    failed_24h: 0,
  },
  PlatformOrganizations: {
    active: 0,
    total: 0,
  },
  PlatformRunLoad: {
    active_runs: 0,
    failed_24h: 0,
    succeeded_24h: 0,
  },
  PlatformSettingRead: {
    description: '',
    pending_restart: false,
    restart_required: false,
  },
  PlatformSyncOperationResponse: {
    accepted: true,
  },
  PlatformSyncProfileCreate: {
    enabled: false,
    schedule_enabled: false,
  },
  PlatformTaskQueue: {
    activity_backlog: 0,
    oldest_backlog_seconds: 0,
    workflow_backlog: 0,
    workflow_pollers: 0,
  },
  PlatformWorkers: {
    assigned_runs: 0,
    online: 0,
    stale: 0,
    total: 0,
  },
  ProviderErrorEnvelopeSchema: {
    retryable: false,
  },
  RegistryCredential: {
    password_ref_set: true,
    shared: false,
  },
  Run: {
    is_paused: false,
    shared: false,
    step_mode: false,
  },
  RunDescendantSummary: {
    total: 0,
  },
  RunDetail: {
    events_truncated: false,
  },
  RunListItem: {
    shared: false,
  },
  RunMaintenanceWindow: {
    start_now: false,
    timezone: 'UTC',
  },
  RunSourceInfo: {
    archived: true,
  },
  RunTree: {
    truncated: false,
  },
  RunTreeNode: {
    child_count: 0,
  },
  RunWindowUpdateRequest: {
    timezone: 'UTC',
  },
  Schedule: {
    shared: false,
    timezone: 'UTC',
  },
  ScheduleCreate: {
    enabled: true,
    timezone: 'UTC',
  },
  ScheduleListItem: {
    shared: false,
    timezone: 'UTC',
  },
  SecretBackendCreate: {
    is_default: false,
    read_only: false,
  },
  SecretBackendInfo: {
    enabled: true,
    is_default: false,
    read_only: false,
  },
  SecretBackendRead: {
    enabled: true,
    is_default: false,
    read_only: false,
  },
  SecretBackendTypeInfo: {
    hidden: false,
  },
  SecretCreate: {
    claim_existing: false,
  },
  SecretRead: {
    claimed: false,
    shared: false,
  },
  SetRunMonitorsStatusPayload: {
    without_step_run: false,
  },
  Site: {
    provider_id: 'local',
    shared: false,
    sync_status: 'active',
  },
  SiteTreeNode: {
    device_count: 0,
    provider_id: 'local',
    shared: false,
    sync_status: 'active',
  },
  SshHostKeyAccept: {
    port: 22,
  },
  SshHostKeyExemptionCreate: {
    port: 22,
  },
  SshHostKeyPin: {
    port: 22,
  },
  StepAccessRequestBody: {
    builds_images: false,
    ttl_seconds: 3600,
  },
  StepHandlerTargeting: {
    ips: true,
    multi_role: true,
    roles: true,
  },
  StepHandlerTypeInfo: {
    container_backed: false,
    has_docs: false,
    hidden: false,
    run_timeout_margin_seconds: 60,
  },
  StepInventorySyncCounts: {
    items_added: 0,
    items_restored: 0,
    items_stale: 0,
    items_unchanged: 0,
    items_updated: 0,
    sites_added: 0,
    sites_restored: 0,
    sites_stale: 0,
    sites_updated: 0,
  },
  StepOutputSummary: {
    evidence_count: 0,
    metrics_truncated: false,
    output_truncated: false,
    summary: '',
  },
  StepPolicy: {
    evidence_required: true,
    on_failure: 'FAIL_RUN',
    retries: 0,
  },
  StepSecretWriteRequest: {
    merge: false,
  },
  StoredFile: {
    folder_path: '',
  },
  StoredFileSummary: {
    folder_path: '',
  },
  TfStateAccessRequest: {
    hold_until_apply: false,
    ttl_seconds: 3600,
  },
  TrustedCaBundleInternal: {
    count: 0,
    pem: '',
  },
  ValidationOpSpec: {
    arity: 'binary',
    operand2_kind: 'number',
    operand_kind: 'text',
  },
  VariableRead: {
    shared: false,
  },
  WebhookEndpoint: {
    shared: false,
  },
  WebhookEndpointCreate: {
    auth_mode: 'hmac_sha256',
    enabled: true,
    rate_limit_per_minute: 60,
    replay_window_seconds: 300,
  },
  WebhookEndpointListItem: {
    shared: false,
  },
  WorkerInfo: {
    assigned_runs: 0,
    in_step: false,
  },
} as const;
