// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Mock data factories for E2E tests.
 *
 * Uses types from the centralized contract.ts to ensure mock data
 * stays in sync with the OpenAPI schema.
 */

import type {
  DashboardStats,
  OrgHealth,
  PlatformHealth,
  Device,
  Site,
  SiteTreeNode,
  RunListItem,
  Flow,
  FlowDetail,
  FlowDefinitionJson,
  FileRepository,
  RegistryCredential,
  TrustedCa,
  SshHostKey,
  SshHostKeyExemption,
  SshHostKeyRefusal,
  StoredFileSummary,
  ScheduleListItem,
  ScheduleType,
  ScheduleStatus,
  WebhookAuthMode,
  WebhookEndpointListItem,
  GitRepositoryRead,
  InventoryProviderConfigRead,
  PlatformSyncProfileListItem,
  PlatformSyncProfileRead,
  PlatformSyncRunListItem,
} from '../../src/api/contract';

// ============================================================
// ID generators
// ============================================================

let idCounter = 1;
export function nextId(prefix: string): string {
  return `${prefix}-${idCounter++}`;
}

export function resetIds(): void {
  idCounter = 1;
}

// ============================================================
// Site factories
// ============================================================

export function createSite(overrides: Partial<Site> = {}): Site {
  const id = overrides.id || nextId('site');
  const {
    id: _id,
    provider_id: providerId,
    external_id: externalId,
    display_name: displayName,
    name,
    parent_id: parentId,
    description,
    location,
    tags,
    descriptive,
    created_at: createdAt,
    updated_at: updatedAt,
    created_by: createdBy,
    updated_by: updatedBy,
    deleted_at: deletedAt,
    deleted_by: deletedBy,
    sync_status: syncStatus,
    source_object_id: sourceObjectId,
    source_object_type: sourceObjectType,
    shared,
  } = overrides;
  return {
    id,
    provider_id: providerId ?? 'local',
    external_id: externalId ?? null,
    display_name: displayName ?? null,
    name: name ?? `Site ${id}`,
    parent_id: parentId ?? null,
    description: description ?? null,
    location: location ?? null,
    tags: tags ?? {},
    descriptive: descriptive ?? {},
    created_at: createdAt ?? '2026-01-10T10:00:00Z',
    updated_at: updatedAt ?? '2026-01-10T10:00:00Z',
    created_by: createdBy,
    updated_by: updatedBy,
    deleted_at: deletedAt,
    deleted_by: deletedBy,
    sync_status: syncStatus ?? 'active',
    source_object_id: sourceObjectId ?? null,
    source_object_type: sourceObjectType ?? null,
    shared: shared ?? false,
  };
}

export function createSiteTreeNode(
  site: Site,
  children: SiteTreeNode[] = [],
  device_count = 0,
): SiteTreeNode {
  return {
    ...site,
    children,
    device_count,
  };
}

export function buildSiteTree(sites: Site[]): SiteTreeNode[] {
  function build(parentId: string | null): SiteTreeNode[] {
    return sites
      .filter((s) => s.parent_id === parentId)
      .map((s) => createSiteTreeNode(s, build(s.id), 0));
  }
  return build(null);
}

// ============================================================
// Device factories
// ============================================================

export function createDevice(overrides: Partial<Device> = {}): Device {
  const id = overrides.id || nextId('device');
  const {
    id: _id,
    provider_id: providerId,
    external_id: externalId,
    display_name: displayName,
    maintenance_state: maintenanceState,
    name,
    hostname,
    mgmt_host: mgmtHost,
    mgmt_port: mgmtPort,
    mgmt_ips: mgmtIps,
    platform,
    site_id: siteId,
    access_config: accessConfig,
    tags,
    tags_local: tagsLocal,
    descriptive,
    created_at: createdAt,
    updated_at: updatedAt,
    created_by: createdBy,
    updated_by: updatedBy,
    deleted_at: deletedAt,
    deleted_by: deletedBy,
  } = overrides;
  return {
    id,
    attributes: overrides.attributes ?? {
      vendor: 'Cisco',
      model: 'ISR4331',
      current_version: '17.3.4',
    },
    relationships: overrides.relationships ?? [],
    source_object_id: overrides.source_object_id ?? null,
    source_object_type: overrides.source_object_type ?? null,
    shared: overrides.shared ?? false,
    sync_status: overrides.sync_status ?? 'active',
    provider_id: providerId ?? 'local',
    external_id: externalId ?? null,
    display_name: displayName ?? null,
    maintenance_state: maintenanceState ?? 'active',
    name: name ?? `device-${id}`,
    hostname: hostname ?? `device-${id}.example.com`,
    mgmt_host: mgmtHost ?? '192.168.1.1',
    mgmt_port: mgmtPort ?? 22,
    mgmt_ips: mgmtIps ?? [],
    platform: platform ?? 'ios-xe',
    site_id: siteId ?? null,
    access_config: accessConfig ?? {
      ssh: {
        username_ref: "{{ secret('vault://orgs/default/secrets/devices/ssh/username') }}",
        password_ref: "{{ secret('vault://orgs/default/secrets/devices/ssh/password') }}",
      },
      enable: {
        password_ref: "{{ secret('vault://orgs/default/secrets/devices/enable/password') }}",
      },
    },
    tags: tags ?? {},
    tags_local: tagsLocal ?? {},
    descriptive: descriptive ?? {},
    created_at: createdAt ?? '2026-01-10T10:00:00Z',
    updated_at: updatedAt ?? '2026-01-10T10:00:00Z',
    created_by: createdBy,
    updated_by: updatedBy,
    deleted_at: deletedAt,
    deleted_by: deletedBy,
  };
}

// ============================================================
// Flow factories
// ============================================================

export function createFlowDefinitionJson(
  overrides: Partial<FlowDefinitionJson> = {},
): FlowDefinitionJson {
  return {
    graph: {
      nodes: [
        {
          id: 'start',
          type: 'start',
          name: 'Start',
          position_x: 100,
          position_y: 100,
        },
        {
          id: 'end',
          type: 'terminal',
          name: 'End',
          terminal_status: 'success',
          position_x: 100,
          position_y: 300,
        },
      ],
      edges: [{ source: 'start', source_outcome: 'start', target: 'end', type: 'execution' }],
    },
    ...overrides,
  };
}

/**
 * A flow as the mock stores it. One record serves both the list route
 * (`FlowDefinitionListItem`) and the detail route (`FlowDefinition`), so it
 * also carries the detail-only `draft_revision`.
 */
export type MockFlow = Flow & Pick<FlowDetail, 'draft_revision'>;

export function createFlow(overrides: Partial<MockFlow> = {}): MockFlow {
  const id = overrides.id || nextId('flow');
  const definition = overrides.definition_json || createFlowDefinitionJson();
  // Count step nodes (exclude start/terminal/fork/join/group)
  const stepNodeTypes = ['step', 'approval'];
  const stepCount =
    definition.graph?.nodes?.filter((n) => stepNodeTypes.includes(n.type as string)).length || 0;
  return {
    id,
    name: `Flow ${id}`,
    description: 'Test flow',
    version: 1,
    committed_version: 1,
    step_count: stepCount,
    // The list endpoint always sends these; defaulting them here keeps mocked
    // rows shaped like real ones for the library view's card footer.
    schedule_count: 0,
    last_run_id: null,
    last_run_status: null,
    last_run_at: null,
    pinned: false,
    shared: false,
    // Hand-startable unless a test says otherwise, matching the API default.
    manual_runs_enabled: true,
    has_draft_changes: false,
    created_at: '2026-01-10T10:00:00Z',
    updated_at: '2026-01-12T15:30:00Z',
    definition_json: definition,
    // The API returns the draft's revision with every flow; the editor sends
    // it back with each draft save.
    draft_revision: `rev-${id}`,
    ...overrides,
  };
}

/**
 * Build an interface graph + compiled contract for a single device-target
 * field. Device targeting now lives in the Form Interface Builder (an
 * `inventory.device` field that routes to `related_targets`), so flows that
 * need a device picker expose it through `form` rather than the
 * removed `target_roles` definition list. Returns both the authoring graph (for
 * `definition_json.form`) and the compiled contract (for the
 * `/flows/{id}/interface` mock the run/schedule forms fetch).
 */
export function createDeviceFieldInterface(opts: {
  fieldId: string;
  role: string;
  label: string;
  multiple: boolean;
}): { form: Record<string, unknown>; compiled_contract: Record<string, unknown> } {
  const { fieldId, role, label, multiple } = opts;
  return {
    form: {
      nodes: [
        {
          id: 'sec_targets',
          kind: 'section',
          position_x: 0,
          position_y: 0,
          data: { label: 'Targets' },
        },
        {
          id: `field_${fieldId}`,
          kind: 'field',
          parent_id: 'sec_targets',
          position_x: 10,
          position_y: 10,
          data: {
            field_id: fieldId,
            field_type: 'inventory.device',
            label,
            required: true,
            config: { role, multiple, option_source: { kind: 'inventory.devices' } },
          },
        },
      ],
      edges: [],
    },
    compiled_contract: {
      sections: [
        {
          id: 'sec_targets',
          title: 'Targets',
          description: null,
          rows: [{ field_ids: [fieldId] }],
        },
      ],
      fields: {
        [fieldId]: {
          type: 'inventory.device',
          label,
          description: null,
          required: true,
          multiple,
          default_value: null,
          config: { role },
          routes_to: 'related_targets',
          role,
        },
      },
    },
  };
}

// ============================================================
// Run factories
// ============================================================

export function createRunListItem(overrides: Partial<RunListItem> = {}): RunListItem {
  const id = overrides.id || nextId('run');
  return {
    id,
    name: `run-${id}`,
    flow_id: 'flow-1',
    flow_name: 'Test Flow',
    workflow_id: 'workflow-1',
    status: 'SUCCESS',
    display_targets_json: { primary: ['device-1'] },
    started_at: '2026-01-17T10:00:00Z',
    finished_at: '2026-01-17T10:05:00Z',
    duration: 300,
    created_at: '2026-01-17T09:59:00Z',
    shared: false,
    ...overrides,
  };
}

// ============================================================
// Dashboard factories
// ============================================================

/**
 * Aggregate Home-page snapshot.
 *
 * Takes the same run collection the /runs mock serves — the caller's override
 * when there is one, the shared store otherwise — so a figure here and the
 * list its link opens are the same data. The remaining figures are static but
 * plausible.
 */
export function createDashboardStats(
  overrides: Partial<DashboardStats> = {},
  windowDays = 7,
  runs: RunListItem[] = getAllRuns(),
): DashboardStats {
  const recentRuns = runs
    .filter((run) => run.deleted_at == null)
    .map((run) => ({
      id: run.id,
      name: run.name,
      flow_id: run.flow_id ?? null,
      flow_name: run.flow_name,
      status: run.status,
      created_at: run.created_at,
      started_at: run.started_at ?? null,
      finished_at: run.finished_at ?? null,
    }));
  // Zero-filled UTC days ending on the shared mock-data date, with outcomes on
  // the final day. Bucket count follows the requested window, so a test that
  // switches the range selector sees the shape production would return rather
  // than a fixed seven days.
  //
  // Deliberately still synthetic, unlike the tile counts below: these buckets
  // are anchored to the fixed fixture date while run fixtures use the real
  // clock, and nothing links out of the chart — it drives the bars and the
  // caption summed from them, neither of which navigates anywhere. Deriving it
  // would mean real UTC days for every spec, without a link to keep honest.
  const lastDay = Date.UTC(2026, 0, 17);
  const runActivity = Array.from({ length: windowDays }, (_, index) => {
    const day = new Date(lastDay - (windowDays - 1 - index) * 86_400_000);
    const isLast = index === windowDays - 1;
    return {
      day: day.toISOString().slice(0, 10),
      succeeded: isLast ? 2 : 0,
      failed: isLast ? 1 : 0,
      cancelled: 0,
      // Durations only exist on days something succeeded, so the rest stay
      // null — the shape the duration chart has to render a gap for.
      duration_p50_seconds: isLast ? 42 : null,
      duration_p95_seconds: isLast ? 118 : null,
    };
  });
  // Every figure that backs a tile link is counted off the same collection the
  // /runs mock serves, using the same predicates the endpoint uses. A tile
  // whose number came from somewhere else can send a test to a list that
  // disagrees with it, and an href-only assertion never notices.
  const live = runs.filter((run) => run.deleted_at == null);
  const outcomesSince = (cutoffMs: number) => {
    const finished = live.filter(
      (run) => run.finished_at != null && new Date(run.finished_at).getTime() >= cutoffMs,
    );
    const count = (status: string) => finished.filter((run) => run.status === status).length;
    return {
      succeeded: count('SUCCESS'),
      failed: count('FAILED'),
      cancelled: count('CANCELLED'),
      total: finished.length,
    };
  };
  const byStatus = (status: string) => live.filter((run) => run.status === status).length;
  // The two identifiers the mock signs in as; the endpoint matches
  // `created_by IN (username, sub)`, and the my-work links carry both.
  const mineActors = new Set(['dev', 'dev-user']);
  const mine = live.filter((run) => run.created_by != null && mineActors.has(run.created_by));
  const now = Date.now();

  return {
    window_days: windowDays,
    active_runs: {
      pending: byStatus('PENDING'),
      running: byStatus('RUNNING'),
      paused: byStatus('PAUSED'),
      waiting_approval: byStatus('WAITING_APPROVAL'),
      waiting_window: byStatus('WAITING_WINDOW'),
      total: ACTIVE_RUN_STATUSES.reduce((sum, status) => sum + byStatus(status), 0),
    },
    runs_24h: outcomesSince(now - 24 * 60 * 60 * 1000),
    runs_window: outcomesSince(now - windowDays * 24 * 60 * 60 * 1000),
    run_activity: runActivity,
    my_work: {
      can_approve: true,
      pending_approvals: 1,
      active_runs: mine.filter((run) => ACTIVE_RUN_STATUSES.includes(run.status)).length,
      failed_runs: mine.filter(
        (run) =>
          run.status === 'FAILED' &&
          run.finished_at != null &&
          new Date(run.finished_at).getTime() >= now - windowDays * 24 * 60 * 60 * 1000,
      ).length,
      recent_runs: recentRuns.slice(0, 2),
    },
    expiring_approvals: [
      {
        id: 'approval-1',
        run_id: recentRuns[0]?.id ?? 'run-1',
        run_name: recentRuns[0]?.name ?? 'run-1',
        flow_name: 'Test Flow',
        title: 'Approve the upgrade window',
        requested_at: '2026-01-17T09:00:00Z',
        expires_at: '2026-01-17T11:00:00Z',
      },
    ],
    upcoming_runs: [
      {
        id: 'schedule-1',
        name: 'Nightly config backup',
        flow_id: 'flow-1',
        flow_name: 'Test Flow',
        next_run_at: '2026-01-17T22:00:00Z',
        schedule_type: 'recurring',
      },
    ],
    pending_approvals: 1,
    resources: {
      flows: 2,
      devices: 3,
      sites: 2,
      schedules: 2,
      schedules_active: 1,
      webhooks: 1,
      webhooks_enabled: 1,
      secrets: 1,
      variables: 1,
      git_repositories: 1,
    },
    recent_runs: recentRuns,
    generated_at: '2026-01-17T10:10:00Z',
    ...overrides,
  };
}

/** Statuses the endpoint counts as occupying a slot (services/run_limits.py). */
// In-flight statuses, as the API counts them (IN_FLIGHT_RUN_STATUSES).
const ACTIVE_RUN_STATUSES: readonly RunListItem['status'][] = [
  'PENDING',
  'RUNNING',
  'PAUSED',
  'WAITING_APPROVAL',
  'WAITING_WINDOW',
];

/**
 * Flows with failed runs in the shared run store, worst first — the shape the
 * org-health endpoint returns, built from the rows the Runs screen will show.
 */
function failingFlowsFromRuns(runs: RunListItem[]): OrgHealth['failing_flows'] {
  const byFlow = new Map<string, OrgHealth['failing_flows'][number]>();
  // The field is named for a 24-hour window, so the fixture honours one rather
  // than counting every run the store has ever held.
  const cutoff = Date.now() - 24 * 60 * 60 * 1000;
  for (const run of runs) {
    if (run.deleted_at != null || run.finished_at == null) continue;
    if (new Date(run.finished_at).getTime() < cutoff) continue;
    const entry = byFlow.get(run.flow_name) ?? {
      flow_id: run.flow_id ?? null,
      flow_name: run.flow_name,
      failed_24h: 0,
      finished_24h: 0,
    };
    entry.finished_24h += 1;
    if (run.status === 'FAILED') entry.failed_24h += 1;
    byFlow.set(run.flow_name, entry);
  }
  return [...byFlow.values()]
    .filter((entry) => entry.failed_24h > 0)
    .sort((a, b) => b.failed_24h - a.failed_24h);
}

/**
 * This organization's own health snapshot, as an org admin sees it. Same
 * fail-open capability mock as the platform card below, so Home renders it.
 */
export function createOrgHealth(
  overrides: Partial<OrgHealth> = {},
  windowDays = 7,
  runs: RunListItem[] = getAllRuns(),
): OrgHealth {
  return {
    status: 'attention',
    org_id: '00000000-0000-0000-0000-000000000001',
    org_slug: 'default',
    org_name: 'Default Organization',
    window_days: windowDays,
    members: {
      total: 6,
      admins: 2,
      approvers: 3,
      signed_in_recently: 4,
      dormant: 1,
      never_signed_in: 1,
    },
    activity: {
      runs_by_people: 12,
      runs_by_automation: 30,
      contributors: 3,
      busiest_actors: [
        { actor: 'alice', runs: 8, failed: 2 },
        { actor: 'bob', runs: 4, failed: 0 },
      ],
    },
    approvals: { pending: 2, oldest_pending_seconds: 5400, unattended: false },
    // Overdue schedules are what puts the fixture in "attention", so the
    // badge and the warning both have something to render.
    schedules: { active: 3, overdue: 1, overdue_after_seconds: 300 },
    inventory_sync: {
      total: 2,
      ok: 2,
      failing: 0,
      partial: 0,
      running: 0,
      never_synced: 0,
      overdue: 0,
    },
    // Derived from the same run store the /runs mock serves, so following a
    // row's link lands on exactly the rows it counted. Hard-coding a flow name
    // here made the link open an empty list while the card claimed failures,
    // and an href-only assertion passed straight over it.
    failing_flows: failingFlowsFromRuns(runs),
    generated_at: '2026-01-17T10:10:00Z',
    ...overrides,
  };
}

/**
 * Deployment-wide health snapshot. Only platform admins receive this in the
 * app; the e2e capability mock is fail-open, so the Home page renders it.
 */
export function createPlatformHealth(overrides: Partial<PlatformHealth> = {}): PlatformHealth {
  return {
    status: 'healthy',
    subsystems: {
      database: { status: 'healthy', detail: null },
      temporal: { status: 'healthy', detail: null },
      secrets: { status: 'healthy', detail: null },
      object_storage: { status: 'healthy', detail: null },
    },
    workers: { online: 1, stale: 0, total: 1, assigned_runs: 2, out_of_step: [] },
    maintenance: {
      total: 10,
      healthy: 8,
      running: 0,
      failed: 0,
      overdue: 0,
      stale_running: 0,
      disabled: 2,
      never_run: 0,
      attention: [],
    },
    organizations: { total: 2, active: 2 },
    runs: { active_runs: 3, succeeded_24h: 5, failed_24h: 1 },
    task_queue: {
      name: 'hegemony-tasks',
      reachable: true,
      workflow_backlog: 0,
      activity_backlog: 0,
      oldest_backlog_seconds: 0,
      workflow_pollers: 1,
    },
    inventory_sync: {
      total: 2,
      ok: 2,
      failing: 0,
      partial: 0,
      running: 0,
      never_synced: 0,
      overdue: 0,
    },
    organizations_usage: [
      {
        org_id: '00000000-0000-0000-0000-000000000001',
        slug: 'default',
        name: 'Default Organization',
        is_active: true,
        active_runs: 2,
        failed_24h: 1,
      },
      {
        org_id: '00000000-0000-0000-0000-000000000003',
        slug: 'lab',
        name: 'Lab',
        is_active: true,
        active_runs: 1,
        failed_24h: 0,
      },
    ],
    generated_at: '2026-01-17T10:10:00Z',
    ...overrides,
  };
}

// ============================================================
// Standard mock data sets
// ============================================================

export const mockData = {
  sites: {
    headquarters: createSite({
      id: 'site-1',
      name: 'Headquarters',
      description: 'Main office location',
      location: 'New York, NY',
      tags: { region: 'us-east', tier: 'primary' },
    }),
    dataCenter1: createSite({
      id: 'site-2',
      name: 'Data Center 1',
      parent_id: 'site-1',
      description: 'Primary data center',
      location: 'Newark, NJ',
      tags: { type: 'dc' },
    }),
    branchOffice: createSite({
      id: 'site-3',
      name: 'Branch Office',
      description: 'Remote branch',
      location: 'Chicago, IL',
      tags: { region: 'us-central' },
    }),
  },

  devices: {
    router01: createDevice({
      id: 'device-1',
      name: 'router-01',
      hostname: 'router-01.example.com',
      mgmt_host: '192.168.1.1',
      site_id: 'site-1',
      tags: { role: 'core', location: 'dc1' },
    }),
    switch01: createDevice({
      id: 'device-2',
      attributes: { vendor: 'Cisco', model: 'C9300', current_version: '17.6.1' },
      name: 'switch-01',
      hostname: 'switch-01.example.com',
      mgmt_host: '192.168.1.2',
      site_id: 'site-1',
      tags: { role: 'access' },
    }),
  },

  flows: {
    preChangeChecks: createFlow({
      id: 'flow-1',
      name: 'Pre-Change Checks',
      description: 'Collect baseline evidence before changes',
      definition_json: createFlowDefinitionJson(),
    }),
    postChangeVerification: createFlow({
      id: 'flow-2',
      name: 'Post-Change Verification',
      description: 'Verify changes were successful',
      version: 2,
    }),
  },

  runs: {
    successRun: createRunListItem({
      id: 'run-1',
      name: 'upgrade-router-2026-01-17-001',
      status: 'SUCCESS',
      display_targets_json: { primary: ['router-01'] },
    }),
    runningRun: createRunListItem({
      id: 'run-2',
      name: 'check-switch-2026-01-17-002',
      status: 'RUNNING',
      display_targets_json: { primary: ['switch-01'] },
      finished_at: null,
      duration: null,
    }),
    failedRun: createRunListItem({
      id: 'run-3',
      name: 'failed-run-2026-01-16-001',
      status: 'FAILED',
      display_targets_json: { primary: ['router-01'] },
      duration: 120,
    }),
  },
};

export function getAllSites(): Site[] {
  return Object.values(mockData.sites).map((site) => ({
    ...site,
    tags: { ...site.tags },
  }));
}

function cloneJson<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

export function getAllDevices(): Device[] {
  return Object.values(mockData.devices).map((device) => ({
    ...device,
    access_config: cloneJson(device.access_config),
    tags: { ...device.tags },
  }));
}

export function getAllFlows(): Flow[] {
  return Object.values(mockData.flows);
}

export function getAllRuns(): RunListItem[] {
  return Object.values(mockData.runs);
}

// ============================================================
// File repository factories
// ============================================================

export function createFileRepository(overrides: Partial<FileRepository> = {}): FileRepository {
  const id = overrides.id || nextId('repo');
  return {
    id,
    name: `File Repository ${id}`,
    kind: 's3',
    endpoint_url: 'http://objectstore:9000',
    bucket: 'hegemony',
    prefix: 'files',
    config: {},
    access_key_id_ref_set: false,
    secret_access_key_ref_set: false,
    last_connected_at: null,
    is_default: false,
    managed: false,
    shared: false,
    created_at: '2026-01-10T10:00:00Z',
    updated_at: '2026-01-10T10:00:00Z',
    ...overrides,
  };
}

export function createRegistryCredential(
  overrides: Partial<RegistryCredential> = {},
): RegistryCredential {
  const id = overrides.id || nextId('registry-credential');
  return {
    id,
    host: 'ghcr.io',
    username: 'robot',
    password_ref: "{{ secret('vault://orgs/default/secrets/ghcr/token') }}",
    password_ref_set: true,
    description: null,
    last_connected_at: null,
    created_at: '2026-01-10T10:00:00Z',
    updated_at: null,
    shared: false,
    ...overrides,
  };
}

export function createTrustedCa(overrides: Partial<TrustedCa> = {}): TrustedCa {
  const id = overrides.id || nextId('trusted-ca');
  return {
    id,
    name: 'Lab PKI root',
    pem: '-----BEGIN CERTIFICATE-----\nMIIBlab\n-----END CERTIFICATE-----\n',
    subject: 'CN=Lab Root CA,O=Lab',
    fingerprint_sha256: '0123456789abcdef'.repeat(4),
    not_before: '2026-01-01T00:00:00Z',
    not_after: '2036-01-01T00:00:00Z',
    created_by: 'admin',
    created_at: '2026-01-10T10:00:00Z',
    updated_at: null,
    ...overrides,
  };
}

export function createSshHostKey(overrides: Partial<SshHostKey> = {}): SshHostKey {
  const id = overrides.id || nextId('ssh-host-key');
  return {
    id,
    host: '10.0.0.1',
    port: 22,
    key_type: 'ssh-ed25519',
    public_key: 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJxKoQ8wT0f8gRk3m4a0yq2Fj7v4l1q0Qm8zvXy9mZ1a',
    fingerprint: 'SHA256:mxkzZ3c7o2m6c0x1qKqvW1q8b0F4f2bXk3vYw0lR1aQ',
    source: 'learned',
    comment: null,
    learned_run_id: 'run-1',
    created_by: 'run:run-1/collect',
    created_at: '2026-10-01T08:00:00Z',
    ...overrides,
  };
}

export function createSshHostKeyRefusal(
  overrides: Partial<SshHostKeyRefusal> = {},
): SshHostKeyRefusal {
  return {
    id: overrides.id || nextId('ssh-host-key-refusal'),
    host: '10.0.0.1',
    port: 22,
    key_type: 'ssh-ed25519',
    public_key: 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIRebuiltHostKeyPresentedAfterReinstall01',
    fingerprint: 'SHA256:rebuiltPresentedFingerprint',
    run_id: 'run-9',
    step_id: 'collect',
    refused_at: '2026-10-16T14:57:12Z',
    ...overrides,
  };
}

export function createSshHostKeyExemption(
  overrides: Partial<SshHostKeyExemption> = {},
): SshHostKeyExemption {
  return {
    id: overrides.id || nextId('ssh-host-key-exemption'),
    host: '10.0.0.1',
    port: 22,
    comment: null,
    created_by: 'admin@example.com',
    created_at: '2026-10-16T15:00:00Z',
    ...overrides,
  };
}

export function createStoredFile(overrides: Partial<StoredFileSummary> = {}): StoredFileSummary {
  const id = overrides.id || nextId('file');
  return {
    id,
    file_repository_id: 'repo-default',
    type: 'file',
    filename: `ios-xe-17.9.4.bin`,
    size_bytes: 536870912, // 512 MB
    sha256: 'a'.repeat(64),
    source: 'upload',
    folder_path: '',
    tags: {},
    attributes: {},
    created_at: '2026-01-15T10:00:00Z',
    ...overrides,
  };
}

export const fileRepositoryMockData = {
  repositories: {
    defaultRepo: createFileRepository({
      id: 'repo-default',
      name: 'Internal object storage',
      is_default: true,
      managed: true,
    }),
    // Shared-org repository seen through the read-through: read-only here,
    // and its per-org default flag must never win the auto-select.
    sharedGolden: createFileRepository({
      id: 'repo-shared-golden',
      name: 'Golden Artifacts',
      bucket: 'meridian-golden',
      prefix: 'standards',
      is_default: true,
      shared: true,
    }),
  },
  files: {
    iosXe179: createStoredFile({
      id: 'file-1',
      filename: 'cat9k_iosxe.17.09.04.SPA.bin',
      size_bytes: 1073741824, // 1 GB
      sha256: 'abc123def456'.padEnd(64, '0'),
      attributes: { platform: 'IOS-XE', version: '17.9.4' },
    }),
    iosXe176: createStoredFile({
      id: 'file-2',
      filename: 'cat9k_iosxe.17.06.01.SPA.bin',
      size_bytes: 943718400, // 900 MB
      sha256: 'def789abc012'.padEnd(64, '0'),
      source: 'import',
      attributes: { platform: 'IOS-XE', version: '17.6.1' },
    }),
    nxos102: createStoredFile({
      id: 'file-3',
      filename: 'nxos64.10.2.3.M.bin',
      size_bytes: 2147483648, // 2 GB
      sha256: 'ghi345jkl678'.padEnd(64, '0'),
      attributes: { platform: 'NX-OS', version: '10.2.3' },
    }),
  },
};

// ============================================================
// Inventory provider factories
// ============================================================

/** An inventory provider config as the API returns it, with its defaults. */
export function createInventoryProvider(
  overrides: Partial<InventoryProviderConfigRead> = {},
): InventoryProviderConfigRead {
  return {
    id: overrides.id || nextId('provider'),
    provider_type: 'netbox',
    name: 'NetBox',
    enabled: true,
    config_version: 1,
    config_redacted: {},
    config_valid: true,
    sync_interval_seconds: 1800,
    delta_sync_enabled: false,
    full_reconcile_interval_seconds: 86400,
    step_sync_enabled: false,
    last_sync_status: null,
    last_sync_at: null,
    last_sync_error: null,
    next_sync_at: null,
    last_tested_at: null,
    last_test_ok: null,
    last_test_error: null,
    created_at: '2026-01-10T10:00:00Z',
    updated_at: null,
    created_by: 'e2e-user',
    updated_by: null,
    deleted_at: null,
    deleted_by: null,
    ...overrides,
  };
}

// ============================================================
// Git Repository factories
// ============================================================

export function createGitRepository(overrides: Partial<GitRepositoryRead> = {}): GitRepositoryRead {
  const id = overrides.id || nextId('gitrepo');
  return {
    id,
    name: `Git Repo ${id}`,
    url: 'git@github.com:org/infra-configs.git',
    branch: 'main',
    sync_stale_seconds: 300,
    allow_insecure_url: false,
    auth_secret_ref: null,
    ssh_key_secret_ref: "{{ secret('vault://ssh/github/private_key') }}",
    auth_secret_ref_set: false,
    ssh_key_secret_ref_set: true,
    last_connected_at: null,
    created_at: '2026-03-01T10:00:00Z',
    updated_at: null,
    created_by: 'admin',
    shared: false,
    ...overrides,
  };
}

export const gitRepositoryMockData = {
  repos: {
    infraConfigs: createGitRepository({
      id: 'gitrepo-1',
      name: 'Infra Configs',
      url: 'git@github.com:org/infra-configs.git',
      branch: 'main',
      ssh_key_secret_ref: "{{ secret('vault://ssh/github/private_key') }}",
      ssh_key_secret_ref_set: true,
      last_connected_at: '2026-03-15T08:00:00Z',
    }),
    labBackups: createGitRepository({
      id: 'gitrepo-2',
      name: 'Lab Backups',
      url: 'https://github.com/org/lab-backups.git',
      branch: 'develop',
      auth_secret_ref: "{{ secret('vault://tokens/github/pat') }}",
      ssh_key_secret_ref: null,
      auth_secret_ref_set: true,
      ssh_key_secret_ref_set: false,
    }),
  },
};

export function getAllGitRepositories(): GitRepositoryRead[] {
  return Object.values(gitRepositoryMockData.repos);
}

export function getAllFileRepositories(): FileRepository[] {
  return Object.values(fileRepositoryMockData.repositories);
}

export function getAllStoredFiles(): StoredFileSummary[] {
  return Object.values(fileRepositoryMockData.files);
}

// ============================================================
// Schedule factories
// ============================================================

export function createSchedule(overrides: Partial<ScheduleListItem> = {}): ScheduleListItem {
  const id = overrides.id || nextId('schedule');
  const now = new Date();
  const nextRun = new Date(now.getTime() + 3600000); // 1 hour from now

  return {
    id,
    name: `Schedule ${id}`,
    flow_id: 'flow-1',
    flow_name: 'Pre-Change Checks',
    flow_definition_version: 1,
    schedule_type: 'one_time' as ScheduleType,
    status: 'active' as ScheduleStatus,
    run_at: nextRun.toISOString(),
    cron_expression: null,
    interval_seconds: null,
    timezone: 'UTC',
    last_run_at: null,
    next_run_at: nextRun.toISOString(),
    created_at: now.toISOString(),
    shared: false,
    ...overrides,
  };
}

export const scheduleMockData = {
  schedules: {
    dailyChecks: createSchedule({
      id: 'a0000000-0000-4000-8000-000000000001',
      name: 'Daily Health Checks',
      flow_id: 'flow-1',
      flow_name: 'Pre-Change Checks',
      schedule_type: 'recurring' as ScheduleType,
      status: 'active' as ScheduleStatus,
      run_at: null,
      cron_expression: '0 2 * * *',
      interval_seconds: null,
      timezone: 'America/New_York',
      next_run_at: new Date(Date.now() + 7200000).toISOString(),
    }),
    weeklyBackup: createSchedule({
      id: 'a0000000-0000-4000-8000-000000000002',
      name: 'Weekly Backup',
      flow_id: 'flow-2',
      flow_name: 'Post-Change Verification',
      schedule_type: 'recurring' as ScheduleType,
      status: 'active' as ScheduleStatus,
      run_at: null,
      cron_expression: '0 0 * * 0',
      interval_seconds: null,
      timezone: 'UTC',
      next_run_at: new Date(Date.now() + 86400000).toISOString(),
    }),
    maintenanceWindow: createSchedule({
      id: 'a0000000-0000-4000-8000-000000000003',
      name: 'Maintenance Window',
      schedule_type: 'one_time' as ScheduleType,
      status: 'active' as ScheduleStatus,
      run_at: new Date(Date.now() + 172800000).toISOString(),
      next_run_at: new Date(Date.now() + 172800000).toISOString(),
    }),
    completedUpgrade: createSchedule({
      id: 'a0000000-0000-4000-8000-000000000004',
      name: 'Completed Upgrade Schedule',
      schedule_type: 'one_time' as ScheduleType,
      status: 'completed' as ScheduleStatus,
      run_at: new Date(Date.now() - 86400000).toISOString(),
      next_run_at: null,
      last_run_at: new Date(Date.now() - 86400000).toISOString(),
    }),
  },
};

export function getAllSchedules(): ScheduleListItem[] {
  return Object.values(scheduleMockData.schedules);
}

// ============================================================
// Webhook endpoint factories
// ============================================================

export function createWebhookEndpoint(
  overrides: Partial<WebhookEndpointListItem> = {},
): WebhookEndpointListItem {
  const id = overrides.id || nextId('webhook');
  return {
    id,
    name: `Webhook ${id}`,
    enabled: true,
    flow_id: 'flow-1',
    flow_name: 'Pre-Change Checks',
    auth_mode: 'hmac_sha256' as WebhookAuthMode,
    last_triggered_at: null,
    created_at: '2026-01-10T10:00:00Z',
    deleted_at: null,
    shared: false,
    ...overrides,
  };
}

// ============================================================
// Platform Sync factories
// ============================================================

export function createPlatformSyncProfileRead(
  overrides: Partial<PlatformSyncProfileRead> = {},
): PlatformSyncProfileRead {
  const id = overrides.id || nextId('ps-profile');
  return {
    id,
    name: `Platform Sync ${id}`,
    description: 'Platform backup profile',
    git_repo_id: 'gitrepo-1',
    branch: 'main',
    base_path: 'platform/prod',
    enabled: true,
    schedule_enabled: true,
    schedule_interval_seconds: 300,
    included_families: ['flow', 'device', 'site'],
    excluded_families: [],
    last_export_sha: null,
    last_bundle_hash: null,
    last_run_id: null,
    last_run_status: null,
    last_run_at: null,
    last_error: null,
    created_at: '2026-04-20T10:00:00Z',
    updated_at: '2026-04-20T10:00:00Z',
    created_by: 'admin',
    updated_by: 'admin',
    deleted_at: null,
    ...overrides,
  };
}

export function toPlatformSyncProfileListItem(
  profile: PlatformSyncProfileRead,
): PlatformSyncProfileListItem {
  return {
    id: profile.id,
    name: profile.name,
    git_repo_id: profile.git_repo_id,
    branch: profile.branch,
    base_path: profile.base_path,
    enabled: profile.enabled,
    schedule_enabled: profile.schedule_enabled,
    schedule_interval_seconds: profile.schedule_interval_seconds,
    last_run_status: profile.last_run_status,
    last_run_at: profile.last_run_at,
    deleted_at: profile.deleted_at,
  };
}

export function createPlatformSyncRun(
  overrides: Partial<PlatformSyncRunListItem> = {},
): PlatformSyncRunListItem {
  const id = overrides.id || nextId('ps-run');
  return {
    id,
    operation: 'export',
    trigger_source: 'manual',
    status: 'success',
    started_at: '2026-04-28T10:00:00Z',
    finished_at: '2026-04-28T10:00:10Z',
    duration_ms: 10000,
    source_sha: 'source-sha-1',
    result_sha: 'result-sha-1',
    counts: { create: 2, delete: 0, noop: 3 },
    ...overrides,
  };
}

export const platformSyncMockData = {
  profiles: {
    primary: createPlatformSyncProfileRead({
      id: 'ps-profile-1',
      name: 'Primary Platform Backup',
      git_repo_id: 'gitrepo-1',
      branch: 'main',
      base_path: 'platform/prod',
      last_run_status: 'success',
      last_run_at: '2026-04-28T10:01:00Z',
      last_run_id: 'ps-run-1',
    }),
  },
  runs: {
    primary: [
      createPlatformSyncRun({ id: 'ps-run-1', operation: 'export', status: 'success' }),
      // Recorded before Git stopped applying to the platform; still listed as history.
      createPlatformSyncRun({
        id: 'ps-run-2',
        operation: 'apply',
        status: 'conflict',
        started_at: '2026-04-27T09:00:00Z',
        finished_at: '2026-04-27T09:00:08Z',
      }),
    ],
  },
};

export function getAllPlatformSyncProfiles(): PlatformSyncProfileRead[] {
  return Object.values(platformSyncMockData.profiles);
}

// ============================================================
// Audit log entries
// ============================================================

/** The shape the API returns for one audit log entry (see AuditLogEntry). */
export interface AuditLogEntryFixture {
  id: string;
  ts: string;
  org_id: string | null;
  event_type: string;
  actor_sub: string | null;
  actor_username: string | null;
  actor_auth_method: string | null;
  resource_type: string | null;
  resource_id: string | null;
  resource_name: string | null;
  action: string;
  outcome: string;
  details_json: Record<string, unknown> | null;
  client_ip: string | null;
  user_agent: string | null;
}

/** The seeded default organization the mocked session is active in. */
const DEFAULT_ORG_ID = '00000000-0000-0000-0000-000000000001';
export const AUDIT_DEVICE_ID = '11111111-1111-4111-8111-111111111111';
export const AUDIT_ENTRY_DEVICE_UPDATE = 'aaaaaaaa-0000-4000-8000-000000000001';
export const AUDIT_ENTRY_SITE_RESTORE = 'aaaaaaaa-0000-4000-8000-000000000002';
export const AUDIT_ENTRY_SCHEDULED_RUN = 'aaaaaaaa-0000-4000-8000-000000000003';
export const AUDIT_ENTRY_FLOW_UPDATE = 'aaaaaaaa-0000-4000-8000-000000000004';
export const AUDIT_ENTRY_DENIED = 'aaaaaaaa-0000-4000-8000-000000000005';
export const AUDIT_ENTRY_PLATFORM = 'aaaaaaaa-0000-4000-8000-000000000006';
export const AUDIT_ENTRY_TRUNCATED = 'aaaaaaaa-0000-4000-8000-000000000007';
export const AUDIT_ENTRY_SECRET_UPDATE = 'aaaaaaaa-0000-4000-8000-000000000008';
export const AUDIT_ENTRY_SECRET_CREATE = 'aaaaaaaa-0000-4000-8000-000000000009';

function auditTs(minutesAgo: number): string {
  return new Date(Date.now() - minutesAgo * 60_000).toISOString();
}

/** A representative audit history: every entry shape the UI has to render. */
export function getAllAuditLogEntries(): AuditLogEntryFixture[] {
  return [
    {
      id: AUDIT_ENTRY_DEVICE_UPDATE,
      ts: auditTs(5),
      org_id: DEFAULT_ORG_ID,
      event_type: 'entity.updated',
      actor_sub: 'pat:3f2c1a00-0000-4000-8000-000000000042',
      actor_username: 'ci-bot',
      actor_auth_method: 'pat',
      resource_type: 'device',
      resource_id: AUDIT_DEVICE_ID,
      resource_name: 'core-router-01',
      action: 'update',
      outcome: 'success',
      details_json: {
        before: { name: 'core-router-01', hostname: 'core-router-01.old', tags: { role: 'edge' } },
        after: { name: 'core-router-01', hostname: 'core-router-01.lab', tags: { role: 'core' } },
        changes: {
          hostname: { from: 'core-router-01.old', to: 'core-router-01.lab' },
          tags: { from: { role: 'edge' }, to: { role: 'core' } },
        },
        request: { method: 'PATCH', path: `/devices/${AUDIT_DEVICE_ID}` },
      },
      client_ip: '10.20.30.40',
      user_agent: 'hegemony-cli/2.3.0',
    },
    {
      id: AUDIT_ENTRY_SITE_RESTORE,
      ts: auditTs(30),
      org_id: DEFAULT_ORG_ID,
      event_type: 'entity.restored',
      actor_sub: 'dev-user',
      actor_username: 'dev',
      actor_auth_method: 'jwt',
      resource_type: 'site',
      resource_id: '22222222-2222-4222-8222-222222222222',
      resource_name: 'Edge DC',
      action: 'restore',
      outcome: 'success',
      details_json: {
        after: { name: 'Edge DC', deleted_at: null },
        request: { method: 'POST', path: '/sites/22222222-2222-4222-8222-222222222222/restore' },
      },
      client_ip: '192.168.1.10',
      user_agent: 'Mozilla/5.0',
    },
    {
      id: AUDIT_ENTRY_SCHEDULED_RUN,
      ts: auditTs(60),
      org_id: DEFAULT_ORG_ID,
      event_type: 'run.started',
      actor_sub: 'system:scheduler',
      actor_username: 'system:scheduler',
      actor_auth_method: 'system',
      resource_type: 'run',
      resource_id: '33333333-3333-4333-8333-333333333333',
      resource_name: 'Nightly backup',
      action: 'start',
      outcome: 'success',
      details_json: { trigger_source: 'schedule', schedule_id: 'sched-1' },
      client_ip: null,
      user_agent: null,
    },
    {
      id: AUDIT_ENTRY_FLOW_UPDATE,
      ts: auditTs(120),
      org_id: DEFAULT_ORG_ID,
      event_type: 'entity.updated',
      actor_sub: 'dev-user',
      actor_username: 'dev',
      actor_auth_method: 'jwt',
      resource_type: 'flow',
      resource_id: '44444444-4444-4444-8444-444444444444',
      resource_name: 'Deploy flow',
      action: 'update',
      outcome: 'success',
      details_json: {
        before: { name: 'Deploy flow', definition_json: { sha256: 'a'.repeat(64), bytes: 4096 } },
        after: { name: 'Deploy flow', definition_json: { sha256: 'b'.repeat(64), bytes: 4200 } },
        changes: {
          definition_json: {
            from: { sha256: 'a'.repeat(64), bytes: 4096 },
            to: { sha256: 'b'.repeat(64), bytes: 4200 },
          },
        },
        definition_diff: {
          format: 'unified-yaml',
          patch: [
            '--- before.yaml',
            '+++ after.yaml',
            '@@ -9,7 +9,11 @@',
            '   nodes:',
            '     - handler: probe.connectivity',
            '       id: deploy',
            '-      name: Deploy to staging',
            '+      name: Deploy to production',
            '+    - handler: notify.send',
            '+      id: notify_ops',
            '+      name: Notify ops',
          ].join('\n'),
        },
        operation: 'save_draft',
        request: { method: 'POST', path: '/flows/44444444-4444-4444-8444-444444444444/draft' },
      },
      client_ip: '192.168.1.10',
      user_agent: 'Mozilla/5.0',
    },
    {
      id: AUDIT_ENTRY_DENIED,
      ts: auditTs(180),
      org_id: DEFAULT_ORG_ID,
      event_type: 'authz.denied',
      actor_sub: 'pat:3f2c1a00-0000-4000-8000-000000000042',
      actor_username: 'ci-bot',
      actor_auth_method: 'pat',
      resource_type: 'api_route',
      resource_id: 'POST /variables',
      resource_name: null,
      action: 'access',
      outcome: 'denied',
      details_json: {
        status_code: 403,
        reason: 'org_role',
        required_roles: ['admin'],
        effective_roles: ['viewer'],
        request: { method: 'POST', path: '/variables' },
      },
      client_ip: '10.20.30.40',
      user_agent: 'hegemony-cli/2.3.0',
    },
    {
      id: AUDIT_ENTRY_PLATFORM,
      ts: auditTs(240),
      org_id: null,
      event_type: 'api_token.revoked',
      actor_sub: 'dev-user',
      actor_username: 'dev',
      actor_auth_method: 'jwt',
      resource_type: 'personal_access_token',
      resource_id: '55555555-5555-4555-8555-555555555555',
      resource_name: 'deploy-token',
      action: 'revoke',
      outcome: 'success',
      details_json: { before: { name: 'deploy-token', revoked_at: null } },
      client_ip: '192.168.1.10',
      user_agent: 'Mozilla/5.0',
    },
    {
      id: AUDIT_ENTRY_TRUNCATED,
      ts: auditTs(300),
      org_id: DEFAULT_ORG_ID,
      event_type: 'config_exchange.import',
      actor_sub: 'dev-user',
      actor_username: 'dev',
      actor_auth_method: 'jwt',
      resource_type: 'config_exchange',
      resource_id: 'cx-run-1',
      resource_name: null,
      action: 'import',
      outcome: 'success',
      details_json: {
        changes: { sites: { from: 3, to: 5 } },
        truncated: true,
        before_digest: { sha256: 'c'.repeat(64), bytes: 90000 },
        after_digest: { sha256: 'd'.repeat(64), bytes: 91000 },
      },
      client_ip: '192.168.1.10',
      user_agent: 'Mozilla/5.0',
    },
    {
      id: AUDIT_ENTRY_SECRET_UPDATE,
      ts: auditTs(400),
      org_id: DEFAULT_ORG_ID,
      event_type: 'entity.updated',
      actor_sub: 'dev-user',
      actor_username: 'dev',
      actor_auth_method: 'jwt',
      resource_type: 'secret',
      resource_id: 'secret-1',
      resource_name: 'discord-webhook',
      action: 'update',
      outcome: 'success',
      details_json: {
        before: { name: 'discord-webhook', description: null, keys: ['url'] },
        after: { name: 'discord-webhook', description: 'Ops channel', keys: ['url'] },
        changes: { description: { from: null, to: 'Ops channel' } },
        keys_updated: [],
        request: { method: 'PATCH', path: '/secrets/secret-1' },
      },
      client_ip: '192.168.1.10',
      user_agent: 'Mozilla/5.0',
    },
    {
      id: AUDIT_ENTRY_SECRET_CREATE,
      ts: auditTs(500),
      org_id: DEFAULT_ORG_ID,
      event_type: 'entity.created',
      actor_sub: 'dev-user',
      actor_username: 'dev',
      actor_auth_method: 'jwt',
      resource_type: 'secret',
      resource_id: 'secret-1',
      resource_name: 'discord-webhook',
      action: 'create',
      outcome: 'success',
      details_json: {
        after: { name: 'discord-webhook', description: null, keys: ['url'] },
        request: { method: 'POST', path: '/secrets' },
      },
      client_ip: '192.168.1.10',
      user_agent: 'Mozilla/5.0',
    },
  ];
}
