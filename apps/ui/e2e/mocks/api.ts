// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Shared API mocking utilities for E2E tests.
 *
 * Provides a centralized way to mock API endpoints with type-safe data.
 */

import { readFileSync } from 'node:fs';
import { Page } from '@playwright/test';
import type {
  Device,
  Site,
  RunListItem,
  RunDescendantRef,
  RunDescendantSummary,
  RunTree,
  RunTreeNode,
  Flow,
  FileRepository,
  FileRepositoryTestConnectionResult,
  RegistryCredential,
  RegistryCredentialTestResult,
  TrustedCa,
  SshHostKey,
  SshHostKeyExemption,
  SshHostKeyMode,
  SshHostKeyRefusal,
  FileUsageResponse,
  SecretRead,
  SecretBackendInfo,
  StoredFileSummary,
  StoredFileUpdate,
  Variable,
  ScheduleListItem,
  GitRepositoryRead,
  InventoryObjectRead,
  InventoryProviderConfigRead,
  MaintenanceJobRead,
  WebhookEndpointListItem,
  PlatformSyncProfileRead,
  PlatformSyncResourceFamily,
  PlatformSyncRunListItem,
} from '../../src/api/contract';
import {
  createDashboardStats,
  createOrgHealth,
  createPlatformHealth,
  getAllSites,
  getAllDevices,
  getAllFlows,
  getAllRuns,
  getAllFileRepositories,
  getAllStoredFiles,
  getAllSchedules,
  getAllGitRepositories,
  getAllPlatformSyncProfiles,
  platformSyncMockData,
  toPlatformSyncProfileListItem,
  buildSiteTree,
  getAllAuditLogEntries,
  createInventoryProvider,
} from './factories';
import stepHandlerTypesFixture from '../fixtures/step-handler-types.json' with { type: 'json' };

/** Policies the permissions editor offers for an ordinary, editable route. */
export const ROUTE_POLICIES = [
  'viewer',
  'auditor',
  'operator',
  'editor',
  'approver',
  'admin',
  'authenticated',
  'disabled',
];

/**
 * Tracks unmocked `/api/*` requests intercepted by the catch-all route, per page.
 * Asserted empty after each test by the base fixture so contract drift fails loudly
 * with a clean, aggregated message instead of a timing-sensitive unhandled rejection.
 */
const unhandledApiRequests = new WeakMap<Page, string[]>();
const trackedApiPages = new WeakSet<Page>();

function getOrCreateUnhandledApiRequests(page: Page): string[] {
  const existing = unhandledApiRequests.get(page);
  if (existing) {
    return existing;
  }

  const unhandled: string[] = [];
  unhandledApiRequests.set(page, unhandled);
  return unhandled;
}

/** Returns the list of unmocked `/api/*` requests seen by `page` (newest last). */
export function getUnhandledApiRequests(page: Page): string[] {
  return unhandledApiRequests.get(page) ?? [];
}

/** The release of the UI under test: vite.config.ts stamps the same value into the bundle. */
export const E2E_UI_VERSION = (
  JSON.parse(readFileSync(new URL('../../package.json', import.meta.url), 'utf8')) as {
    version: string;
  }
).version;

/** The signed-in user `/api/auth/me` returns in E2E runs. */
export const E2E_DEV_USER = {
  sub: 'e2e-user',
  username: 'dev',
  email: 'dev@localhost',
  realm_roles: ['admin', 'editor', 'operator', 'auditor'],
  client_roles: ['admin'],
  groups: [],
  all_roles: ['admin', 'editor', 'operator', 'auditor'],
  is_service_account: false,
  service_account_client_id: null,
};

/**
 * Ensures a per-page catch-all `/api/*` route is active before tests run.
 * This keeps unmocked request detection working even if a test forgets to call
 * `setupApiMocks(page)` before exercising the app.
 */
export async function ensureApiMockTracking(page: Page): Promise<void> {
  const unhandled = getOrCreateUnhandledApiRequests(page);
  if (trackedApiPages.has(page)) {
    return;
  }

  trackedApiPages.add(page);
  await page.route(/^https?:\/\/[^/]+\/api\/.+/, async (route) => {
    const url = route.request().url();
    const method = route.request().method();
    unhandled.push(`${method} ${url}`);
    await route.fulfill({ status: 599, json: { error: 'unmocked', method, url } });
  });

  // The RBAC capabilities gate is fetched by every page that renders a
  // PermissionButton or RequirePermission (list pages, create pages). Serve an
  // empty capability set so the UI's fail-open default treats all routes as
  // allowed — matching the admin principal the auth/me mock returns — and so
  // this endpoint never trips the unmocked-request tripwire. Registered after
  // the catch-all so it wins; GET-only, other verbs fall through to be tracked.
  await page.route('**/api/auth/capabilities', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ status: 200, json: { items: [] } });
    } else {
      await route.fallback();
    }
  });

  // The user menu shows the API's release. Default to the release of the UI
  // under test, with no recorded build, so no spec sees the "page is from
  // another release" warning unless it registers its own answer after this one.
  await page.route('**/api/system/version', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        status: 200,
        json: { version: E2E_UI_VERSION, commit: 'unknown', build_date: 'unknown' },
      });
    } else {
      await route.fallback();
    }
  });

  // The sidebar asks which object types actually have rows, on every page. Default to
  // none, matching the default object-types mock's empty manifest list; a spec that
  // serves object types registers its own counts after this one, which then wins.
  await page.route('**/api/inventory/object-types/counts*', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ status: 200, json: { counts: {} } });
    } else {
      await route.fallback();
    }
  });

  // The sidebar asks which extensions are enabled, on every page, to add their
  // menu entries. Default to none; a spec that serves extensions registers its
  // own route after this one, which then wins.
  await page.route('**/api/extensions', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ status: 200, json: { items: [] } });
    } else {
      await route.fallback();
    }
  });

  // Every run-detail view opens the run-event SSE stream (the Logs tab keys
  // on output events from any handler), which first mints a single-use BFF
  // ticket. Serve both by default so tests that don't exercise streaming
  // never trip the unmocked-request tripwire; streaming-focused specs
  // register their own richer routes afterwards, which take precedence.
  await page.route('**/api/auth/bff/ticket', async (route) => {
    if (route.request().method() === 'POST') {
      await route.fulfill({ status: 200, json: { ticket: 'e2e-default-ticket', expires_in: 30 } });
    } else {
      await route.fallback();
    }
  });
  await page.route(/\/api\/bff\/runs\/([^/]+)\/events\/stream/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    const match = route
      .request()
      .url()
      .match(/\/api\/bff\/runs\/([^/]+)\/events\/stream/);
    const runId = match ? match[1] : 'unknown';
    const body =
      `event: connected\ndata: ${JSON.stringify({ run_id: runId })}\n\n` +
      `event: complete\ndata: ${JSON.stringify({ run_id: runId, status: 'SUCCESS', last_seq: null })}\n\n`;
    await route.fulfill({
      status: 200,
      contentType: 'text/event-stream',
      headers: { 'Cache-Control': 'no-cache', Connection: 'keep-alive' },
      body,
    });
  });
}

/** Step names the run mocks report, by run id (the mock runs carry no step runs). */
export type MockRunSteps = Record<string, { parentStep?: string; failedStep?: string }>;

/** The runs below `rootId`, shallowest first, siblings oldest first, as the API walks them. */
function mockDescendants(
  runs: RunListItem[],
  rootId: string,
): Array<{ run: RunListItem; depth: number }> {
  const childrenOf = (parentId: string) =>
    runs
      .filter((run) => run.parent_run_id === parentId && run.deleted_at == null)
      .sort((a, b) => a.created_at.localeCompare(b.created_at));
  const found: Array<{ run: RunListItem; depth: number }> = [];
  const queue = [{ id: rootId, depth: 0 }];
  while (queue.length > 0) {
    const { id, depth } = queue.shift() as { id: string; depth: number };
    for (const child of childrenOf(id)) {
      found.push({ run: child, depth: depth + 1 });
      queue.push({ id: child.id, depth: depth + 1 });
    }
  }
  return found;
}

/** `RunListItem.descendants` for a run, computed from the mock runs' parent links. */
function mockDescendantSummary(
  runs: RunListItem[],
  runId: string,
  steps: MockRunSteps,
): RunDescendantSummary {
  const below = mockDescendants(runs, runId);
  const statusCounts: Record<string, number> = {};
  for (const { run } of below) statusCounts[run.status] = (statusCounts[run.status] ?? 0) + 1;
  const ref = ({ run, depth }: { run: RunListItem; depth: number }): RunDescendantRef => ({
    run_id: run.id,
    run_name: run.name,
    flow_name: run.flow_name,
    flow_definition_version: run.flow_definition_version ?? null,
    status: run.status,
    depth,
    parent_step_name: steps[run.id]?.parentStep ?? null,
    failed_step_id: null,
    failed_step_name: run.status === 'FAILED' ? (steps[run.id]?.failedStep ?? null) : null,
  });
  // Same order as the API: earliest to finish failed, the deepest on a tie.
  const failure = below
    .filter(({ run }) => run.status === 'FAILED')
    .sort(
      (a, b) =>
        (a.run.finished_at ?? '\uffff').localeCompare(b.run.finished_at ?? '\uffff') ||
        b.depth - a.depth,
    )[0];
  const waiting = below
    .filter(({ run }) => run.status === 'WAITING_APPROVAL')
    .sort((a, b) => b.depth - a.depth || a.run.created_at.localeCompare(b.run.created_at))[0];
  return {
    total: below.length,
    status_counts: statusCounts,
    first_failure: failure ? ref(failure) : null,
    first_waiting_approval: waiting ? ref(waiting) : null,
  };
}

/** `GET /runs/{id}/tree` from the mock runs: depth first, siblings oldest first. */
function mockRunTree(runs: RunListItem[], rootId: string, steps: MockRunSteps): RunTree {
  const childrenOf = (parentId: string) =>
    runs
      .filter((run) => run.parent_run_id === parentId && run.deleted_at == null)
      .sort((a, b) => a.created_at.localeCompare(b.created_at));
  const nodes: RunTreeNode[] = [];
  const walk = (parentId: string, depth: number) => {
    for (const child of childrenOf(parentId)) {
      nodes.push({
        id: child.id,
        name: child.name,
        parent_run_id: parentId,
        parent_step_run_id: child.parent_step_run_id ?? null,
        parent_step_name: steps[child.id]?.parentStep ?? null,
        depth,
        status: child.status,
        flow_id: child.flow_id ?? null,
        flow_name: child.flow_name,
        flow_definition_version: child.flow_definition_version ?? null,
        display_targets_json: child.display_targets_json ?? {},
        created_at: child.created_at,
        started_at: child.started_at ?? null,
        finished_at: child.finished_at ?? null,
        duration: child.duration ?? null,
        child_count: childrenOf(child.id).length,
      });
      walk(child.id, depth + 1);
    }
  };
  walk(rootId, 1);
  return { run_id: rootId, nodes, truncated: false, max_nodes: 500 };
}

/** The API's trigger kinds (TRIGGER_KIND_FILTERS in apps/api/routers/runs.py). */
function mockTriggerKind(run: RunListItem): string {
  if (run.parent_run_id) return 'subflow';
  if (run.schedule_name) return 'schedule';
  if (run.created_by === 'webhook') return 'webhook';
  return 'manual';
}

export interface MockApiOptions {
  sites?: Site[];
  devices?: Device[];
  flows?: Flow[];
  /** Child runs are runs with a parent_run_id; the grouped list and tree derive from it. */
  runs?: RunListItem[];
  /** Step names for the child runs among `runs`; see MockRunSteps. */
  runSteps?: MockRunSteps;
  fileRepositories?: FileRepository[];
  storedFiles?: StoredFileSummary[];
  schedules?: ScheduleListItem[];
  webhooks?: WebhookEndpointListItem[];
  secrets?: SecretRead[];
  secretBackends?: SecretBackendInfo[];
  gitRepositories?: GitRepositoryRead[];
  maintenanceJobs?: MaintenanceJobRead[];
  platformSyncProfiles?: PlatformSyncProfileRead[];
  inventoryProviders?: InventoryProviderConfigRead[];
  variables?: Variable[];
  /** Outcome served by the file-repository test-connection mock. */
  fileRepositoryTestResult?: FileRepositoryTestConnectionResult;
  registryCredentials?: RegistryCredential[];
  /** Outcome served by the registry-credential login test mock. */
  registryCredentialTestResult?: RegistryCredentialTestResult;
  /** The organization's trusted CAs (default: none). */
  trustedCas?: TrustedCa[];
  /** The organization's trusted SSH host keys (default: none). */
  sshHostKeys?: SshHostKey[];
  /** How the organization's steps check host keys (default: accept_new). */
  sshHostKeyMode?: SshHostKeyMode;
  /** The last key each host was refused for (default: none). */
  sshHostKeyRefusals?: SshHostKeyRefusal[];
  /** The hosts whose key may change (default: none). */
  sshHostKeyExemptions?: SshHostKeyExemption[];
  /** Usage served by the file usage mock (delete blockers). */
  fileUsage?: FileUsageResponse;
  /** `safe_details` served by the inventory provider test-connection mock. */
  inventoryProviderTestDetails?: Record<string, unknown>;
  /** Capabilities the mocked NetBox provider type declares. */
  inventoryProviderCapabilities?: string[];
  /** Outcome served by the inventory provider discover mock. */
  inventoryProviderDiscovery?: Record<string, unknown>;
  /** Object types the manifest gains once discovery has run, as it does in reality. */
  inventoryObjectTypesAfterDiscovery?: Record<string, unknown>[];
  /**
   * Generic inventory objects the resolve route answers from, by exact provider id,
   * object type and external id. Anything else is a 404, the "not synced" answer.
   */
  inventoryObjects?: InventoryObjectRead[];
}

/**
 * Set up all API mocks for a page.
 * Uses default mock data from factories if not provided.
 */
/** The Jira approval provider as GET /approvals/providers reports it (trimmed). */
export const JIRA_APPROVAL_PROVIDER = {
  id: 'jira',
  title: 'Jira',
  description: 'Decided by the status of a Jira issue.',
  config_schema: {
    type: 'object',
    properties: {
      url: { type: 'string', title: 'Jira URL', minLength: 1 },
      auth_type: {
        type: 'string',
        title: 'Authentication',
        enum: ['basic', 'bearer'],
        default: 'basic',
        x_option_labels: {
          basic: 'Basic (email and API token)',
          bearer: 'Bearer (personal access token)',
        },
      },
      username: {
        type: 'string',
        title: 'Username',
        default: '',
        x_show_when: { field: 'auth_type', value: 'basic' },
      },
      api_token: { type: 'string', title: 'API Token', minLength: 1 },
      issue_key: { type: 'string', title: 'Issue Key', minLength: 1 },
      approve_statuses: { type: 'array', title: 'Approve Statuses', items: { type: 'string' } },
      option_statuses: {
        type: 'object',
        title: 'Option Statuses',
        additionalProperties: { type: 'string' },
        x_widget: 'env-vars',
      },
      verify_tls: {
        type: 'boolean',
        title: 'Verify TLS certificate',
        default: true,
        x_advanced: true,
      },
    },
    required: ['url', 'api_token', 'issue_key'],
  },
  secret_fields: ['api_token', 'ca_bundle'],
  supports_options: true,
  default_poll_interval_seconds: 60,
  min_poll_interval_seconds: 15,
};

export async function setupApiMocks(page: Page, options: MockApiOptions = {}): Promise<void> {
  await ensureApiMockTracking(page);

  const sites = options.sites ?? getAllSites();
  const devices = options.devices ?? getAllDevices();
  const flows = options.flows ?? getAllFlows();
  const runs = options.runs ?? getAllRuns();
  const runSteps = options.runSteps ?? {};
  const fileRepositories = options.fileRepositories ?? getAllFileRepositories();
  const registryCredentials = options.registryCredentials ?? [];
  const sshHostKeys = options.sshHostKeys ?? [];
  const trustedCas = options.trustedCas ?? [];
  const sshHostKeyPolicy = { mode: options.sshHostKeyMode ?? ('accept_new' as SshHostKeyMode) };
  const sshHostKeyRefusals = options.sshHostKeyRefusals ?? [];
  const sshHostKeyExemptions = options.sshHostKeyExemptions ?? [];
  const storedFiles = options.storedFiles ?? getAllStoredFiles();
  const repositoryFolders: Record<string, string[]> = Object.fromEntries(
    fileRepositories.map((repo) => [repo.id, []]),
  );
  const schedules = options.schedules ?? getAllSchedules();
  const gitRepositories = options.gitRepositories ?? getAllGitRepositories();
  const platformSyncProfiles = options.platformSyncProfiles ?? getAllPlatformSyncProfiles();
  const inventoryProviders = options.inventoryProviders ?? [];
  const variables = options.variables ?? [];
  const platformSyncRunsByProfile = new Map<string, PlatformSyncRunListItem[]>(
    Object.entries(platformSyncMockData.runs).map(([key, value]) => [
      key === 'primary' ? 'ps-profile-1' : key,
      [...value],
    ]),
  );
  const maintenanceJobs =
    options.maintenanceJobs ??
    ([
      {
        name: 'run_status_sync',
        description: 'Reconciles stale non-terminal run rows with Temporal workflow state.',
        enabled: true,
        interval_seconds: 300,
        lease_seconds: 600,
        last_status: 'SUCCESS',
        last_started_at: '2026-04-27T10:00:00Z',
        last_finished_at: '2026-04-27T10:00:04Z',
        next_run_at: '2026-04-27T10:05:04Z',
        last_duration_ms: 4200,
        last_scanned: 8,
        last_affected: 2,
        last_error: null,
        notes: { missing_workflows: 1 },
        is_overdue: false,
        is_running_stale: false,
        health: 'healthy',
      },
      {
        name: 'approval_timeouts',
        description: 'Expires pending approval requests whose configured timeout elapsed.',
        enabled: true,
        interval_seconds: 300,
        lease_seconds: 600,
        last_status: 'FAILED',
        last_started_at: '2026-04-27T09:56:00Z',
        last_finished_at: '2026-04-27T09:56:01Z',
        next_run_at: '2026-04-27T10:01:01Z',
        last_duration_ms: 900,
        last_scanned: 4,
        last_affected: 0,
        last_error: 'notification backend unavailable',
        notes: {},
        is_overdue: true,
        is_running_stale: false,
        health: 'failed',
      },
      {
        name: 'stale_monitors',
        description: 'Stops monitor rows whose parent run is already terminal.',
        enabled: true,
        interval_seconds: 300,
        lease_seconds: 600,
        last_status: 'RUNNING',
        last_started_at: '2026-04-27T09:40:00Z',
        last_finished_at: null,
        next_run_at: null,
        last_duration_ms: 0,
        last_scanned: 0,
        last_affected: 0,
        last_error: null,
        notes: {},
        is_overdue: false,
        is_running_stale: true,
        health: 'stale_running',
      },
      {
        name: 'run_event_pruning',
        description: 'Deletes old run events for terminal runs after the retention window.',
        enabled: false,
        interval_seconds: 0,
        lease_seconds: 600,
        last_status: null,
        last_started_at: null,
        last_finished_at: null,
        next_run_at: null,
        last_duration_ms: 0,
        last_scanned: 0,
        last_affected: 0,
        last_error: null,
        notes: {},
        is_overdue: false,
        is_running_stale: false,
        health: 'disabled',
      },
    ] satisfies MaintenanceJobRead[]);
  const flowAttachments = new Map<
    string,
    Array<{
      id: string;
      flow_id: string;
      filename: string;
      content: string;
      size_bytes: number;
      content_hash: string;
      created_at: string;
      created_by: string;
    }>
  >();
  const secrets: SecretRead[] = options.secrets ?? [
    {
      id: 'secret-1',
      org_id: null,
      name: 'discord-webhook',
      description: 'Discord webhook URL for notifications',
      backend_id: 'backend-internal',
      backend_scheme: 'vault',
      folder: 'orgs/default/secrets/discord-webhook',
      keys: ['url'],
      created_at: '2026-01-10T10:00:00Z',
      updated_at: '2026-01-11T09:30:00Z',
      last_rotated_at: '2026-01-11T09:30:00Z',
      created_by: 'system',
      updated_by: 'system',
      claimed: false,
      shared: false,
    },
  ];
  const secretBackends: SecretBackendInfo[] = options.secretBackends ?? [
    {
      id: 'backend-internal',
      tag: 'vault_internal',
      scheme: 'vault',
      name: 'Internal OpenBao',
      type: 'vault_kv2',
      schema_type: 'vault_approle',
      is_default: true,
      enabled: true,
      read_only: false,
    },
    {
      id: 'backend-external',
      tag: 'vault_external',
      scheme: 'vault_external',
      name: 'External Vault',
      type: 'vault_kv2',
      schema_type: 'vault_token',
      is_default: false,
      enabled: true,
      read_only: false,
    },
  ];

  const isDeleted = (item: { deleted_at?: string | null }): boolean => item.deleted_at != null;
  const isExternal = (item: { provider_id?: string | null }): boolean =>
    (item.provider_id || 'local') !== 'local';
  const inventoryObjectCountsByProvider = new Map<string, number>();
  const buildProviderInventorySummaries = () => {
    const providerIds = new Set<string>();
    for (const provider of inventoryProviders) providerIds.add(provider.id);
    for (const device of devices) {
      const providerId = device.provider_id || 'local';
      if (providerId !== 'local') providerIds.add(providerId);
    }
    for (const site of sites) {
      const providerId = site.provider_id || 'local';
      if (providerId !== 'local') providerIds.add(providerId);
    }
    for (const providerId of inventoryObjectCountsByProvider.keys()) providerIds.add(providerId);

    return Array.from(providerIds).map((providerId) => {
      const provider = inventoryProviders.find((item) => item.id === providerId);
      const device_count = devices.filter((device) => device.provider_id === providerId).length;
      const site_count = sites.filter((site) => site.provider_id === providerId).length;
      const object_count = inventoryObjectCountsByProvider.get(providerId) ?? 0;
      return {
        provider_id: providerId,
        provider_exists: Boolean(provider),
        provider_deleted: Boolean(provider?.deleted_at),
        provider_type: provider?.provider_type ?? null,
        provider_name: provider?.name ?? null,
        device_count,
        site_count,
        object_count,
        sync_history_count: provider?.last_sync_at ? 1 : 0,
        total_count: device_count + site_count + object_count,
      };
    });
  };
  const siteDepth = (site: Site, seen = new Set<string>()): number => {
    if (!site.parent_id || seen.has(site.parent_id)) {
      return 0;
    }
    seen.add(site.id);
    const parent = sites.find((candidate) => candidate.id === site.parent_id);
    return parent ? 1 + siteDepth(parent, seen) : 0;
  };
  const orderedSiteIdsByDepth = (ids: string[], direction: 'deepest-first' | 'shallowest-first') =>
    [...ids].sort((leftId, rightId) => {
      const left = sites.find((site) => site.id === leftId);
      const right = sites.find((site) => site.id === rightId);
      const leftDepth = left ? siteDepth(left) : -1;
      const rightDepth = right ? siteDepth(right) : -1;
      return direction === 'deepest-first' ? rightDepth - leftDepth : leftDepth - rightDepth;
    });
  const nowIso = (): string => new Date().toISOString();
  const bulkResponse = (
    results: Array<{
      id: string;
      name?: string | null;
      status: 'deleted' | 'restored' | 'permanently_deleted' | 'error';
      status_code?: number | null;
      detail?: string | null;
    }>,
  ) => {
    const succeeded = results.filter((result) => result.status !== 'error').length;
    return {
      total: results.length,
      succeeded,
      failed: results.length - succeeded,
      results,
    };
  };
  const withSiteDeviceCounts = (
    nodes: ReturnType<typeof buildSiteTree>,
  ): ReturnType<typeof buildSiteTree> =>
    nodes.map((node) => ({
      ...node,
      device_count: devices.filter((device) => !isDeleted(device) && device.site_id === node.id)
        .length,
      children: withSiteDeviceCounts(node.children ?? []),
    }));
  const currentSiteTree = () =>
    withSiteDeviceCounts(buildSiteTree(sites.filter((s) => !isDeleted(s))));

  // NOTE: In Playwright, routes are matched in REVERSE order of registration.
  // The LAST registered route that matches is used.
  // The catch-all `/api/*` tracker is installed once per page by
  // `ensureApiMockTracking(page)`, so the specific routes registered below take
  // precedence and only genuinely missing mocks fall through to the tracker.

  // Auth config - disable auth for E2E
  await page.route('**/api/auth/config', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        status: 200,
        json: {
          auth_enabled: false,
          issuer: '',
          client_id: '',
          docs_base_url: 'https://docs.example.test',
        },
      });
    } else {
      await route.fallback();
    }
  });

  // Auth user info - return dev user when requested
  await page.route('**/api/auth/me', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ status: 200, json: E2E_DEV_USER });
    } else {
      await route.fallback();
    }
  });

  // Sites - Handle specific routes first, then fall through to more general routes

  await page.route('**/api/sites/*/restore', async (route) => {
    const method = route.request().method();
    const id = route.request().url().split('/sites/')[1]?.split('/restore')[0];
    if (method !== 'POST') {
      await route.fallback();
      return;
    }
    const site = sites.find((s) => s.id === id);
    if (!site) {
      await route.fulfill({ status: 404, json: { detail: 'Site not found' } });
      return;
    }
    if (!isDeleted(site)) {
      await route.fulfill({ status: 400, json: { detail: 'Site is not deleted' } });
      return;
    }
    if (isExternal(site)) {
      await route.fulfill({
        status: 409,
        json: { detail: 'External provider-sourced sites are read-only.' },
      });
      return;
    }
    if (site.parent_id) {
      const parent = sites.find((candidate) => candidate.id === site.parent_id);
      if (parent && isDeleted(parent)) {
        await route.fulfill({
          status: 400,
          json: {
            detail: 'Cannot restore site: parent site is deleted. Restore parent first.',
          },
        });
        return;
      }
    }
    site.deleted_at = null;
    site.deleted_by = null;
    site.updated_at = nowIso();
    await route.fulfill({ status: 200, json: site });
  });

  await page.route('**/api/sites/*/permanent', async (route) => {
    const method = route.request().method();
    const id = route.request().url().split('/sites/')[1]?.split('/permanent')[0];
    if (method !== 'DELETE') {
      await route.fallback();
      return;
    }
    const idx = sites.findIndex((s) => s.id === id);
    const site = idx >= 0 ? sites[idx] : undefined;
    if (!site) {
      await route.fulfill({ status: 404, json: { detail: 'Site not found' } });
      return;
    }
    if (!isDeleted(site)) {
      await route.fulfill({
        status: 400,
        json: { detail: 'Site must be soft-deleted first. Use DELETE /{id} to soft-delete.' },
      });
      return;
    }
    if (isExternal(site)) {
      await route.fulfill({
        status: 409,
        json: { detail: 'External provider-sourced sites are read-only.' },
      });
      return;
    }
    sites.splice(idx, 1);
    await route.fulfill({ status: 204 });
  });

  await page.route('**/api/sites/bulk/delete', async (route) => {
    const body = route.request().postDataJSON() as { ids?: string[] };
    const ids = body.ids ?? [];
    const resultsById = new Map<string, ReturnType<typeof bulkResponse>['results'][number]>();
    for (const id of orderedSiteIdsByDepth(ids, 'deepest-first')) {
      const site = sites.find((s) => s.id === id);
      if (!site || isDeleted(site)) {
        resultsById.set(id, {
          id,
          status: 'error' as const,
          status_code: 404,
          detail: 'Site not found',
        });
        continue;
      }
      if (isExternal(site)) {
        resultsById.set(id, {
          id,
          name: site.name,
          status: 'error' as const,
          status_code: 409,
          detail: 'External provider-sourced sites are read-only.',
        });
        continue;
      }
      const hasActiveChild = sites.some(
        (candidate) => candidate.parent_id === id && !isDeleted(candidate),
      );
      if (hasActiveChild) {
        resultsById.set(id, {
          id,
          name: site.name,
          status: 'error' as const,
          status_code: 400,
          detail: 'Cannot delete site with child sites',
        });
        continue;
      }
      const hasActiveDevice = devices.some((device) => device.site_id === id && !isDeleted(device));
      if (hasActiveDevice) {
        resultsById.set(id, {
          id,
          name: site.name,
          status: 'error' as const,
          status_code: 400,
          detail: 'Cannot delete site with assigned devices',
        });
        continue;
      }
      site.deleted_at = nowIso();
      site.deleted_by = 'e2e-user';
      resultsById.set(id, {
        id,
        name: site.name,
        status: 'deleted' as const,
        status_code: null,
        detail: null,
      });
    }
    const results = ids.map((id) => resultsById.get(id)!);
    await route.fulfill({ status: 200, json: bulkResponse(results) });
  });

  await page.route('**/api/sites/bulk/restore', async (route) => {
    const body = route.request().postDataJSON() as { ids?: string[] };
    const ids = body.ids ?? [];
    const resultsById = new Map<string, ReturnType<typeof bulkResponse>['results'][number]>();
    for (const id of orderedSiteIdsByDepth(ids, 'shallowest-first')) {
      const site = sites.find((s) => s.id === id);
      if (!site) {
        resultsById.set(id, {
          id,
          status: 'error' as const,
          status_code: 404,
          detail: 'Site not found',
        });
        continue;
      }
      if (!isDeleted(site)) {
        resultsById.set(id, {
          id,
          name: site.name,
          status: 'error' as const,
          status_code: 400,
          detail: 'Site is not deleted',
        });
        continue;
      }
      if (isExternal(site)) {
        resultsById.set(id, {
          id,
          name: site.name,
          status: 'error' as const,
          status_code: 409,
          detail: 'External provider-sourced sites are read-only.',
        });
        continue;
      }
      if (site.parent_id) {
        const parent = sites.find((candidate) => candidate.id === site.parent_id);
        if (parent && isDeleted(parent)) {
          resultsById.set(id, {
            id,
            name: site.name,
            status: 'error' as const,
            status_code: 400,
            detail: 'Cannot restore site: parent site is deleted. Restore parent first.',
          });
          continue;
        }
      }
      site.deleted_at = null;
      site.deleted_by = null;
      site.updated_at = nowIso();
      resultsById.set(id, {
        id,
        name: site.name,
        status: 'restored' as const,
        status_code: null,
        detail: null,
      });
    }
    const results = ids.map((id) => resultsById.get(id)!);
    await route.fulfill({ status: 200, json: bulkResponse(results) });
  });

  await page.route('**/api/sites/bulk/permanent', async (route) => {
    const body = route.request().postDataJSON() as { ids?: string[] };
    const ids = body.ids ?? [];
    const resultsById = new Map<string, ReturnType<typeof bulkResponse>['results'][number]>();
    for (const id of orderedSiteIdsByDepth(ids, 'deepest-first')) {
      const idx = sites.findIndex((s) => s.id === id);
      const site = idx >= 0 ? sites[idx] : undefined;
      if (!site) {
        resultsById.set(id, {
          id,
          status: 'error' as const,
          status_code: 404,
          detail: 'Site not found',
        });
        continue;
      }
      if (!isDeleted(site)) {
        resultsById.set(id, {
          id,
          name: site.name,
          status: 'error' as const,
          status_code: 400,
          detail: 'Site must be soft-deleted first. Use DELETE /{id} to soft-delete.',
        });
        continue;
      }
      if (isExternal(site)) {
        resultsById.set(id, {
          id,
          name: site.name,
          status: 'error' as const,
          status_code: 409,
          detail: 'External provider-sourced sites are read-only.',
        });
        continue;
      }
      sites.splice(idx, 1);
      resultsById.set(id, {
        id,
        name: site.name,
        status: 'permanently_deleted' as const,
        status_code: null,
        detail: null,
      });
    }
    const results = ids.map((id) => resultsById.get(id)!);
    await route.fulfill({ status: 200, json: bulkResponse(results) });
  });

  // Handle /api/sites/:id routes (but NOT /api/sites/tree)
  await page.route(/\/api\/sites\/(?!tree|bulk)[^/?]+$/, async (route) => {
    const method = route.request().method();
    const url = route.request().url();
    const id = url.split('/sites/')[1]?.split('?')[0];

    if (method === 'GET') {
      const site = sites.find((s) => s.id === id);
      await route.fulfill({ status: 200, json: site });
    } else if (method === 'PUT' || method === 'PATCH') {
      const body = route.request().postDataJSON();
      const idx = sites.findIndex((s) => s.id === id);
      if (idx >= 0) {
        sites[idx] = { ...sites[idx], ...body };
        await route.fulfill({ status: 200, json: sites[idx] });
      }
    } else if (method === 'DELETE') {
      const site = sites.find((s) => s.id === id);
      if (!site || isDeleted(site)) {
        await route.fulfill({ status: 404, json: { detail: 'Site not found' } });
        return;
      }
      if (isExternal(site)) {
        await route.fulfill({
          status: 409,
          json: { detail: 'External provider-sourced sites are read-only.' },
        });
        return;
      }
      const hasActiveChild = sites.some(
        (candidate) => candidate.parent_id === id && !isDeleted(candidate),
      );
      if (hasActiveChild) {
        await route.fulfill({
          status: 400,
          json: { detail: 'Cannot delete site with child sites' },
        });
        return;
      }
      const hasActiveDevice = devices.some((device) => device.site_id === id && !isDeleted(device));
      if (hasActiveDevice) {
        await route.fulfill({
          status: 400,
          json: { detail: 'Cannot delete site with assigned devices' },
        });
        return;
      }
      site.deleted_at = nowIso();
      site.deleted_by = 'e2e-user';
      await route.fulfill({ status: 204 });
    } else {
      await route.fallback();
    }
  });

  // Handle all /api/sites requests (with or without query params) - base route
  await page.route(/\/api\/sites(\?.*)?$/, async (route) => {
    const method = route.request().method();

    if (method === 'GET') {
      const url = new URL(route.request().url());
      const includeDeleted = url.searchParams.get('include_deleted') === 'true';
      const deletedOnly = url.searchParams.get('deleted_only') === 'true';
      const includeChildren = url.searchParams.get('include_children') === 'true';
      const parentId = url.searchParams.get('parent_id');
      let data = deletedOnly
        ? sites.filter((site) => isDeleted(site))
        : includeDeleted
          ? sites
          : sites.filter((site) => !isDeleted(site));
      if (parentId) {
        data = data.filter((site) => site.parent_id === parentId);
      } else if (!includeChildren) {
        data = data.filter((site) => site.parent_id == null);
      }
      await route.fulfill({ status: 200, json: data });
    } else if (method === 'POST') {
      const body = route.request().postDataJSON();
      const newSite = {
        id: `site-${Date.now()}`,
        provider_id: 'local',
        external_id: null,
        display_name: null,
        name: body.name,
        parent_id: body.parent_id ?? null,
        description: body.description ?? null,
        location: body.location ?? null,
        tags: body.tags ?? {},
        sync_status: 'active' as const,
        shared: false,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      };
      sites.push(newSite);
      await route.fulfill({ status: 201, json: newSite });
    } else {
      await route.fallback();
    }
  });

  // /api/sites/tree - register LAST so it takes precedence (LIFO in Playwright)
  await page.route('**/api/sites/tree', (route) =>
    route.fulfill({ status: 200, json: currentSiteTree() }),
  );

  // Devices
  const collectSiteAndDescendantIds = (rootId: string): Set<string> => {
    const ids = new Set<string>([rootId]);
    let changed = true;
    while (changed) {
      changed = false;
      for (const site of sites) {
        if (isDeleted(site)) continue;
        if (site.parent_id && ids.has(site.parent_id) && !ids.has(site.id)) {
          ids.add(site.id);
          changed = true;
        }
      }
    }
    return ids;
  };

  const searchDevices = (url: URL): Device[] => {
    const includeDeleted = url.searchParams.get('include_deleted') === 'true';
    const query = (url.searchParams.get('q') || '').trim().toLowerCase();
    const siteId = url.searchParams.get('site_id');
    const includeDescendants = url.searchParams.get('include_site_descendants') === 'true';
    const providerId = url.searchParams.get('provider_id');
    const platform = (url.searchParams.get('platform') || '').trim().toLowerCase();
    const vendor = (url.searchParams.get('vendor') || '').trim().toLowerCase();
    const siteIds =
      siteId && includeDescendants
        ? collectSiteAndDescendantIds(siteId)
        : siteId
          ? new Set([siteId])
          : null;
    const tagFilters = Array.from(url.searchParams.entries())
      .map(([key, value]) => {
        if (key.startsWith('tags[') && key.endsWith(']')) {
          return [key.slice(5, -1), value.trim()] as const;
        }
        if (key.startsWith('tag.')) {
          return [key.slice(4), value.trim()] as const;
        }
        return null;
      })
      .filter((entry): entry is readonly [string, string] => Boolean(entry?.[0] && entry[1]));

    return (includeDeleted ? devices : devices.filter((device) => !isDeleted(device)))
      .filter((device) => {
        if (query) {
          const haystack = [device.name, device.display_name, device.hostname, device.mgmt_host]
            .filter(Boolean)
            .join(' ')
            .toLowerCase();
          if (!haystack.includes(query)) return false;
        }
        if (siteIds && (!device.site_id || !siteIds.has(device.site_id))) return false;
        if (providerId && (device.provider_id || 'local') !== providerId) return false;
        if (platform && !device.platform.toLowerCase().includes(platform)) return false;
        if (
          vendor &&
          !String(device.attributes?.vendor || '')
            .toLowerCase()
            .includes(vendor)
        )
          return false;
        for (const [key, value] of tagFilters) {
          const providerTags = device.tags ?? {};
          const localTags = device.tags_local ?? {};
          if (String(providerTags[key] ?? '') !== value && String(localTags[key] ?? '') !== value) {
            return false;
          }
        }
        return true;
      })
      .sort((left, right) => left.name.localeCompare(right.name));
  };

  await page.route(/\/api\/devices\/search\/ids(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    const url = new URL(route.request().url());
    const limit = Math.max(1, Math.min(10000, Number(url.searchParams.get('limit') || 10000)));
    const matching = searchDevices(url);
    const ids = matching.slice(0, limit).map((device) => device.id);
    await route.fulfill({
      status: 200,
      json: {
        ids,
        total: matching.length,
        returned: ids.length,
        truncated: matching.length > ids.length,
      },
    });
  });

  await page.route('**/api/inventory/provider-types', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    await route.fulfill({
      status: 200,
      json: {
        items: [
          {
            provider_type: 'netbox',
            display_name: 'NetBox',
            capabilities: options.inventoryProviderCapabilities ?? [
              'read',
              'query',
              'sync',
              'test',
            ],
            supported_resources: ['device', 'site'],
            config_schema: { type: 'object' },
            default_config: {},
            description: 'NetBox inventory provider',
          },
        ],
      },
    });
  });

  await page.route('**/api/inventory/plugins', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    await route.fulfill({
      status: 200,
      json: {
        plugins: [{ name: 'netbox', distribution: 'hegemony-inventory-netbox', version: '0.1.0' }],
        provider_types: ['netbox'],
        object_types: [],
      },
    });
  });

  // The manifest is a union of what plugins register and what instances discovered, so
  // it genuinely changes when a discovery stores something new. `discovered` flips when
  // the discover route below is called, which is what lets a test assert the page shows
  // the types the discovery it just ran found.
  let discovered = false;
  await page.route(/\/api\/inventory\/object-types(?:\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    await route.fulfill({
      status: 200,
      json: {
        items: discovered ? (options.inventoryObjectTypesAfterDiscovery ?? []) : [],
      },
    });
  });

  // A relationship link resolves its target by exact identity, not through the list
  // route's substring filter. Served by default so a detail page with relationships
  // never trips the unmocked-request check: an unresolved target is an ordinary state
  // (the link falls back to a plain label), not a missing mock.
  const inventoryObjects = options.inventoryObjects ?? [];
  await page.route(/\/api\/inventory\/objects\/[^/?]+\/resolve(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    const url = new URL(route.request().url());
    const objectType = decodeURIComponent(
      url.pathname.split('/inventory/objects/')[1]?.split('/resolve')[0] ?? '',
    );
    const providerId = url.searchParams.get('provider_id');
    const externalId = url.searchParams.get('external_id');
    const match = inventoryObjects.find(
      (item) =>
        item.object_type === objectType &&
        item.provider_id === providerId &&
        item.external_id === externalId,
    );
    if (match) {
      await route.fulfill({ status: 200, json: match });
    } else {
      await route.fulfill({
        status: 404,
        json: { detail: 'Inventory relationship target not found' },
      });
    }
  });

  // "Referenced by": the objects whose edges point at one object, derived from the
  // mocked store the way the API reads it -- same provider, active, an edge whose
  // target type and external id are the object's. Served by default so every detail
  // page that shows the card stays inside the unmocked-request check.
  type MockEdge = { rel?: string; target_object_type?: string; target_external_id?: string };
  const pointingEdges = (target: InventoryObjectRead, source: InventoryObjectRead): MockEdge[] =>
    source.provider_id === target.provider_id &&
    source.id !== target.id &&
    (source.sync_status ?? 'active') === 'active'
      ? ((source.relationships ?? []) as MockEdge[]).filter(
          (edge) =>
            edge.target_object_type === target.object_type &&
            edge.target_external_id === target.external_id,
        )
      : [];
  await page.route(
    /\/api\/inventory\/objects\/[^/?]+\/[^/?]+\/referenced-by(\/[^/?]+)?(\?.*)?$/,
    async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      const url = new URL(route.request().url());
      const [, objectId, , sourceType] = url.pathname
        .split('/inventory/objects/')[1]
        .split('/')
        .map(decodeURIComponent);
      const target = inventoryObjects.find((item) => item.id === objectId);
      const pointing = target
        ? inventoryObjects.filter((item) => pointingEdges(target, item).length > 0)
        : [];
      if (!sourceType) {
        const counts = new Map<string, { object_type: string; rel: string; count: number }>();
        for (const item of pointing) {
          for (const rel of new Set(pointingEdges(target!, item).map((edge) => edge.rel ?? ''))) {
            const key = `${item.object_type}:${rel}`;
            const group = counts.get(key) ?? { object_type: item.object_type, rel, count: 0 };
            group.count += 1;
            counts.set(key, group);
          }
        }
        await route.fulfill({
          status: 200,
          json: {
            groups: [...counts.values()].sort((a, b) => b.count - a.count),
            total: pointing.length,
          },
        });
        return;
      }
      const rel = url.searchParams.get('rel');
      const matching = pointing
        .filter(
          (item) =>
            item.object_type === sourceType &&
            (!rel || pointingEdges(target!, item).some((edge) => edge.rel === rel)),
        )
        .sort((a, b) => a.name.localeCompare(b.name));
      const pageNumber = Math.max(1, Number(url.searchParams.get('page') || 1));
      const perPage = Math.max(1, Math.min(500, Number(url.searchParams.get('per_page') || 25)));
      const offset = (pageNumber - 1) * perPage;
      await route.fulfill({
        status: 200,
        json: {
          items: matching.slice(offset, offset + perPage).map((item) => ({
            ...item,
            device_id: devices.find((device) => device.source_object_id === item.id)?.id ?? null,
            site_id: sites.find((site) => site.source_object_id === item.id)?.id ?? null,
          })),
          total: matching.length,
          page: pageNumber,
          per_page: perPage,
          total_pages: Math.max(1, Math.ceil(matching.length / perPage)),
        },
      });
    },
  );

  await page.route('**/api/inventory/provider-inventory', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    await route.fulfill({
      status: 200,
      json: { items: buildProviderInventorySummaries() },
    });
  });

  await page.route(
    /\/api\/inventory\/providers\/[^/?]+\/test-connection(\?.*)?$/,
    async (route) => {
      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }

      const providerId = route
        .request()
        .url()
        .split('/inventory/providers/')[1]
        ?.split('/test-connection')[0];
      const provider = inventoryProviders.find((item) => item.id === providerId);
      if (provider) {
        provider.last_test_ok = true;
        provider.last_test_error = null;
        provider.last_tested_at = new Date().toISOString();
      }

      await route.fulfill({
        status: 200,
        json: {
          ok: true,
          message: 'Connection successful',
          error: null,
          safe_details: options.inventoryProviderTestDetails ?? {},
        },
      });
    },
  );

  await page.route(/\/api\/inventory\/providers\/[^/?]+\/discover$/, async (route) => {
    if (route.request().method() !== 'POST') {
      await route.fallback();
      return;
    }

    discovered = true;
    // A discovery stores what it found, so the provider it ran against now serves those
    // families too -- the same widening the real route produces on the next read.
    const discovery = options.inventoryProviderDiscovery;
    const discoveredFor = inventoryProviders.find(
      (item) => item.id === (discovery?.provider_id as string | undefined),
    );
    if (discoveredFor) {
      discoveredFor.served_object_types = [
        ...(discoveredFor.served_object_types ?? []),
        ...((discovery?.added as string[] | undefined) ?? []),
      ];
    }
    await route.fulfill({
      status: 200,
      json: options.inventoryProviderDiscovery ?? {
        provider_id: 'netbox:primary',
        source_version: null,
        added: [],
        updated: [],
        removed: [],
        warnings: [],
        projection_plan: { entries: [], targets: [] },
      },
    });
  });

  await page.route(/\/api\/inventory\/providers\/[^/?]+\/sync-history(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    const providerId = route
      .request()
      .url()
      .split('/inventory/providers/')[1]
      ?.split('/sync-history')[0];
    const provider = inventoryProviders.find((item) => item.id === providerId);
    const startedAt = provider?.last_sync_at ?? new Date().toISOString();

    await route.fulfill({
      status: 200,
      json: {
        items: provider?.last_sync_at
          ? [
              {
                id: `history-${providerId}`,
                provider_id: providerId,
                trigger_source: 'manual',
                status: provider.last_sync_status ?? 'ok',
                started_at: startedAt,
                finished_at: startedAt,
                duration_ms: 1200,
                items_added: 1,
                items_updated: 1,
                items_stale: 0,
                items_restored: 0,
                error_message: provider.last_sync_error ?? null,
              },
            ]
          : [],
      },
    });
  });

  await page.route(/\/api\/inventory\/providers\/[^/?]+\/sync(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'POST') {
      await route.fallback();
      return;
    }

    const providerId = route.request().url().split('/inventory/providers/')[1]?.split('/sync')[0];
    const provider = inventoryProviders.find((item) => item.id === providerId);
    const now = new Date().toISOString();
    if (provider) {
      provider.last_sync_status = 'ok';
      provider.last_sync_at = now;
      provider.last_sync_error = null;
    }

    await route.fulfill({
      status: 200,
      json: {
        provider_id: providerId,
        history_id: `history-${providerId}`,
        status: 'ok',
        trigger_source: 'manual',
        started_at: now,
        finished_at: now,
        duration_ms: 1200,
        items_added: 1,
        items_updated: 1,
        items_unchanged: 0,
        items_stale: 0,
        items_restored: 0,
        sites_added: 0,
        sites_updated: 0,
        error_message: null,
      },
    });
  });

  await page.route(/\/api\/inventory\/providers\/[^/?]+\/restore(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'POST') {
      await route.fallback();
      return;
    }

    const providerId = route
      .request()
      .url()
      .split('/inventory/providers/')[1]
      ?.split('/restore')[0];
    const providerIndex = inventoryProviders.findIndex((item) => item.id === providerId);
    if (providerIndex < 0) {
      await route.fulfill({ status: 404, json: { detail: 'Provider not found' } });
      return;
    }

    inventoryProviders[providerIndex] = {
      ...inventoryProviders[providerIndex],
      deleted_at: null,
      deleted_by: null,
      updated_at: new Date().toISOString(),
    };
    await route.fulfill({ status: 200, json: inventoryProviders[providerIndex] });
  });

  await page.route(
    /\/api\/inventory\/providers\/[^/?]+\/purge-inventory(\?.*)?$/,
    async (route) => {
      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }

      const providerId = decodeURIComponent(
        route.request().url().split('/inventory/providers/')[1]?.split('/purge-inventory')[0] ?? '',
      );
      const summary = buildProviderInventorySummaries().find(
        (item) => item.provider_id === providerId,
      );
      if (!summary) {
        await route.fulfill({ status: 404, json: { detail: 'Provider inventory not found' } });
        return;
      }
      if (summary.provider_exists && !summary.provider_deleted) {
        await route.fulfill({
          status: 400,
          json: { detail: 'Provider config must be soft-deleted first.' },
        });
        return;
      }

      for (let index = devices.length - 1; index >= 0; index--) {
        if (devices[index].provider_id === providerId) devices.splice(index, 1);
      }
      for (let index = sites.length - 1; index >= 0; index--) {
        if (sites[index].provider_id === providerId) sites.splice(index, 1);
      }
      inventoryObjectCountsByProvider.delete(providerId);

      await route.fulfill({
        status: 200,
        json: { ...summary, purged_at: new Date().toISOString() },
      });
    },
  );

  await page.route(/\/api\/inventory\/providers\/[^/?]+\/permanent(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'DELETE') {
      await route.fallback();
      return;
    }

    const providerId = route
      .request()
      .url()
      .split('/inventory/providers/')[1]
      ?.split('/permanent')[0];
    const providerIndex = inventoryProviders.findIndex((item) => item.id === providerId);
    if (providerIndex < 0) {
      await route.fulfill({ status: 404, json: { detail: 'Provider not found' } });
      return;
    }

    inventoryProviders.splice(providerIndex, 1);
    await route.fulfill({ status: 204 });
  });

  await page.route(/\/api\/inventory\/providers\/[^/?]+(\?.*)?$/, async (route) => {
    const method = route.request().method();
    const providerId = route.request().url().split('/inventory/providers/')[1]?.split('?')[0];
    const providerIndex = inventoryProviders.findIndex((item) => item.id === providerId);

    if (providerIndex < 0) {
      await route.fulfill({ status: 404, json: { detail: 'Provider not found' } });
      return;
    }

    if (method === 'GET') {
      await route.fulfill({ status: 200, json: inventoryProviders[providerIndex] });
      return;
    }

    if (method === 'PATCH') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      inventoryProviders[providerIndex] = {
        ...inventoryProviders[providerIndex],
        ...body,
        config_redacted:
          (body.config as Record<string, unknown> | undefined) ??
          inventoryProviders[providerIndex].config_redacted,
        updated_at: new Date().toISOString(),
      };
      await route.fulfill({ status: 200, json: inventoryProviders[providerIndex] });
      return;
    }

    if (method === 'DELETE') {
      inventoryProviders[providerIndex] = {
        ...inventoryProviders[providerIndex],
        enabled: false,
        deleted_at: new Date().toISOString(),
        deleted_by: 'e2e-user',
        updated_at: new Date().toISOString(),
      };
      await route.fulfill({ status: 204 });
      return;
    }

    await route.fallback();
  });

  await page.route(/\/api\/inventory\/providers(\?.*)?$/, async (route) => {
    const method = route.request().method();

    if (method === 'GET') {
      const url = new URL(route.request().url());
      const includeDeleted = url.searchParams.get('include_deleted') === 'true';
      await route.fulfill({
        status: 200,
        json: {
          items: includeDeleted
            ? inventoryProviders
            : inventoryProviders.filter((provider) => !provider.deleted_at),
        },
      });
      return;
    }

    if (method === 'POST') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      const now = new Date().toISOString();
      const created = createInventoryProvider({
        id: `provider-${Date.now()}`,
        provider_type: String(body.provider_type || 'netbox'),
        name: String(body.name || 'primary'),
        enabled: Boolean(body.enabled ?? true),
        config_redacted: (body.config as Record<string, unknown> | undefined) ?? {},
        sync_interval_seconds: Number(body.sync_interval_seconds ?? 1800),
        created_at: now,
        updated_at: now,
        updated_by: 'e2e-user',
      });
      inventoryProviders.push(created);
      await route.fulfill({ status: 201, json: created });
      return;
    }

    await route.fallback();
  });

  await page.route(/\/api\/devices\/search(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    const url = new URL(route.request().url());
    const pageNumber = Math.max(1, Number(url.searchParams.get('page') || 1));
    const perPage = Math.max(1, Math.min(500, Number(url.searchParams.get('per_page') || 50)));
    const matching = searchDevices(url);
    const offset = (pageNumber - 1) * perPage;
    await route.fulfill({
      status: 200,
      json: {
        items: matching.slice(offset, offset + perPage),
        total: matching.length,
        page: pageNumber,
        per_page: perPage,
        total_pages: Math.max(1, Math.ceil(matching.length / perPage)),
      },
    });
  });

  await page.route(/\/api\/devices(\?.*)?$/, async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      const url = new URL(route.request().url());
      const includeDeleted = url.searchParams.get('include_deleted') === 'true';
      await route.fulfill({
        status: 200,
        json: includeDeleted ? devices : devices.filter((device) => !isDeleted(device)),
      });
    } else if (method === 'POST') {
      const body = route.request().postDataJSON();
      const newDevice = {
        id: `device-${Date.now()}`,
        ...body,
        tags: body.tags || {},
        deleted_at: null,
        deleted_by: null,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      };
      devices.push(newDevice);
      await route.fulfill({ status: 201, json: newDevice });
    } else {
      await route.fallback();
    }
  });

  await page.route('**/api/devices/*/restore', async (route) => {
    const method = route.request().method();
    const id = route.request().url().split('/devices/')[1]?.split('/restore')[0];
    if (method !== 'POST') {
      await route.fallback();
      return;
    }
    const device = devices.find((d) => d.id === id);
    if (!device) {
      await route.fulfill({ status: 404, json: { detail: 'Device not found' } });
      return;
    }
    if (!isDeleted(device)) {
      await route.fulfill({ status: 400, json: { detail: 'Device is not deleted' } });
      return;
    }
    device.deleted_at = null;
    device.deleted_by = null;
    device.updated_at = nowIso();
    await route.fulfill({ status: 200, json: device });
  });

  await page.route('**/api/devices/*/permanent', async (route) => {
    const method = route.request().method();
    const id = route.request().url().split('/devices/')[1]?.split('/permanent')[0];
    if (method !== 'DELETE') {
      await route.fallback();
      return;
    }
    const idx = devices.findIndex((d) => d.id === id);
    const device = idx >= 0 ? devices[idx] : undefined;
    if (!device) {
      await route.fulfill({ status: 404, json: { detail: 'Device not found' } });
      return;
    }
    if (!isDeleted(device)) {
      await route.fulfill({
        status: 400,
        json: { detail: 'Device must be soft-deleted first. Use DELETE /{id} to soft-delete.' },
      });
      return;
    }
    if (isExternal(device)) {
      await route.fulfill({
        status: 409,
        json: { detail: 'External provider-sourced devices are read-only.' },
      });
      return;
    }
    devices.splice(idx, 1);
    await route.fulfill({ status: 204 });
  });

  await page.route('**/api/devices/bulk/delete', async (route) => {
    const body = route.request().postDataJSON() as { ids?: string[] };
    const results = (body.ids ?? []).map((id) => {
      const device = devices.find((d) => d.id === id);
      if (!device || isDeleted(device)) {
        return { id, status: 'error' as const, status_code: 404, detail: 'Device not found' };
      }
      if (isExternal(device)) {
        return {
          id,
          name: device.name,
          status: 'error' as const,
          status_code: 409,
          detail: 'External provider-sourced devices are read-only.',
        };
      }
      device.deleted_at = nowIso();
      device.deleted_by = 'e2e-user';
      return { id, name: device.name, status: 'deleted' as const, status_code: null, detail: null };
    });
    await route.fulfill({ status: 200, json: bulkResponse(results) });
  });

  await page.route('**/api/devices/bulk/restore', async (route) => {
    const body = route.request().postDataJSON() as { ids?: string[] };
    const results = (body.ids ?? []).map((id) => {
      const device = devices.find((d) => d.id === id);
      if (!device) {
        return { id, status: 'error' as const, status_code: 404, detail: 'Device not found' };
      }
      if (!isDeleted(device)) {
        return {
          id,
          name: device.name,
          status: 'error' as const,
          status_code: 400,
          detail: 'Device is not deleted',
        };
      }
      if (isExternal(device)) {
        return {
          id,
          name: device.name,
          status: 'error' as const,
          status_code: 409,
          detail: 'External provider-sourced devices are read-only.',
        };
      }
      device.deleted_at = null;
      device.deleted_by = null;
      device.updated_at = nowIso();
      return {
        id,
        name: device.name,
        status: 'restored' as const,
        status_code: null,
        detail: null,
      };
    });
    await route.fulfill({ status: 200, json: bulkResponse(results) });
  });

  await page.route('**/api/devices/bulk/permanent', async (route) => {
    const body = route.request().postDataJSON() as { ids?: string[] };
    const results = (body.ids ?? []).map((id) => {
      const idx = devices.findIndex((d) => d.id === id);
      const device = idx >= 0 ? devices[idx] : undefined;
      if (!device) {
        return { id, status: 'error' as const, status_code: 404, detail: 'Device not found' };
      }
      if (!isDeleted(device)) {
        return {
          id,
          name: device.name,
          status: 'error' as const,
          status_code: 400,
          detail: 'Device must be soft-deleted first. Use DELETE /{id} to soft-delete.',
        };
      }
      if (isExternal(device)) {
        return {
          id,
          name: device.name,
          status: 'error' as const,
          status_code: 409,
          detail: 'External provider-sourced devices are read-only.',
        };
      }
      devices.splice(idx, 1);
      return {
        id,
        name: device.name,
        status: 'permanently_deleted' as const,
        status_code: null,
        detail: null,
      };
    });
    await route.fulfill({ status: 200, json: bulkResponse(results) });
  });

  // The overlay route: the one write a provider-sourced device accepts.
  await page.route(/\/api\/devices\/[^/?]+\/overlay$/, async (route) => {
    if (route.request().method() !== 'PATCH') {
      await route.fallback();
      return;
    }
    const id = route.request().url().split('/devices/')[1]?.split('/overlay')[0];
    const device = devices.find((d) => d.id === id);
    if (!device || isDeleted(device)) {
      await route.fulfill({ status: 404, json: { detail: 'Device not found' } });
      return;
    }
    const body = route.request().postDataJSON() as {
      tags_local?: Record<string, string> | null;
      maintenance_state_override?: 'active' | 'maintenance' | 'disabled' | null;
    };
    if ('tags_local' in body) device.tags_local = body.tags_local ?? {};
    if ('maintenance_state_override' in body) {
      device.maintenance_state_override = body.maintenance_state_override ?? null;
      const provider = device.descriptive?.provider_maintenance_state;
      device.maintenance_state =
        body.maintenance_state_override ?? (typeof provider === 'string' ? provider : 'active');
    }
    await route.fulfill({ status: 200, json: device });
  });

  await page.route(/\/api\/devices\/(?!bulk\/|search(?:\/|$))[^/?]+$/, async (route) => {
    const method = route.request().method();
    const url = route.request().url();
    const id = url.split('/devices/')[1]?.split('?')[0];

    if (method === 'GET') {
      const device = devices.find((d) => d.id === id);
      if (device) {
        await route.fulfill({ status: 200, json: device });
      } else {
        await route.fulfill({ status: 404, json: { detail: 'Not found' } });
      }
    } else if (method === 'PUT') {
      const body = route.request().postDataJSON();
      const idx = devices.findIndex((d) => d.id === id);
      if (idx >= 0) {
        devices[idx] = { ...devices[idx], ...body };
        await route.fulfill({ status: 200, json: devices[idx] });
      }
    } else if (method === 'DELETE') {
      const device = devices.find((d) => d.id === id);
      if (!device || isDeleted(device)) {
        await route.fulfill({ status: 404, json: { detail: 'Device not found' } });
        return;
      }
      if (isExternal(device)) {
        await route.fulfill({
          status: 409,
          json: { detail: 'External provider-sourced devices are read-only.' },
        });
        return;
      }
      if (device) {
        device.deleted_at = nowIso();
        device.deleted_by = 'e2e-user';
      }
      await route.fulfill({ status: 204 });
    } else {
      await route.fallback();
    }
  });

  // Flows
  await page.route(/\/api\/flows(\?.*)?$/, async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      await route.fulfill({ status: 200, json: flows });
    } else if (method === 'POST') {
      const body = route.request().postDataJSON();
      const newFlow = {
        id: `flow-${Date.now()}`,
        ...body,
        version: 1,
        // The editor reloads the created flow and reads the graph back out of
        // definition_json — without it a flow created in the UI reopens empty.
        definition_json: { schema_version: 2, graph: body.graph ?? null },
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      };
      flows.push(newFlow);
      await route.fulfill({ status: 201, json: newFlow });
    } else {
      await route.fallback();
    }
  });

  await page.route('**/api/flows/*/validate', (route) =>
    route.fulfill({ status: 200, json: { valid: true, errors: [], warnings: [] } }),
  );

  // Flow versioning info
  await page.route('**/api/flows/*/versioning-info', (route) =>
    route.fulfill({
      status: 200,
      json: {
        committed_version: 1,
        draft_hash: 'mock-flow-hash',
        committed_hash: 'mock-flow-hash',
        draft_updated_at: new Date().toISOString(),
        is_dirty: false,
      },
    }),
  );

  // Flow YAML/Git side panels used by the editor should return the same shapes as the API.
  await page.route('**/api/flows/*/yaml-preview*', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        status: 200,
        contentType: 'application/x-yaml',
        body: 'name: Mock Flow\nsteps: []\n',
      });
      return;
    }

    await route.fallback();
  });

  await page.route('**/api/flows/*/git-sync-history*', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ status: 200, json: { items: [] } });
      return;
    }

    await route.fallback();
  });

  // Flow notification subscriptions
  await page.route('**/api/flows/*/notifications/subscriptions', async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      await route.fulfill({ status: 200, json: [] });
    } else if (method === 'POST') {
      const body = route.request().postDataJSON();
      await route.fulfill({
        status: 201,
        json: { id: `sub-${Date.now()}`, ...body, created_at: new Date().toISOString() },
      });
    } else {
      await route.fallback();
    }
  });

  // Flow version comparison
  await page.route('**/api/flows/*/versions/compare*', async (route) => {
    const url = new URL(route.request().url());
    const flowId = url.pathname.split('/flows/')[1]?.split('/')[0];
    const fromVersion = Number(url.searchParams.get('from_version'));
    const toVersion = Number(url.searchParams.get('to_version'));
    const flow = flows.find((f) => f.id === flowId);

    if (!flow || !Number.isInteger(fromVersion) || !Number.isInteger(toVersion)) {
      await route.fulfill({ status: 400, json: { detail: 'Invalid parameters' } });
      return;
    }

    await route.fulfill({
      status: 200,
      json: {
        from_version: fromVersion,
        to_version: toVersion,
        differences: [],
      },
    });
  });

  await page.route(/\/api\/flows\/[^/?]+\/versions(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    const url = route.request().url();
    const flowId = url.split('/flows/')[1]?.split('/')[0];
    const flow = flows.find((f) => f.id === flowId);

    if (!flow) {
      await route.fulfill({ status: 404, json: { detail: 'Not found' } });
      return;
    }

    const latestVersion = Math.max(1, flow.committed_version ?? 1, flow.version ?? 1);

    await route.fulfill({
      status: 200,
      json: Array.from({ length: latestVersion }, (_, index) => ({
        version: index + 1,
        message: index === 0 ? 'Initial version' : `Version ${index + 1}`,
        created_at: flow.created_at,
        created_by: 'e2e-user',
      })),
    });
  });

  // Flow version by numeric ID (must be registered after the compare route)
  await page.route(/\/api\/flows\/[^/?]+\/versions\/\d+(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    const url = route.request().url();
    const flowPath = url.split('/flows/')[1];
    const flowId = flowPath?.split('/')[0];
    const versionStr = flowPath?.split('/versions/')[1]?.split(/[?#]/)[0];
    const versionNum = Number(versionStr);
    const flow = flows.find((f) => f.id === flowId);

    if (!flow) {
      await route.fulfill({ status: 404, json: { detail: 'Not found' } });
      return;
    }

    if (!versionStr || !Number.isInteger(versionNum) || versionNum < 1) {
      await route.fulfill({ status: 404, json: { detail: 'Version not found' } });
      return;
    }

    const latestVersion = Math.max(1, flow.committed_version ?? 1, flow.version ?? 1);
    if (versionNum > latestVersion) {
      await route.fulfill({ status: 404, json: { detail: 'Version not found' } });
      return;
    }

    await route.fulfill({
      status: 200,
      json: {
        version: versionNum,
        definition_json: flow.definition_json,
        schema_version: 1,
        message: versionNum === 1 ? 'Initial version' : `Version ${versionNum}`,
        created_at: new Date().toISOString(),
        created_by: 'e2e-user',
      },
    });
  });

  // Flow attachments
  await page.route('**/api/flows/*/attachments/bulk', async (route) => {
    const method = route.request().method();
    const url = route.request().url();
    const flowId = url.split('/flows/')[1]?.split('/')[0];

    if (!flowId) {
      await route.fulfill({ status: 400, json: { detail: 'Missing flow id' } });
      return;
    }

    if (method === 'POST') {
      const body = route.request().postDataJSON() as {
        items: Array<{ filename: string; content: string }>;
        on_conflict?: 'skip' | 'overwrite';
      };

      const existing = flowAttachments.get(flowId) ?? [];
      const results: Array<{
        filename: string;
        status: 'created' | 'overwritten' | 'skipped_conflict' | 'error';
        error: string | null;
        attachment_id: string | null;
      }> = [];
      let created = 0;
      let overwritten = 0;
      let skipped = 0;

      for (const item of body.items) {
        const idx = existing.findIndex((attachment) => attachment.filename === item.filename);
        if (idx >= 0 && body.on_conflict !== 'overwrite') {
          skipped += 1;
          results.push({
            filename: item.filename,
            status: 'skipped_conflict',
            error: null,
            attachment_id: existing[idx]?.id ?? null,
          });
          continue;
        }

        const attachment = {
          id:
            idx >= 0
              ? existing[idx].id
              : `att-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
          flow_id: flowId,
          filename: item.filename,
          content: item.content,
          size_bytes: item.content.length,
          content_hash: `hash-${item.filename}`,
          created_at: new Date().toISOString(),
          created_by: 'dev',
        };

        if (idx >= 0) {
          existing[idx] = attachment;
          overwritten += 1;
          results.push({
            filename: item.filename,
            status: 'overwritten',
            error: null,
            attachment_id: attachment.id,
          });
        } else {
          existing.push(attachment);
          created += 1;
          results.push({
            filename: item.filename,
            status: 'created',
            error: null,
            attachment_id: attachment.id,
          });
        }
      }

      flowAttachments.set(flowId, existing);

      await route.fulfill({
        status: 200,
        json: {
          results,
          created,
          overwritten,
          skipped,
          errors: 0,
        },
      });
    } else {
      await route.fallback();
    }
  });

  await page.route('**/api/flows/*/attachments/*', async (route) => {
    const method = route.request().method();
    const url = route.request().url();
    const pathAfterFlows = url.split('/flows/')[1] ?? '';
    const [flowId, , attachmentId] = pathAfterFlows.split('/');
    const attachments = flowAttachments.get(flowId ?? '') ?? [];
    const idx = attachments.findIndex((attachment) => attachment.id === attachmentId);

    if (method === 'GET') {
      if (idx < 0) {
        await route.fulfill({ status: 404, json: { detail: 'Not found' } });
        return;
      }
      await route.fulfill({ status: 200, json: attachments[idx] });
    } else if (method === 'PUT' || method === 'PATCH') {
      if (idx < 0) {
        await route.fulfill({ status: 404, json: { detail: 'Not found' } });
        return;
      }
      const body = route.request().postDataJSON() as { filename?: string; content?: string };
      const updated = {
        ...attachments[idx],
        ...(body.filename ? { filename: body.filename } : {}),
        ...(body.content !== undefined
          ? {
              content: body.content,
              size_bytes: body.content.length,
            }
          : {}),
      };
      attachments[idx] = updated;
      flowAttachments.set(flowId ?? '', attachments);
      await route.fulfill({
        status: 200,
        json: {
          ...updated,
          content: undefined,
        },
      });
    } else if (method === 'DELETE') {
      if (idx >= 0) {
        attachments.splice(idx, 1);
        flowAttachments.set(flowId ?? '', attachments);
      }
      await route.fulfill({ status: 204 });
    } else {
      await route.fallback();
    }
  });

  await page.route('**/api/flows/*/attachments', async (route) => {
    const method = route.request().method();
    const url = route.request().url();
    const flowId = url.split('/flows/')[1]?.split('/')[0];
    const attachments = flowAttachments.get(flowId ?? '') ?? [];

    if (method === 'GET') {
      await route.fulfill({
        status: 200,
        json: attachments.map(({ content: _content, ...attachment }) => attachment),
      });
    } else if (method === 'POST') {
      const body = route.request().postDataJSON() as { filename: string; content: string };
      const attachment = {
        id: `att-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
        flow_id: flowId ?? 'flow-unknown',
        filename: body.filename,
        content: body.content,
        size_bytes: body.content.length,
        content_hash: `hash-${body.filename}`,
        created_at: new Date().toISOString(),
        created_by: 'dev',
      };
      attachments.push(attachment);
      flowAttachments.set(flowId ?? '', attachments);
      await route.fulfill({
        status: 201,
        json: {
          id: attachment.id,
          flow_id: attachment.flow_id,
          filename: attachment.filename,
          size_bytes: attachment.size_bytes,
          content_hash: attachment.content_hash,
          created_at: attachment.created_at,
          created_by: attachment.created_by,
        },
      });
    } else {
      await route.fallback();
    }
  });

  // Pin toggle: flips the stored flag so a reload (and the list refetch the
  // page fires after a successful pin) shows the card on the shelf it moved to.
  await page.route('**/api/flows/*/pin', async (route) => {
    if (route.request().method() !== 'PATCH') {
      await route.fallback();
      return;
    }
    const { pathname } = new URL(route.request().url());
    const id = pathname.split('/flows/')[1]?.split('/')[0];
    const idx = flows.findIndex((f) => f.id === id);
    if (idx < 0) {
      await route.fulfill({ status: 404, json: { detail: 'Not found' } });
      return;
    }
    const body = route.request().postDataJSON() as { pinned?: boolean };
    flows[idx] = { ...flows[idx], pinned: Boolean(body?.pinned) };
    await route.fulfill({ status: 200, json: flows[idx] });
  });

  // Manual-run switch: same shape as the pin, so the refetched list re-projects
  // the Manual trigger card as off and every Run button reads the new state.
  await page.route('**/api/flows/*/manual-runs', async (route) => {
    if (route.request().method() !== 'PATCH') {
      await route.fallback();
      return;
    }
    const { pathname } = new URL(route.request().url());
    const id = pathname.split('/flows/')[1]?.split('/')[0];
    const idx = flows.findIndex((f) => f.id === id);
    if (idx < 0) {
      await route.fulfill({ status: 404, json: { detail: 'Not found' } });
      return;
    }
    const body = route.request().postDataJSON() as { manual_runs_enabled?: boolean };
    flows[idx] = { ...flows[idx], manual_runs_enabled: body?.manual_runs_enabled !== false };
    await route.fulfill({ status: 200, json: flows[idx] });
  });

  await page.route('**/api/flows/*', async (route) => {
    const method = route.request().method();
    // The flow detail page requests ?include_deleted=true, so the id has to be
    // read off the path — splitting the raw URL folds the query string into it
    // and every lookup misses.
    const { pathname } = new URL(route.request().url());
    const id = pathname.split('/flows/')[1]?.split('/')[0];

    if (method === 'GET') {
      const flow = flows.find((f) => f.id === id);
      if (flow) {
        await route.fulfill({ status: 200, json: flow });
      } else {
        await route.fulfill({ status: 404, json: { detail: 'Not found' } });
      }
    } else if (method === 'PUT') {
      const idx = flows.findIndex((f) => f.id === id);
      if (idx < 0) {
        await route.fulfill({ status: 404, json: { detail: 'Not found' } });
        return;
      }
      const body = route.request().postDataJSON();
      const updated = {
        ...flows[idx],
        ...body,
        definition_json: {
          ...(flows[idx].definition_json ?? { schema_version: 2 }),
          graph: body.graph ?? flows[idx].definition_json?.graph ?? null,
        },
        updated_at: new Date().toISOString(),
      };
      flows[idx] = updated;
      await route.fulfill({ status: 200, json: updated });
    } else if (method === 'DELETE') {
      const idx = flows.findIndex((f) => f.id === id);
      if (idx >= 0) flows.splice(idx, 1);
      await route.fulfill({ status: 204 });
    } else {
      await route.fallback();
    }
  });

  // Dashboard (Home page) aggregate snapshot
  await page.route(/\/api\/dashboard\/stats(\?.*)?$/, async (route) => {
    if (route.request().method() === 'GET') {
      const requested = Number(
        new URL(route.request().url()).searchParams.get('window_days') ?? '7',
      );
      const windowDays = Number.isInteger(requested) && requested > 0 ? requested : 7;
      await route.fulfill({ status: 200, json: createDashboardStats({}, windowDays, runs) });
    } else {
      await route.fallback();
    }
  });

  // Organization health (admin-only snapshot of the caller's own org)
  await page.route(/\/api\/dashboard\/org-health(\?.*)?$/, async (route) => {
    if (route.request().method() === 'GET') {
      const requested = Number(
        new URL(route.request().url()).searchParams.get('window_days') ?? '7',
      );
      const windowDays = Number.isInteger(requested) && requested > 0 ? requested : 7;
      await route.fulfill({ status: 200, json: createOrgHealth({}, windowDays, runs) });
    } else {
      await route.fallback();
    }
  });

  // Platform health (admin-only deployment snapshot)
  await page.route('**/api/platform/health', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ status: 200, json: createPlatformHealth() });
    } else {
      await route.fallback();
    }
  });

  // Runs
  await page.route(/\/api\/runs(\?.*)?$/, async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      const url = new URL(route.request().url());
      const pageParam = Number(url.searchParams.get('page') || '1');
      const perPageParam = Number(url.searchParams.get('per_page') || '50');
      const pageNumber = Number.isFinite(pageParam) && pageParam > 0 ? pageParam : 1;
      const perPage = Number.isFinite(perPageParam) && perPageParam > 0 ? perPageParam : 50;
      // Same active/deleted split as the filter-options mock, so the list
      // and its facet values stay consistent.
      const deletedOnly = url.searchParams.get('deleted_only') === 'true';
      // Honour the filters the UI actually sends, so deep-link tests assert on
      // rendered rows rather than on request params alone.
      const statuses = url.searchParams.getAll('statuses');
      const createdBy = url.searchParams.getAll('created_by');
      const finishedAfter = url.searchParams.get('finished_after');
      const triggeredBy = url.searchParams.getAll('triggered_by');
      const topLevel = url.searchParams.get('top_level') === 'true';
      const includeDescendants = url.searchParams.get('include_descendants') === 'true';
      const visibleRuns = runs
        .filter((run) => (deletedOnly ? run.deleted_at != null : run.deleted_at == null))
        .filter((run) => !topLevel || run.parent_run_id == null)
        .filter((run) => triggeredBy.length === 0 || triggeredBy.includes(mockTriggerKind(run)))
        .filter((run) => statuses.length === 0 || statuses.includes(run.status))
        .filter(
          (run) =>
            createdBy.length === 0 ||
            (run.created_by != null && createdBy.includes(run.created_by)),
        )
        .filter(
          (run) =>
            !finishedAfter ||
            (run.finished_at != null && Date.parse(run.finished_at) >= Date.parse(finishedAfter)),
        );
      const total = visibleRuns.length;
      const totalPages = Math.max(1, Math.ceil(total / perPage));
      const start = (pageNumber - 1) * perPage;
      const items = visibleRuns
        .slice(start, start + perPage)
        .map((run) =>
          includeDescendants
            ? { ...run, descendants: mockDescendantSummary(runs, run.id, runSteps) }
            : run,
        );

      await route.fulfill({
        status: 200,
        json: {
          items,
          total,
          page: pageNumber,
          per_page: perPage,
          total_pages: totalPages,
        },
      });
    } else if (method === 'POST') {
      const body = route.request().postDataJSON();
      const newRun = {
        id: `run-${Date.now()}`,
        flow_definition_id: body.flow_definition_id,
        name: body.name || `run-${Date.now()}`,
        status: 'PENDING',
        display_targets_json: { primary: ['device-1'] },
        started_at: null,
        finished_at: null,
        duration: null,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      };
      await route.fulfill({
        status: 201,
        json: { run_id: newRun.id, workflow_id: `workflow-${newRun.id}` },
      });
    } else {
      await route.fallback();
    }
  });

  await page.route('**/api/runs/*/monitors', (route) =>
    route.fulfill({ status: 200, json: { monitors: [], total: 0 } }),
  );

  // The runs below one run, derived from the mock runs' parent links.
  await page.route(/\/api\/runs\/[^/?]+\/tree(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    const runId = new URL(route.request().url()).pathname.split('/runs/')[1]?.split('/')[0];
    if (!runs.some((run) => run.id === runId)) {
      await route.fulfill({ status: 404, json: { detail: 'Run not found' } });
      return;
    }
    await route.fulfill({ status: 200, json: mockRunTree(runs, runId as string, runSteps) });
  });

  // The Git sources a run pinned: none for the mock runs. A spec that needs
  // some routes this path itself (registered later, so it wins).
  await page.route(/\/api\/runs\/[^/?]+\/sources(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    const runId = new URL(route.request().url()).pathname.split('/runs/')[1]?.split('/')[0];
    if (!runs.some((run) => run.id === runId)) {
      await route.fulfill({ status: 404, json: { detail: 'Run not found' } });
      return;
    }
    await route.fulfill({ status: 200, json: [] });
  });

  // Approvals endpoints
  await page.route(/\/api\/approvals\/pending(\?.*)?$/, async (route) => {
    const method = route.request().method();
    if (method !== 'GET') {
      await route.fulfill({ status: 405, json: { detail: 'Method Not Allowed' } });
      return;
    }

    const url = new URL(route.request().url());
    const pageParam = Number(url.searchParams.get('page') || '1');
    const perPageParam = Number(url.searchParams.get('per_page') || '50');
    const pageNumber = Number.isFinite(pageParam) && pageParam > 0 ? pageParam : 1;
    const perPage = Number.isFinite(perPageParam) && perPageParam > 0 ? perPageParam : 50;
    await route.fulfill({
      status: 200,
      json: {
        items: [],
        total: 0,
        page: pageNumber,
        per_page: perPage,
        total_pages: 1,
      },
    });
  });

  // The approval providers installed: the approval node's "Decided by" choice
  // and the titles external approvals show.
  await page.route('**/api/approvals/providers', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fulfill({ status: 405, json: { detail: 'Method Not Allowed' } });
      return;
    }
    await route.fulfill({ status: 200, json: [JIRA_APPROVAL_PROVIDER] });
  });

  await page.route('**/api/approvals/node-defaults', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fulfill({ status: 405, json: { detail: 'Method Not Allowed' } });
      return;
    }

    await route.fulfill({
      status: 200,
      json: {
        notification_templates: {
          title: 'Approval required: {{ step.name }}',
          body: [
            'Flow: {{ flow.name }}',
            'Run: {{ run.name }}',
            'Step: {{ step.name }}',
            '',
            '{{ approval.message }}',
          ].join('\n'),
        },
      },
    });
  });

  await page.route(/\/api\/approvals(\?.*)?$/, async (route) => {
    const method = route.request().method();
    if (method !== 'GET') {
      await route.fulfill({ status: 405, json: { detail: 'Method Not Allowed' } });
      return;
    }

    const url = new URL(route.request().url());
    const pageParam = Number(url.searchParams.get('page') || '1');
    const perPageParam = Number(url.searchParams.get('per_page') || '50');
    const pageNumber = Number.isFinite(pageParam) && pageParam > 0 ? pageParam : 1;
    const perPage = Number.isFinite(perPageParam) && perPageParam > 0 ? perPageParam : 50;
    await route.fulfill({
      status: 200,
      json: {
        items: [],
        total: 0,
        page: pageNumber,
        per_page: perPage,
        total_pages: 1,
      },
    });
  });

  await page.route('**/api/runs/*/approvals', (route) => route.fulfill({ status: 200, json: [] }));

  // Paged run events. The Events tab walks this to the end of the history on
  // open, so every run-detail test hits it; specs that care about event rows
  // register their own route after setupApiMocks to serve real pages.
  await page.route(/\/api\/runs\/[^/?]+\/events(\?.*)?$/, (route) =>
    route.fulfill({ status: 200, json: { events: [], next_seq: null, has_more: false } }),
  );

  await page.route('**/api/runs/*', async (route) => {
    const method = route.request().method();
    const url = route.request().url();
    const id = url.split('/runs/')[1]?.split('/')[0];
    // A named collection route, not a run ID: leave it to its own mock, or to
    // the unmocked-request tracker for methods that mock does not serve.
    if (id?.split('?')[0] === 'filter-options') {
      await route.fallback();
      return;
    }

    if (method === 'GET') {
      const run = runs.find((r) => r.id === id);
      if (run) {
        await route.fulfill({
          status: 200,
          json: {
            run: run,
            step_runs: [],
            events: [],
            artifacts: [],
            approvals: [],
          },
        });
      } else {
        await route.fulfill({ status: 404, json: { detail: 'Not found' } });
      }
    } else if (method === 'PATCH') {
      const body = route.request().postDataJSON();
      const run = runs.find((r) => r.id === id);
      if (run && body.name) {
        (run as any).name = body.name;
      }
      await route.fulfill({ status: 200, json: run });
    } else {
      await route.fallback();
    }
  });

  // Facets for the run list dropdown filters, derived from the mock runs.
  // Registered after the '**/api/runs/*' catch-all so this route wins.
  await page.route(/\/api\/runs\/filter-options(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    const url = new URL(route.request().url());
    const deletedOnly = url.searchParams.get('deleted_only') === 'true';
    const topLevel = url.searchParams.get('top_level') === 'true';
    const visible = runs
      .filter((run) => (deletedOnly ? run.deleted_at != null : run.deleted_at == null))
      .filter((run) => !topLevel || run.parent_run_id == null);
    const kinds = new Set(visible.map(mockTriggerKind));
    await route.fulfill({
      status: 200,
      json: {
        statuses: [...new Set(visible.map((run) => run.status))],
        flow_names: [...new Set(visible.map((run) => run.flow_name))].sort(),
        triggered_by: ['manual', 'schedule', 'webhook', 'subflow'].filter((kind) =>
          kinds.has(kind),
        ),
      },
    });
  });

  // Notifications - return empty arrays for endpoints that might be called
  await page.route('**/api/notifications/**', async (route) => {
    const method = route.request().method();
    // The destination-types catalog has its own GET mock below; other methods
    // on it must reach the unmocked-request tracker, not get a stub answer.
    if (new URL(route.request().url()).pathname.endsWith('/notifications/destination-types')) {
      await route.fallback();
      return;
    }
    if (method === 'GET') {
      await route.fulfill({ status: 200, json: [] });
    } else if (method === 'POST') {
      await route.fulfill({ status: 201, json: { id: 'test-dest-1', name: 'test' } });
    } else if (method === 'DELETE') {
      await route.fulfill({ status: 204 });
    } else {
      await route.fallback();
    }
  });

  // Destination types answer with an object, not the array the catch-all above
  // serves. The built-in transports are always registered.
  await page.route('**/api/notifications/destination-types', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    const builtIn = (destination_type: string, display_name: string) => ({
      destination_type,
      display_name,
      description: `${display_name} destination`,
      config_schema: { type: 'object' },
      is_preset: false,
      base_transport: null,
    });
    await route.fulfill({
      status: 200,
      json: {
        types: [
          builtIn('email', 'Email'),
          builtIn('shoutrrr', 'Shoutrrr (Custom URL)'),
          builtIn('outgoing_webhook', 'Outgoing Webhook'),
        ],
      },
    });
  });

  // Webhooks - mutable store seeded from options.webhooks (default: none).
  // Records are stored as full WebhookEndpoint details: fields the list shape
  // lacks are synthesized at seed time (path_token &c.) so GET
  // /api/webhooks/:id serves a complete detail and PATCH merges persist into
  // subsequent list GETs. Collection responses are projected back down to
  // WebhookEndpointListItem so they match the real list contract.
  const webhookListFields = [
    'id',
    'name',
    'enabled',
    'flow_id',
    'flow_name',
    'flow_version',
    'auth_mode',
    'last_triggered_at',
    'created_at',
    'deleted_at',
    'shared',
  ] as const;
  const toWebhookListItem = (item: Record<string, unknown>): Record<string, unknown> =>
    Object.fromEntries(
      webhookListFields.filter((key) => key in item).map((key) => [key, item[key]]),
    );
  const webhooks: Array<Record<string, unknown>> = (options.webhooks ?? []).map((item) => ({
    description: null,
    path_token: `tok-${item.id}`,
    secret_id: null,
    flow_version: null,
    replay_window_seconds: 300,
    rate_limit_per_minute: 60,
    allowed_source_ips: null,
    payload_mapping_json: {},
    updated_at: null,
    created_by: 'e2e-user',
    updated_by: null,
    deleted_by: null,
    ...item,
  }));

  await page.route(/\/api\/webhooks\/[^/?]+\/deliveries(\?.*)?$/, async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ status: 200, json: [] });
      return;
    }
    await route.fallback();
  });

  await page.route(/\/api\/webhooks\/[^/?]+\/test(\?.*)?$/, async (route) => {
    if (route.request().method() === 'POST') {
      await route.fulfill({ status: 200, json: { valid: true, checks: {}, errors: [] } });
      return;
    }
    await route.fallback();
  });

  await page.route(/\/api\/webhooks(\/.*)?(\?.*)?$/, async (route) => {
    const method = route.request().method();
    const { pathname, searchParams } = new URL(route.request().url());
    const segments = (pathname.split('/api/webhooks')[1] ?? '').split('/').filter(Boolean);

    // Sub-resources (deliveries, test, ...) are owned by the more specific
    // routes registered above; Playwright checks routes newest-first, so this
    // catch-all must hand them back via fallback instead of swallowing them.
    if (segments.length > 1) {
      await route.fallback();
      return;
    }

    const webhookId = segments[0];

    if (!webhookId) {
      if (method === 'GET') {
        const includeDeleted = searchParams.get('include_deleted') === 'true';
        const payload = (includeDeleted ? webhooks : webhooks.filter((item) => !item.deleted_at))
          // GET /webhooks returns WebhookEndpointListItem, which carries none of
          // the detail-only fields (path_token, secret_id, ...). Projecting here
          // keeps a UI dependency on a field the real list never sends from
          // passing in E2E.
          .map((item) => toWebhookListItem(item));
        await route.fulfill({ status: 200, json: payload });
      } else if (method === 'POST') {
        const body = (route.request().postDataJSON() ?? {}) as Record<string, unknown>;
        // An endpoint targets exactly one flow and the API requires a real one,
        // so a missing or unknown flow_id is a 422 here too -- a default would
        // let an invalid create payload pass E2E.
        const requestedFlow = flows.find((f) => f.id === body.flow_id);
        if (!requestedFlow) {
          await route.fulfill({
            status: 422,
            json: { detail: 'flow_id is required and must reference an existing flow' },
          });
          return;
        }
        const id = `webhook-${Date.now()}`;
        const created: Record<string, unknown> = {
          id,
          name: 'test-webhook',
          enabled: true,
          auth_mode: 'hmac_sha256',
          last_triggered_at: null,
          created_at: new Date().toISOString(),
          deleted_at: null,
          shared: false,
          description: null,
          path_token: `tok-${id}`,
          secret_id: null,
          flow_version: null,
          replay_window_seconds: 300,
          rate_limit_per_minute: 60,
          allowed_source_ips: null,
          payload_mapping_json: {},
          updated_at: null,
          ...body,
          // Never client-supplied: the server derives it from the linked flow.
          flow_id: requestedFlow.id,
          flow_name: requestedFlow.name,
        };
        webhooks.push(created);
        await route.fulfill({ status: 201, json: created });
      } else {
        await route.fallback();
      }
      return;
    }

    const webhook = webhooks.find((item) => item.id === webhookId);

    if (method === 'GET') {
      if (webhook) {
        await route.fulfill({ status: 200, json: webhook });
      } else {
        await route.fulfill({ status: 404, json: { detail: 'Webhook endpoint not found' } });
      }
    } else if (method === 'PATCH') {
      if (webhook) {
        const body = (route.request().postDataJSON() ?? {}) as Record<string, unknown>;
        let retargeted: (typeof flows)[number] | undefined;
        if (body.flow_id !== undefined) {
          retargeted = flows.find((f) => f.id === body.flow_id);
          if (!retargeted) {
            await route.fulfill({
              status: 422,
              json: { detail: 'flow_id must reference an existing flow' },
            });
            return;
          }
        }
        delete body.flow_name;
        Object.assign(webhook, body, { updated_at: new Date().toISOString() });
        // Retargeting moves the name with it; a stale one would let the UI show
        // the previous flow after a successful change.
        if (retargeted) webhook.flow_name = retargeted.name;
        await route.fulfill({ status: 200, json: webhook });
      } else {
        await route.fulfill({ status: 404, json: { detail: 'Webhook endpoint not found' } });
      }
    } else if (method === 'DELETE') {
      if (webhook) {
        webhook.deleted_at = new Date().toISOString();
        webhook.enabled = false;
      }
      await route.fulfill({ status: 204 });
    } else {
      await route.fallback();
    }
  });

  // Settings - Secret Backends
  await page.route(/\/api\/settings\/secrets-backends(\?.*)?$/, async (route) => {
    const method = route.request().method();

    if (method === 'GET') {
      await route.fulfill({ status: 200, json: secretBackends });
    } else if (method === 'POST') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      const now = new Date().toISOString();
      const created = {
        id: `backend-${Date.now()}`,
        tag: String(body.tag || 'backend_new'),
        scheme: String(body.scheme || body.tag || 'backend_new'),
        name: String(body.name || 'New Backend'),
        type: String(body.type || 'vault_kv2'),
        schema_type: (body.schema_type as string | null) || null,
        is_default: Boolean(body.is_default),
        config: (body.config as Record<string, unknown>) || {},
        description: (body.description as string | null) || null,
        created_at: now,
        updated_at: now,
        created_by: 'e2e-user',
        updated_by: 'e2e-user',
      };

      if (created.is_default) {
        for (const b of secretBackends) b.is_default = false;
      }

      secretBackends.push({
        id: created.id,
        tag: created.tag,
        scheme: created.scheme,
        name: created.name,
        type: created.type,
        schema_type: created.schema_type,
        is_default: created.is_default,
        enabled: true,
        read_only: false,
      });

      await route.fulfill({ status: 201, json: created });
    } else {
      await route.fallback();
    }
  });

  // Settings - Secret Backend Types (schema-driven backend-type registry)
  await page.route(/\/api\/settings\/secret-backend-types(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    await route.fulfill({
      status: 200,
      json: {
        items: [
          {
            backend_type: 'vault_kv2',
            display_name: 'HashiCorp Vault (KV v2)',
            description: 'HashiCorp Vault secrets backend using the KV version 2 secrets engine.',
            config_schema: {
              type: 'object',
              properties: {
                address: {
                  type: 'string',
                  title: 'Vault address',
                  description: 'Vault server address, e.g. http://vault:8200',
                },
                token: {
                  type: 'string',
                  title: 'Vault token',
                  x_secret_ref: true,
                },
                role_id: {
                  type: 'string',
                  title: 'AppRole role ID',
                  x_secret_ref: true,
                },
                api_role_id: {
                  type: 'string',
                  title: 'AppRole role ID (API override)',
                  description: 'Overrides role_id for the API component only.',
                  x_secret_ref: true,
                  x_fallback_of: 'role_id',
                },
              },
            },
            default_config: {},
            hidden: false,
          },
          {
            // Hidden legacy alias: must stay in the response (edit forms resolve schemas
            // from it) but never appear in the create-form type dropdown.
            backend_type: 'vault_legacy_hidden',
            display_name: 'Vault Legacy Hidden (picker must not show this)',
            description: 'Hidden legacy alias used to verify create-form filtering.',
            config_schema: { type: 'object', properties: {} },
            default_config: {},
            hidden: true,
          },
        ],
      },
    });
  });

  // Settings - Secret backend contents browsing (one level per request)
  await page.route(/\/api\/settings\/secrets-backends\/[^/]+\/items(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    const url = new URL(route.request().url());
    const path = (url.searchParams.get('path') ?? '').replace(/^\/+|\/+$/g, '');
    await route.fulfill({
      status: 200,
      json:
        path === ''
          ? { path: '', entries: ['orgs/', 'shared-token'] }
          : { path, entries: ['db-password'] },
    });
  });

  // Settings - Installed Plugins (all entry-point groups)
  await page.route('**/api/settings/plugins', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    await route.fulfill({
      status: 200,
      json: {
        groups: [
          {
            group: 'hegemony.inventory_plugins',
            label: 'Inventory providers',
            plugins: [
              {
                name: 'netbox',
                distribution: 'hegemony-inventory-netbox',
                version: '0.3.0',
                state: 'loaded',
                loaded: true,
                loaded_version: '0.3.0',
                restart_required: false,
              },
            ],
            types: [
              {
                type_name: 'netbox',
                plugin: 'netbox',
                display_name: 'NetBox',
                description: 'NetBox DCIM/IPAM inventory provider.',
                config_fields: ['url', 'token_ref'],
                capabilities: ['devices'],
                supported_resources: ['device'],
              },
            ],
          },
          {
            group: 'hegemony.notification_providers',
            label: 'Notification transports',
            plugins: [
              {
                name: 'core_transports',
                distribution: 'hegemony-notification-core-transports',
                version: '0.2.0',
                state: 'loaded',
                loaded: true,
                loaded_version: '0.2.0',
                restart_required: false,
              },
            ],
            types: [
              {
                type_name: 'smtp',
                plugin: 'core_transports',
                display_name: 'Email (SMTP)',
                description: 'Send notifications via SMTP.',
                config_fields: ['host_ref', 'port_ref', 'username_ref', 'password_ref'],
              },
              {
                type_name: 'discord',
                plugin: 'core_transports',
                display_name: 'Discord',
                description: 'Preset that rewrites into a Shoutrrr URL.',
                config_fields: ['webhook_url'],
                base_transport: 'shoutrrr',
              },
            ],
          },
          {
            group: 'hegemony.secret_backends',
            label: 'Secret backends',
            plugins: [
              {
                name: 'vault',
                distribution: 'hegemony-secret-vault',
                version: '0.2.0',
                state: 'restart_required',
                loaded: true,
                loaded_version: '0.1.0',
                restart_required: true,
              },
              {
                name: 'onepassword',
                distribution: 'hegemony-secret-1password',
                version: '0.2.0',
                state: 'loaded',
                loaded: true,
                loaded_version: '0.2.0',
                restart_required: false,
              },
              {
                name: 'conjur',
                distribution: 'hegemony-secret-conjur',
                version: '0.2.0',
                state: 'failed',
                loaded: false,
                loaded_version: null,
                restart_required: false,
                load_error: "ModuleNotFoundError: No module named 'conjur_api'",
              },
            ],
            types: [
              {
                type_name: 'vault',
                plugin: 'vault',
                display_name: 'HashiCorp Vault (KV v2)',
                description: 'Generic HashiCorp Vault KV v2 secrets backend.',
                config_fields: ['address', 'kv_mount', 'token', 'role_id'],
              },
              {
                type_name: 'vault_kv2',
                plugin: 'vault',
                display_name: 'HashiCorp Vault (KV v2, legacy type)',
                description: 'Legacy alias of the generic vault type.',
                config_fields: ['address', 'kv_mount', 'token', 'role_id'],
                hidden: true,
              },
              {
                type_name: 'onepassword_service_account',
                plugin: 'onepassword',
                display_name: '1Password (Service Account)',
                description:
                  '1Password secrets backend authenticating with a Service Account token.',
                config_fields: ['service_account_token', 'integration_name'],
              },
            ],
          },
        ],
      },
    });
  });

  // Settings - Environment Variables (admin-only env name discovery)
  await page.route('**/api/settings/environment-variables', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        status: 200,
        json: {
          api_keys: ['HEGEMONY_DATABASE_URL', 'HEGEMONY_TEMPORAL_HOST'],
          workers: [
            { worker_id: 'worker-1', keys: ['HEGEMONY_DATABASE_URL', 'HEGEMONY_S3_ENDPOINT'] },
          ],
          merged: [
            { name: 'HEGEMONY_DATABASE_URL', scope: 'both' },
            { name: 'HEGEMONY_S3_ENDPOINT', scope: 'worker' },
            { name: 'HEGEMONY_TEMPORAL_HOST', scope: 'api' },
          ],
        },
      });
    } else {
      await route.fallback();
    }
  });

  // Settings - Platform Configuration (every setting, secrets already masked by the API)
  await page.route('**/api/settings/platform-configuration', async (route) => {
    if (route.request().method() === 'GET') {
      const setting = (overrides: Record<string, unknown>) => ({
        env_var_aliases: [],
        description: '',
        value: null,
        default: null,
        is_set: false,
        differs_from_default: false,
        source: 'default',
        source_env_var: null,
        secret: false,
        editable: true,
        env_only_reason: null,
        security_sensitive: false,
        restart_required: false,
        environment_value: null,
        stored_value: null,
        pending_restart: false,
        updated_at: null,
        updated_by: null,
        ...overrides,
      });
      await route.fulfill({
        status: 200,
        json: {
          groups: [
            {
              id: 'general',
              title: 'General',
              settings: [
                setting({
                  key: 'log_level',
                  env_var: 'HEGEMONY_LOG_LEVEL',
                  type: 'str',
                  description: 'Python logging level for all processes',
                  value: 'DEBUG',
                  default: 'INFO',
                  is_set: true,
                  differs_from_default: true,
                  source: 'environment',
                  source_env_var: 'HEGEMONY_LOG_LEVEL',
                }),
                setting({
                  key: 'cors_origins',
                  env_var: 'HEGEMONY_CORS_ORIGINS',
                  type: 'str',
                  description: 'Comma-separated list of allowed CORS origins.',
                  value: 'http://localhost:5173',
                  default: 'http://localhost:5173',
                  is_set: true,
                  security_sensitive: true,
                }),
              ],
            },
            {
              id: 'database',
              title: 'Database',
              settings: [
                setting({
                  key: 'database_url',
                  env_var: 'HEGEMONY_DATABASE_URL',
                  type: 'str',
                  description: 'Async PostgreSQL connection URL',
                  value: 'postgresql+asyncpg://hegemony:***@db:5432/hegemony',
                  default: '',
                  is_set: true,
                  differs_from_default: true,
                  source: 'environment',
                  source_env_var: 'HEGEMONY_DATABASE_URL',
                  editable: false,
                  env_only_reason: 'Needed before the platform can read its database.',
                }),
              ],
            },
            {
              id: 'auth',
              title: 'Sign-in and access',
              settings: [
                setting({
                  key: 'pat_pepper',
                  env_var: 'HEGEMONY_PAT_PEPPER',
                  type: 'str',
                  description: 'Server-side pepper for API token hashes',
                  is_set: true,
                  differs_from_default: true,
                  source: 'environment',
                  source_env_var: 'HEGEMONY_PAT_PEPPER',
                  secret: true,
                  editable: false,
                  env_only_reason: 'Key material that must stay outside the database it protects.',
                }),
              ],
            },
          ],
          overrides_fingerprint: '',
        },
      });
    } else {
      await route.fallback();
    }
  });

  // Platform Configuration: store or reset one setting (echoes the change back)
  await page.route('**/api/settings/platform-configuration/*', async (route) => {
    const request = route.request();
    const key = decodeURIComponent(new URL(request.url()).pathname.split('/').pop() ?? '');
    if (key === 'export' && request.method() === 'GET') {
      await route.fulfill({
        status: 200,
        headers: { 'content-disposition': 'attachment; filename="export.json"' },
        json: { format: 'hegemony.platform-configuration', format_version: 1, settings: [] },
      });
      return;
    }
    if (request.method() === 'PUT' || request.method() === 'DELETE') {
      const value = request.method() === 'PUT' ? request.postDataJSON().value : null;
      await route.fulfill({
        status: 200,
        json: {
          key,
          env_var: `HEGEMONY_${key.toUpperCase()}`,
          env_var_aliases: [],
          type: 'str',
          description: '',
          value,
          default: null,
          is_set: value !== null,
          differs_from_default: true,
          source: request.method() === 'PUT' ? 'database' : 'default',
          source_env_var: null,
          secret: false,
          editable: true,
          env_only_reason: null,
          security_sensitive: false,
          restart_required: false,
          environment_value: null,
        },
      });
      return;
    }
    await route.fallback();
  });

  // Settings - Maintenance Jobs (read-only admin health)
  await page.route('**/api/settings/maintenance/jobs', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ status: 200, json: { jobs: maintenanceJobs } });
    } else {
      await route.fallback();
    }
  });

  // Audit Logs: a fixed history, filtered and paged the way the API does it.
  const auditEntries = getAllAuditLogEntries();
  await page.route(/\/api\/audit-logs(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    const url = new URL(route.request().url());
    const params = url.searchParams;
    const multi = (key: string) => params.getAll(key).filter((value) => value.trim() !== '');
    const actions = multi('actions');
    const outcomes = multi('outcomes');
    const resourceTypes = multi('resource_types');
    const eventTypes = multi('event_types');
    const orgIds = multi('org_ids');
    const actor = params.get('actor')?.toLowerCase() ?? '';
    const resource = params.get('resource')?.toLowerCase() ?? '';
    const startDate = params.get('start_date');
    const endDate = params.get('end_date');

    let items = auditEntries.filter((entry) => {
      if (actions.length > 0 && !actions.includes(entry.action)) return false;
      if (outcomes.length > 0 && !outcomes.includes(entry.outcome)) return false;
      if (resourceTypes.length > 0 && !resourceTypes.includes(entry.resource_type ?? ''))
        return false;
      if (eventTypes.length > 0 && !eventTypes.includes(entry.event_type)) return false;
      if (orgIds.length > 0) {
        const orgKey = entry.org_id ?? 'platform';
        if (!orgIds.includes(orgKey)) return false;
      }
      if (
        actor &&
        !(entry.actor_username ?? '').toLowerCase().includes(actor) &&
        !(entry.actor_sub ?? '').toLowerCase().includes(actor)
      )
        return false;
      if (
        resource &&
        !(entry.resource_type ?? '').toLowerCase().includes(resource) &&
        !(entry.resource_id ?? '').toLowerCase().includes(resource) &&
        !(entry.resource_name ?? '').toLowerCase().includes(resource)
      )
        return false;
      if (startDate && entry.ts < new Date(startDate).toISOString()) return false;
      if (endDate && entry.ts > new Date(endDate).toISOString()) return false;
      return true;
    });
    // Order by the requested column, not just the fixture order: a test that
    // sorts by action would otherwise pass against rows still in time order.
    const sortKey = params.get('sort') ?? 'ts';
    const sortAsc = params.get('sort_dir') === 'asc';
    const sortValue = (entry: (typeof items)[number]): string => {
      switch (sortKey) {
        case 'action':
          return entry.action ?? '';
        case 'resource_type':
          return entry.resource_type ?? '';
        case 'actor':
          return entry.actor_username ?? entry.actor_sub ?? '';
        case 'outcome':
          return entry.outcome ?? '';
        default:
          return entry.ts ?? '';
      }
    };
    items = [...items].sort((a, b) => {
      const compared = sortValue(a).localeCompare(sortValue(b));
      // Ties keep a stable order so paging through equal values is repeatable.
      const resolved = compared !== 0 ? compared : (a.id ?? '').localeCompare(b.id ?? '');
      return sortAsc ? resolved : -resolved;
    });

    const pageNumber = Number(params.get('page') ?? '1') || 1;
    const perPage = Number(params.get('per_page') ?? '10') || 10;
    const total = items.length;
    const start = (pageNumber - 1) * perPage;
    await route.fulfill({
      status: 200,
      json: {
        items: items.slice(start, start + perPage),
        total,
        page: pageNumber,
        per_page: perPage,
        total_pages: Math.max(1, Math.ceil(total / perPage)),
      },
    });
  });

  // One entry by id (deep links); unknown ids are 404 like the API.
  await page.route(/\/api\/audit-logs\/[0-9a-f-]{36}$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    const id = route.request().url().split('/audit-logs/')[1] ?? '';
    const entry = auditEntries.find((item) => item.id === id);
    if (!entry) {
      await route.fulfill({ status: 404, json: { detail: 'Audit log entry not found' } });
      return;
    }
    await route.fulfill({ status: 200, json: entry });
  });

  // Per-resource history, newest first.
  await page.route(/\/api\/audit-logs\/resource\/[^/]+\/[^/?]+(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    const url = new URL(route.request().url());
    const [, resourceType, resourceId] = url.pathname.split('/audit-logs/resource/')[1]
      ? ['', ...url.pathname.split('/audit-logs/resource/')[1].split('/')]
      : ['', '', ''];
    const items = auditEntries.filter(
      (entry) =>
        entry.resource_type === resourceType &&
        entry.resource_id === decodeURIComponent(resourceId),
    );
    await route.fulfill({ status: 200, json: items });
  });

  await page.route('**/api/audit-logs/stats', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    await route.fulfill({
      status: 200,
      json: {
        total_entries: auditEntries.length,
        oldest_entry: auditEntries[auditEntries.length - 1]?.ts ?? null,
        newest_entry: auditEntries[0]?.ts ?? null,
        retention_days: null,
        entries_eligible_for_cleanup: 0,
      },
    });
  });

  await page.route('**/api/audit-logs/cleanup', async (route) => {
    if (route.request().method() !== 'POST') {
      await route.fallback();
      return;
    }

    await route.fulfill({
      status: 200,
      json: {
        message: 'No audit log entries eligible for cleanup.',
        deleted_count: 0,
      },
    });
  });

  // Facets for the audit log dropdown filters, derived from the fixture.
  await page.route('**/api/audit-logs/filter-options', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    const distinct = (values: (string | null)[]) =>
      [...new Set(values.filter((value): value is string => !!value))].sort();
    await route.fulfill({
      status: 200,
      json: {
        actions: distinct(auditEntries.map((entry) => entry.action)),
        outcomes: distinct(auditEntries.map((entry) => entry.outcome)),
        resource_types: distinct(auditEntries.map((entry) => entry.resource_type)),
        event_types: distinct(auditEntries.map((entry) => entry.event_type)),
        org_ids: [
          ...(auditEntries.some((entry) => entry.org_id === null) ? ['platform'] : []),
          ...distinct(auditEntries.map((entry) => entry.org_id)),
        ],
      },
    });
  });

  // Configuration Exchange schema template used by the YAML import panel.
  await page.route('**/api/config-exchange/schema', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        status: 200,
        json: {
          schema: [
            'schema_version: 2',
            'secrets: []',
            'sites: []',
            'devices:',
            '  - name: router-1',
            '    mgmt_host: 192.0.2.10',
            '    access_config:',
            '      ssh:',
            '        username_ref: "{{ env(\'HEGEMONY_SSH_USERNAME\') }}"',
            'flows: []',
            'variables: []',
            'flow_attachments: []',
            'notification_destinations: []',
            'schedules: []',
            'webhooks: []',
            'flow_subscriptions: []',
            'git_repositories: []',
            'inventory_providers: []',
          ].join('\n'),
        },
      });
      return;
    }

    await route.fallback();
  });

  await page.route('**/api/config-exchange/resource-families', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        status: 200,
        json: {
          families: [
            { value: 'device', label: 'Device' },
            { value: 'file_repository', label: 'File Repository' },
            { value: 'flow', label: 'Flow' },
            { value: 'flow_notification_subscription', label: 'Flow Notification Subscription' },
            { value: 'git_repository', label: 'Git Repository' },
            { value: 'inventory_provider_config', label: 'Inventory Provider Config' },
            { value: 'notification_destination', label: 'Notification Destination' },
            { value: 'permission_override', label: 'Permission Override' },
            { value: 'schedule', label: 'Schedule' },
            { value: 'secret', label: 'Secret' },
            { value: 'secret_backend', label: 'Secret Backend' },
            { value: 'site', label: 'Site' },
            { value: 'variable', label: 'Variable' },
            { value: 'webhook_endpoint', label: 'Webhook Endpoint' },
          ],
        },
      });
      return;
    }

    await route.fallback();
  });

  // Platform Sync
  await page.route(/\/api\/platform-sync\/profiles(\?.*)?$/, async (route) => {
    const method = route.request().method();

    if (method === 'GET') {
      await route.fulfill({
        status: 200,
        json: platformSyncProfiles
          .filter((profile) => !profile.deleted_at)
          .map((profile) => toPlatformSyncProfileListItem(profile)),
      });
      return;
    }

    if (method === 'POST') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      const created: PlatformSyncProfileRead = {
        id: `ps-profile-${Date.now()}`,
        name: String(body.name ?? 'New Platform Sync Profile'),
        description: (body.description as string | null) ?? null,
        git_repo_id: String(body.git_repo_id ?? 'gitrepo-1'),
        branch: String(body.branch ?? 'main'),
        base_path: String(body.base_path ?? 'platform/default'),
        enabled: Boolean(body.enabled ?? true),
        schedule_enabled: Boolean(body.schedule_enabled ?? false),
        schedule_interval_seconds:
          body.schedule_interval_seconds == null ? null : Number(body.schedule_interval_seconds),
        included_families:
          (body.included_families as PlatformSyncResourceFamily[] | undefined) ?? [],
        excluded_families:
          (body.excluded_families as PlatformSyncResourceFamily[] | undefined) ?? [],
        last_export_sha: null,
        last_bundle_hash: null,
        last_run_id: null,
        last_run_status: null,
        last_run_at: null,
        last_error: null,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
        created_by: 'e2e-user',
        updated_by: 'e2e-user',
        deleted_at: null,
      };

      platformSyncProfiles.push(created);
      platformSyncRunsByProfile.set(created.id, []);

      await route.fulfill({ status: 201, json: created });
      return;
    }

    await route.fallback();
  });

  await page.route(/\/api\/platform-sync\/profiles\/[^/?]+(\?.*)?$/, async (route) => {
    const method = route.request().method();
    const url = route.request().url();
    const profileId = url.split('/platform-sync/profiles/')[1]?.split('?')[0]?.split('/')[0] ?? '';
    const profileIndex = platformSyncProfiles.findIndex((profile) => profile.id === profileId);

    if (profileIndex < 0) {
      await route.fulfill({ status: 404, json: { detail: 'Profile not found' } });
      return;
    }

    if (method === 'GET') {
      await route.fulfill({ status: 200, json: platformSyncProfiles[profileIndex] });
      return;
    }

    if (method === 'PATCH') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      platformSyncProfiles[profileIndex] = {
        ...platformSyncProfiles[profileIndex],
        ...body,
        updated_at: new Date().toISOString(),
        updated_by: 'e2e-user',
      } as PlatformSyncProfileRead;
      await route.fulfill({ status: 200, json: platformSyncProfiles[profileIndex] });
      return;
    }

    if (method === 'DELETE') {
      platformSyncProfiles.splice(profileIndex, 1);
      platformSyncRunsByProfile.delete(profileId);
      await route.fulfill({ status: 204 });
      return;
    }

    await route.fallback();
  });

  await page.route(/\/api\/platform-sync\/profiles\/[^/?]+\/runs(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    const url = route.request().url();
    const profileId = url.split('/platform-sync/profiles/')[1]?.split('/runs')[0] ?? '';
    await route.fulfill({ status: 200, json: platformSyncRunsByProfile.get(profileId) ?? [] });
  });

  await page.route(/\/api\/platform-sync\/profiles\/[^/?]+\/export(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'POST') {
      await route.fallback();
      return;
    }

    const url = route.request().url();
    const profileId =
      url.split('/platform-sync/profiles/')[1]?.split('/export')[0]?.split('?')[0] ?? '';

    const now = new Date().toISOString();
    const newRun: PlatformSyncRunListItem = {
      id: `ps-run-${Date.now()}`,
      operation: 'export',
      trigger_source: 'manual',
      status: 'success',
      started_at: now,
      finished_at: now,
      duration_ms: 1000,
      source_sha: 'source-sha-mock',
      result_sha: 'result-sha-mock',
      counts: { create: 1, delete: 0, noop: 2 },
    };

    const currentRuns = platformSyncRunsByProfile.get(profileId) ?? [];
    platformSyncRunsByProfile.set(profileId, [newRun, ...currentRuns]);

    const profile = platformSyncProfiles.find((item) => item.id === profileId);
    if (profile) {
      profile.last_run_id = newRun.id;
      profile.last_run_status = newRun.status;
      profile.last_run_at = now;
      profile.last_export_sha = newRun.result_sha;
      profile.updated_at = now;
    }

    await route.fulfill({
      status: 200,
      json: {
        accepted: true,
        profile_id: profileId,
        operation: 'export',
        queued_run_id: newRun.id,
        message: 'Export completed',
      },
    });
  });

  await page.route(/\/api\/platform-sync\/runs\/[^/?]+(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    const url = route.request().url();
    const runId = url.split('/platform-sync/runs/')[1]?.split('?')[0] ?? '';
    let foundRun: PlatformSyncRunListItem | null = null;
    let profileId: string | null = null;
    for (const [id, runItems] of platformSyncRunsByProfile.entries()) {
      const item = runItems.find((run) => run.id === runId);
      if (item) {
        foundRun = item;
        profileId = id;
        break;
      }
    }

    if (!foundRun || !profileId) {
      await route.fulfill({ status: 404, json: { detail: 'Run not found' } });
      return;
    }

    const profile = platformSyncProfiles.find((item) => item.id === profileId);
    await route.fulfill({
      status: 200,
      json: {
        id: foundRun.id,
        profile_id: profileId,
        git_repo_id: profile?.git_repo_id ?? 'gitrepo-1',
        operation: foundRun.operation,
        trigger_source: foundRun.trigger_source,
        actor_user_id: 'e2e-user',
        requested_by: 'e2e-user',
        status: foundRun.status,
        started_at: foundRun.started_at,
        finished_at: foundRun.finished_at,
        duration_ms: foundRun.duration_ms,
        git_branch: profile?.branch ?? 'main',
        git_path: profile?.base_path ?? 'platform/default',
        source_sha: foundRun.source_sha,
        result_sha: foundRun.result_sha,
        counts: foundRun.counts,
        summary_json: {},
        error_message: null,
        notes: {},
      },
    });
  });

  // Settings - Import / Export
  await page.route('**/api/settings/import-export/schema', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        status: 200,
        json: {
          schema: [
            'schema_version: 2',
            'secrets: []',
            'sites: []',
            'devices:',
            '  - name: router-1',
            '    mgmt_host: 192.0.2.10',
            '    access_config:',
            '      ssh:',
            '        username_ref: "{{ env(\'HEGEMONY_SSH_USERNAME\') }}"',
            'flows: []',
            'variables: []',
            'flow_attachments: []',
            'notification_destinations: []',
            'schedules: []',
            'webhooks: []',
            'flow_subscriptions: []',
            'git_repositories: []',
            'inventory_providers: []',
          ].join('\n'),
        },
      });
    } else {
      await route.fallback();
    }
  });

  await page.route('**/api/settings/import-export/export', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        status: 200,
        contentType: 'application/x-yaml',
        body: 'sites: []\ndevices: []\n',
      });
    } else {
      await route.fallback();
    }
  });

  await page.route('**/api/settings/import-export/import', async (route) => {
    if (route.request().method() === 'POST') {
      const body = route.request().postDataJSON() as { dry_run?: boolean };
      await route.fulfill({
        status: 200,
        json: {
          success: true,
          dry_run: Boolean(body.dry_run),
          warnings: [],
          sites: { created: 0, updated: 0, skipped: 0, errors: [], diffs: [] },
          devices: { created: 0, updated: 0, skipped: 0, errors: [], diffs: [] },
          flows: { created: 0, updated: 0, skipped: 0, errors: [], diffs: [] },
          variables: { created: 0, updated: 0, skipped: 0, errors: [], diffs: [] },
          flow_attachments: { created: 0, updated: 0, skipped: 0, errors: [], diffs: [] },
          notification_destinations: {
            created: 0,
            updated: 0,
            skipped: 0,
            errors: [],
            diffs: [],
          },
          schedules: { created: 0, updated: 0, skipped: 0, errors: [], diffs: [] },
          webhooks: { created: 0, updated: 0, skipped: 0, errors: [], diffs: [] },
          flow_subscriptions: { created: 0, updated: 0, skipped: 0, errors: [], diffs: [] },
          git_repositories: { created: 0, updated: 0, skipped: 0, errors: [], diffs: [] },
          inventory_providers: { created: 0, updated: 0, skipped: 0, errors: [], diffs: [] },
        },
      });
    } else {
      await route.fallback();
    }
  });

  await page.route(/\/api\/settings\/secrets-backends\/[^/?]+(\?.*)?$/, async (route) => {
    const method = route.request().method();
    const url = route.request().url();
    const backendId = url.split('/settings/secrets-backends/')[1]?.split('?')[0];
    const backend = secretBackends.find((b) => b.id === backendId);

    if (!backend) {
      await route.fulfill({ status: 404, json: { detail: 'Backend not found' } });
      return;
    }

    if (method === 'GET') {
      await route.fulfill({
        status: 200,
        json: {
          ...backend,
          config: {
            address: 'http://vault:8200',
            kv_mount: 'hegemony',
            api_role_id: "{{ file('hegemony_vault_api_role_id') }}",
            api_secret_id: "{{ file('hegemony_vault_api_secret_id') }}",
          },
          description: backend.name,
          created_at: '2026-01-01T00:00:00Z',
          updated_at: '2026-01-02T00:00:00Z',
          created_by: 'system',
          updated_by: 'system',
        },
      });
    } else if (method === 'PATCH') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      const idx = secretBackends.findIndex((b) => b.id === backendId);
      if (idx >= 0) {
        secretBackends[idx] = {
          ...secretBackends[idx],
          name: String(body.name ?? secretBackends[idx].name),
          scheme: String(body.scheme ?? secretBackends[idx].scheme),
          schema_type: (body.schema_type as string | null) ?? secretBackends[idx].schema_type,
          is_default:
            typeof body.is_default === 'boolean'
              ? (body.is_default as boolean)
              : secretBackends[idx].is_default,
        };
      }
      await route.fulfill({
        status: 200,
        json: {
          ...secretBackends[idx],
          config: (body.config as Record<string, unknown>) || {},
          description: (body.description as string | null) || null,
          created_at: '2026-01-01T00:00:00Z',
          updated_at: new Date().toISOString(),
          created_by: 'system',
          updated_by: 'e2e-user',
        },
      });
    } else if (method === 'DELETE') {
      const idx = secretBackends.findIndex((b) => b.id === backendId);
      if (idx >= 0) secretBackends.splice(idx, 1);
      await route.fulfill({ status: 204 });
    } else {
      await route.fallback();
    }
  });

  // Secret providers (validation contract for UI)
  await page.route('**/api/secrets/providers', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    const providers = secretBackends.map((backend) => ({
      scheme: backend.scheme,
      pattern: `^\\{\\{\\s*secret\\(\\s*['"](${backend.scheme}://.+)['"]\\s*\\)\\s*\\}\\}\\s*$`,
      pattern_str: `{{ secret('${backend.scheme}://path/to/key') }}`,
      description: `Backend: ${backend.name}`,
      type: 'dynamic',
      backend_id: backend.id,
    }));

    await route.fulfill({ status: 200, json: providers });
  });

  // Secrets
  await page.route(/\/api\/secrets(\?.*)?$/, async (route) => {
    const method = route.request().method();

    if (method === 'GET') {
      await route.fulfill({ status: 200, json: secrets });
    } else if (method === 'POST') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      const created = {
        id: `secret-${Date.now()}`,
        org_id: null,
        name: String(body.name || 'new-secret'),
        description: (body.description as string | null) || null,
        backend_id: String(body.backend_id || 'backend-internal'),
        backend_scheme: 'vault',
        folder: String(body.folder || `orgs/default/secrets/${String(body.name || 'new-secret')}`),
        keys: Object.keys((body.values as Record<string, string>) || {}),
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
        last_rotated_at: new Date().toISOString(),
        created_by: 'e2e-user',
        updated_by: 'e2e-user',
        claimed: false,
        shared: false,
      };
      secrets.push(created);
      await route.fulfill({ status: 201, json: created });
    } else {
      await route.fallback();
    }
  });

  // Not `providers`: that is the provider list above, which this route would
  // otherwise shadow (it is registered later, so it wins) and answer with 404.
  await page.route(/\/api\/secrets\/(?!providers(?:\?|$))[^/?]+(\?.*)?$/, async (route) => {
    const method = route.request().method();
    const url = route.request().url();
    const secretId = url.split('/secrets/')[1]?.split('?')[0];
    // Named routes with their own mocks, not secret IDs: answering their
    // unserved methods here would hide them from the unmocked-request tracker.
    if (secretId === 'discovered' || secretId === 'step-writes') {
      await route.fallback();
      return;
    }
    const idx = secrets.findIndex((s) => s.id === secretId);

    if (idx < 0) {
      await route.fulfill({ status: 404, json: { detail: 'Secret not found' } });
      return;
    }

    if (method === 'GET') {
      await route.fulfill({ status: 200, json: secrets[idx] });
    } else if (method === 'PATCH') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      secrets[idx] = {
        ...secrets[idx],
        name: String(body.name ?? secrets[idx].name),
        description:
          body.description === undefined
            ? secrets[idx].description
            : (body.description as string | null),
        keys: body.values
          ? Array.from(
              new Set([
                ...(secrets[idx].keys || []),
                ...Object.keys(body.values as Record<string, string>),
              ]),
            )
          : secrets[idx].keys,
        updated_at: new Date().toISOString(),
        updated_by: 'e2e-user',
      };
      await route.fulfill({ status: 200, json: secrets[idx] });
    } else if (method === 'DELETE') {
      secrets.splice(idx, 1);
      await route.fulfill({ status: 200, json: { status: 'deleted', id: secretId } });
    } else {
      await route.fallback();
    }
  });

  // Secrets discovered in backends but not created via Hegemony. Registered AFTER the
  // /api/secrets/{id} mock above so it wins the (newest-first) route matching.
  await page.route(/\/api\/secrets\/discovered(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    await route.fulfill({
      status: 200,
      json: {
        items: [
          {
            backend_id: 'backend-internal',
            backend_tag: 'vault_internal',
            backend_scheme: 'vault',
            folder: 'orgs/default/secrets/legacy-external',
          },
        ],
      },
    });
  });

  // Where steps may write secrets (secret.write). Registered AFTER the
  // /api/secrets/{id} mock above so it wins the (newest-first) route matching.
  const stepSecretWrites = { enabled: false, prefixes: [] as string[] };
  await page.route(/\/api\/secrets\/step-writes(\?.*)?$/, async (route) => {
    const method = route.request().method();
    if (method === 'PUT') {
      const body = route.request().postDataJSON() as { enabled?: boolean; prefixes?: string[] };
      stepSecretWrites.enabled = Boolean(body.enabled);
      stepSecretWrites.prefixes = body.prefixes ?? [];
    } else if (method !== 'GET') {
      await route.fallback();
      return;
    }
    await route.fulfill({
      status: 200,
      json: {
        ...stepSecretWrites,
        root: 'orgs/default/secrets/',
        reference_root: 'vault://orgs/default/secrets/',
        shared_organization: false,
      },
    });
  });

  // Trusted CAs: one certificate per entry, a fingerprint once per organization.
  // The mock derives nothing from the PEM: a body naming `fingerprint_sha256`
  // (test-only) stands in for the derived fingerprint, and text without a
  // certificate is refused with the API's 400.
  await page.route('**/api/trusted-cas', async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      await route.fulfill({ status: 200, json: trustedCas });
      return;
    }
    if (method !== 'POST') {
      await route.fallback();
      return;
    }
    const body = route.request().postDataJSON() as Record<string, unknown>;
    const pem = String(body.pem ?? '');
    if (!pem.includes('-----BEGIN CERTIFICATE-----')) {
      await route.fulfill({
        status: 400,
        json: {
          detail: 'Invalid CA certificate: the PEM must contain valid PEM-encoded certificate(s)',
        },
      });
      return;
    }
    const fingerprint = String(body.fingerprint_sha256 ?? 'ab'.repeat(32));
    const existing = trustedCas.find((ca) => ca.fingerprint_sha256 === fingerprint);
    if (existing) {
      await route.fulfill({
        status: 409,
        json: { detail: `This certificate is trusted already as '${existing.name}'` },
      });
      return;
    }
    const created: TrustedCa = {
      id: `trusted-ca-${Date.now()}`,
      name: String(body.name ?? ''),
      pem,
      subject: 'CN=Mock Root CA',
      fingerprint_sha256: fingerprint,
      not_before: '2026-01-01T00:00:00Z',
      not_after: '2036-01-01T00:00:00Z',
      created_by: 'admin',
      created_at: new Date().toISOString(),
      updated_at: null,
    };
    trustedCas.push(created);
    await route.fulfill({ status: 201, json: created });
  });

  await page.route('**/api/trusted-cas/*', async (route) => {
    const caId = new URL(route.request().url()).pathname.split('/trusted-cas/')[1] || '';
    const method = route.request().method();
    const ca = trustedCas.find((entry) => entry.id === caId);
    if (!ca) {
      await route.fulfill({ status: 404, json: { detail: 'Trusted CA not found' } });
      return;
    }
    if (method === 'GET') {
      await route.fulfill({ status: 200, json: ca });
    } else if (method === 'PATCH') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      ca.name = String(body.name ?? ca.name);
      ca.updated_at = new Date().toISOString();
      await route.fulfill({ status: 200, json: ca });
    } else if (method === 'DELETE') {
      trustedCas.splice(trustedCas.indexOf(ca), 1);
      await route.fulfill({ status: 204, body: '' });
    } else {
      await route.fallback();
    }
  });

  // Registry credentials: one login per host per organization; shared rows
  // are read-only and 404 on every mutation and on the login test, as the API.
  await page.route('**/api/registry-credentials', async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      await route.fulfill({ status: 200, json: registryCredentials });
    } else if (method === 'POST') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      const host = String(body.host ?? '')
        .trim()
        .toLowerCase();
      if (registryCredentials.some((c) => !c.shared && c.host === host)) {
        await route.fulfill({
          status: 409,
          json: { detail: `A credential for ${host} already exists` },
        });
        return;
      }
      const created: RegistryCredential = {
        id: `registry-credential-${Date.now()}`,
        host,
        username: String(body.username ?? ''),
        password_ref: String(body.password_ref ?? ''),
        password_ref_set: Boolean(body.password_ref),
        description: body.description ? String(body.description) : null,
        last_connected_at: null,
        created_at: new Date().toISOString(),
        updated_at: null,
        shared: false,
      };
      registryCredentials.push(created);
      await route.fulfill({ status: 201, json: created });
    } else {
      await route.fallback();
    }
  });

  await page.route('**/api/registry-credentials/*', async (route) => {
    const reqUrl = new URL(route.request().url());
    const credentialId = reqUrl.pathname.split('/registry-credentials/')[1] || '';
    const method = route.request().method();
    const credential = registryCredentials.find((c) => c.id === credentialId);
    if (method === 'GET') {
      if (!credential) {
        await route.fulfill({ status: 404, json: { detail: 'Registry credential not found' } });
        return;
      }
      await route.fulfill({ status: 200, json: credential });
      return;
    }
    if (method === 'PATCH') {
      if (!credential || credential.shared) {
        await route.fulfill({ status: 404, json: { detail: 'Registry credential not found' } });
        return;
      }
      const body = route.request().postDataJSON() as Record<string, unknown>;
      let loginChanged = false;
      if (body.host !== undefined) {
        const host = String(body.host).trim().toLowerCase();
        if (
          registryCredentials.some((c) => !c.shared && c.id !== credential.id && c.host === host)
        ) {
          await route.fulfill({
            status: 409,
            json: { detail: `A credential for ${host} already exists` },
          });
          return;
        }
        loginChanged ||= host !== credential.host;
        credential.host = host;
      }
      if (body.username !== undefined) {
        loginChanged ||= String(body.username) !== credential.username;
        credential.username = String(body.username);
      }
      if (body.password_ref !== undefined) {
        loginChanged ||= String(body.password_ref) !== credential.password_ref;
        credential.password_ref = String(body.password_ref);
        credential.password_ref_set = Boolean(body.password_ref);
      }
      if (body.description !== undefined) {
        credential.description = body.description ? String(body.description) : null;
      }
      if (loginChanged) credential.last_connected_at = null;
      credential.updated_at = new Date().toISOString();
      await route.fulfill({ status: 200, json: credential });
      return;
    }
    if (method === 'DELETE') {
      if (!credential || credential.shared) {
        await route.fulfill({ status: 404, json: { detail: 'Registry credential not found' } });
        return;
      }
      registryCredentials.splice(registryCredentials.indexOf(credential), 1);
      await route.fulfill({ status: 204, body: '' });
      return;
    }
    await route.fallback();
  });

  // Login test: registered after the single-row route so it wins the
  // (newest-first) matching; always HTTP 200 with the outcome in the body.
  await page.route('**/api/registry-credentials/*/test', async (route) => {
    if (route.request().method() !== 'POST') {
      await route.fallback();
      return;
    }
    const reqUrl = new URL(route.request().url());
    const credentialId = reqUrl.pathname.split('/registry-credentials/')[1]?.split('/')[0] || '';
    const credential = registryCredentials.find((c) => c.id === credentialId);
    if (!credential || credential.shared) {
      await route.fulfill({ status: 404, json: { detail: 'Registry credential not found' } });
      return;
    }
    const result: RegistryCredentialTestResult = options.registryCredentialTestResult ?? {
      ok: true,
      host: credential.host,
      message: 'ok',
      error_kind: null,
    };
    if (result.ok) {
      credential.last_connected_at = new Date().toISOString();
    }
    await route.fulfill({ status: 200, json: { ...result, host: credential.host } });
  });

  // SSH host keys: list (optionally one host's, any port), pin (refuses a key
  // the host:port already trusts), forget, and the organization's mode.
  await page.route(/\/api\/ssh-host-keys(\?.*)?$/, async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      const host = new URL(route.request().url()).searchParams.get('host');
      const wanted = host?.trim().toLowerCase();
      await route.fulfill({
        status: 200,
        json: wanted ? sshHostKeys.filter((k) => k.host === wanted) : sshHostKeys,
      });
      return;
    }
    if (method === 'POST') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      const host = String(body.host ?? '')
        .trim()
        .toLowerCase();
      const port = Number(body.port ?? 22);
      const [keyType, blob] = String(body.public_key ?? '')
        .trim()
        .split(/\s+/);
      if (!keyType || !blob || !/^(ssh-|ecdsa-)/.test(keyType)) {
        await route.fulfill({ status: 422, json: { detail: 'not an SSH public key' } });
        return;
      }
      const publicKey = `${keyType} ${blob}`;
      if (
        sshHostKeys.some((k) => k.host === host && k.port === port && k.public_key === publicKey)
      ) {
        await route.fulfill({
          status: 409,
          json: { detail: `${host}:${port} already trusts this key` },
        });
        return;
      }
      const pinned: SshHostKey = {
        id: `ssh-host-key-${Date.now()}`,
        host,
        port,
        key_type: keyType,
        public_key: publicKey,
        fingerprint: `SHA256:pinned${sshHostKeys.length}${blob.slice(-12)}`,
        source: 'pinned',
        comment: body.comment ? String(body.comment) : null,
        learned_run_id: null,
        created_by: 'admin@example.com',
        created_at: new Date().toISOString(),
      };
      sshHostKeys.push(pinned);
      await route.fulfill({ status: 201, json: pinned });
      return;
    }
    await route.fallback();
  });

  await page.route('**/api/ssh-host-keys/*', async (route) => {
    const keyId = new URL(route.request().url()).pathname.split('/ssh-host-keys/')[1] || '';
    // Named routes with their own mocks, not key IDs.
    if (['policy', 'exemptions', 'refused', 'accept'].includes(keyId)) {
      await route.fallback();
      return;
    }
    if (route.request().method() === 'DELETE') {
      const index = sshHostKeys.findIndex((k) => k.id === keyId);
      if (index < 0) {
        await route.fulfill({ status: 404, json: { detail: 'SSH host key not found' } });
        return;
      }
      sshHostKeys.splice(index, 1);
      await route.fulfill({ status: 204, body: '' });
      return;
    }
    await route.fallback();
  });

  // Registered after the single-key route so it wins the (newest-first) matching.
  await page.route('**/api/ssh-host-keys/policy', async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      await route.fulfill({ status: 200, json: sshHostKeyPolicy });
      return;
    }
    if (method === 'PUT') {
      const body = route.request().postDataJSON() as { mode: SshHostKeyMode };
      sshHostKeyPolicy.mode = body.mode;
      await route.fulfill({ status: 200, json: sshHostKeyPolicy });
      return;
    }
    await route.fallback();
  });

  // The last key each host was refused for, and accepting it: the refused key
  // replaces the host:port's trusted keys, and only the key the host presented.
  await page.route(/\/api\/ssh-host-keys\/refused(\?.*)?$/, async (route) => {
    const host = new URL(route.request().url()).searchParams.get('host');
    const wanted = host?.trim().toLowerCase();
    await route.fulfill({
      status: 200,
      json: wanted ? sshHostKeyRefusals.filter((r) => r.host === wanted) : sshHostKeyRefusals,
    });
  });

  await page.route('**/api/ssh-host-keys/accept', async (route) => {
    const body = route.request().postDataJSON() as Record<string, unknown>;
    const host = String(body.host ?? '')
      .trim()
      .toLowerCase();
    const port = Number(body.port ?? 22);
    const index = sshHostKeyRefusals.findIndex(
      (r) => r.host === host && r.port === port && r.fingerprint === body.fingerprint,
    );
    if (index < 0) {
      await route.fulfill({
        status: 409,
        json: { detail: `${host}:${port} was not last refused for ${String(body.fingerprint)}` },
      });
      return;
    }
    const [refusal] = sshHostKeyRefusals.splice(index, 1);
    for (let i = sshHostKeys.length - 1; i >= 0; i -= 1) {
      if (sshHostKeys[i].host === host && sshHostKeys[i].port === port) sshHostKeys.splice(i, 1);
    }
    const accepted: SshHostKey = {
      id: `ssh-host-key-${Date.now()}`,
      host,
      port,
      key_type: refusal.key_type,
      public_key: refusal.public_key,
      fingerprint: refusal.fingerprint,
      source: 'accepted',
      comment: null,
      learned_run_id: refusal.run_id ?? null,
      created_by: 'operator@example.com',
      created_at: new Date().toISOString(),
    };
    sshHostKeys.push(accepted);
    await route.fulfill({ status: 200, json: accepted });
  });

  // Hosts whose key may change: list (optionally one host's), exempt, remove.
  await page.route(/\/api\/ssh-host-keys\/exemptions(\?.*)?$/, async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      const host = new URL(route.request().url()).searchParams.get('host');
      const wanted = host?.trim().toLowerCase();
      await route.fulfill({
        status: 200,
        json: wanted ? sshHostKeyExemptions.filter((e) => e.host === wanted) : sshHostKeyExemptions,
      });
      return;
    }
    if (method === 'POST') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      const host = String(body.host ?? '')
        .trim()
        .toLowerCase();
      const port = Number(body.port ?? 22);
      if (sshHostKeyExemptions.some((e) => e.host === host && e.port === port)) {
        await route.fulfill({ status: 409, json: { detail: `${host}:${port} is exempt already` } });
        return;
      }
      const exemption: SshHostKeyExemption = {
        id: `ssh-host-key-exemption-${Date.now()}`,
        host,
        port,
        comment: body.comment ? String(body.comment) : null,
        created_by: 'admin@example.com',
        created_at: new Date().toISOString(),
      };
      sshHostKeyExemptions.push(exemption);
      // Nothing is left to accept: the next connection stores the key the host presents.
      for (let i = sshHostKeyRefusals.length - 1; i >= 0; i -= 1) {
        if (sshHostKeyRefusals[i].host === host && sshHostKeyRefusals[i].port === port) {
          sshHostKeyRefusals.splice(i, 1);
        }
      }
      await route.fulfill({ status: 201, json: exemption });
      return;
    }
    await route.fallback();
  });

  await page.route('**/api/ssh-host-keys/exemptions/*', async (route) => {
    const id = new URL(route.request().url()).pathname.split('/exemptions/')[1] || '';
    if (route.request().method() === 'DELETE') {
      const index = sshHostKeyExemptions.findIndex((e) => e.id === id);
      if (index < 0) {
        await route.fulfill({ status: 404, json: { detail: 'SSH host key exemption not found' } });
        return;
      }
      sshHostKeyExemptions.splice(index, 1);
      await route.fulfill({ status: 204, body: '' });
      return;
    }
    await route.fallback();
  });

  // File repositories
  await page.route('**/api/file-repositories', async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      await route.fulfill({ status: 200, json: fileRepositories });
    } else if (method === 'POST') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      const name = String(body.name ?? 'New Repository');
      if (fileRepositories.some((r) => !r.shared && r.name === name)) {
        await route.fulfill({
          status: 409,
          json: { detail: 'File repository with this name already exists in this organization' },
        });
        return;
      }
      const makeDefault =
        Boolean(body.is_default) || !fileRepositories.some((r) => !r.shared && r.is_default);
      if (makeDefault) {
        for (const repo of fileRepositories) {
          if (!repo.shared) repo.is_default = false;
        }
      }
      const config = (body.config as Record<string, unknown> | undefined) ?? {};
      const created = {
        id: `repo-${Date.now()}`,
        name,
        kind: String(body.kind ?? 's3'),
        endpoint_url: String(body.endpoint_url ?? 'http://objectstore:9000'),
        bucket: String(body.bucket ?? 'hegemony'),
        prefix: String(body.prefix ?? 'files'),
        config,
        access_key_id_ref_set: Boolean(config.access_key_id_ref),
        secret_access_key_ref_set: Boolean(config.secret_access_key_ref),
        last_connected_at: null,
        is_default: makeDefault,
        managed: false,
        shared: false,
        created_at: new Date().toISOString(),
        updated_at: null,
      };
      fileRepositories.push(created);
      await route.fulfill({ status: 201, json: created });
    } else {
      await route.fallback();
    }
  });

  // Single-repository management (PATCH/DELETE). Registered before the
  // ensure-default route so that later registration keeps precedence for
  // its own URL (Playwright matches routes in reverse registration order).
  await page.route('**/api/file-repositories/*', async (route) => {
    const reqUrl = new URL(route.request().url());
    const repoId = reqUrl.pathname.split('/file-repositories/')[1] || '';
    // Named routes with their own mocks, not repository IDs.
    if (repoId === 'kinds' || repoId === 'ensure-default') {
      await route.fallback();
      return;
    }
    const method = route.request().method();
    const repo = fileRepositories.find((r) => r.id === repoId);

    if (method === 'GET') {
      if (!repo) {
        await route.fulfill({ status: 404, json: { detail: 'File repository not found' } });
        return;
      }
      await route.fulfill({ status: 200, json: repo });
      return;
    }
    if (method === 'PATCH') {
      if (!repo || repo.shared) {
        await route.fulfill({ status: 404, json: { detail: 'File repository not found' } });
        return;
      }
      if (repo.managed) {
        await route.fulfill({
          status: 409,
          json: {
            detail:
              'This repository is managed by deployment configuration (HEGEMONY_S3_*); its settings cannot be edited here.',
          },
        });
        return;
      }
      const body = route.request().postDataJSON() as Record<string, unknown>;
      if (body.name !== undefined) repo.name = String(body.name);
      if (body.bucket !== undefined) repo.bucket = String(body.bucket);
      if (body.prefix !== undefined) repo.prefix = String(body.prefix);
      if (body.endpoint_url !== undefined) repo.endpoint_url = String(body.endpoint_url);
      if (body.config !== undefined) {
        const config = (body.config as Record<string, unknown> | null) ?? {};
        repo.config = config;
        repo.access_key_id_ref_set = Boolean(config.access_key_id_ref);
        repo.secret_access_key_ref_set = Boolean(config.secret_access_key_ref);
      }
      repo.updated_at = new Date().toISOString();
      await route.fulfill({ status: 200, json: repo });
      return;
    }
    if (method === 'DELETE') {
      if (!repo || repo.shared) {
        await route.fulfill({ status: 404, json: { detail: 'File repository not found' } });
        return;
      }
      if (repo.managed || repo.is_default) {
        await route.fulfill({
          status: 409,
          json: {
            detail: repo.managed
              ? 'This repository is managed by deployment configuration (HEGEMONY_S3_*) and cannot be deleted.'
              : "This repository is the organization's default; set another default first.",
          },
        });
        return;
      }
      fileRepositories.splice(fileRepositories.indexOf(repo), 1);
      await route.fulfill({ status: 204, body: '' });
      return;
    }
    await route.fallback();
  });

  // Registered AFTER the /api/file-repositories/* mock above so it wins the
  // (newest-first) route matching — like the real router, where /kinds is
  // registered above the UUID-typed route.
  await page.route('**/api/file-repositories/kinds', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    await route.fulfill({
      status: 200,
      json: {
        kinds: [
          {
            kind: 's3',
            display_name: 'S3-compatible object storage',
            description: 'Amazon S3 or any S3-compatible endpoint (Versity, Ceph RGW, Garage, …)',
            config_schema: { type: 'object' },
          },
        ],
      },
    });
  });

  // Connection test: shared rows 404 (tenants must not probe the owning
  // org's credentials); outcome configurable via options.
  await page.route('**/api/file-repositories/*/test-connection', async (route) => {
    if (route.request().method() !== 'POST') {
      await route.fallback();
      return;
    }
    const reqUrl = new URL(route.request().url());
    const repoId = reqUrl.pathname.split('/file-repositories/')[1]?.split('/')[0] || '';
    const repo = fileRepositories.find((r) => r.id === repoId);
    if (!repo || repo.shared) {
      await route.fulfill({ status: 404, json: { detail: 'File repository not found' } });
      return;
    }
    const result = options.fileRepositoryTestResult ?? {
      ok: true,
      bucket: repo.bucket,
      message: `Bucket '${repo.bucket}' is reachable and listable`,
      error_kind: null,
    };
    repo.last_tested_at = new Date().toISOString();
    repo.last_test_ok = result.ok;
    repo.last_test_error = result.ok ? null : result.message;
    if (result.ok) {
      repo.last_connected_at = repo.last_tested_at;
    }
    await route.fulfill({ status: 200, json: { ...result, bucket: repo.bucket } });
  });

  // Set-default flips the org's default flag atomically.
  await page.route('**/api/file-repositories/*/set-default', async (route) => {
    if (route.request().method() !== 'POST') {
      await route.fallback();
      return;
    }
    const reqUrl = new URL(route.request().url());
    const repoId = reqUrl.pathname.split('/file-repositories/')[1]?.split('/')[0] || '';
    const repo = fileRepositories.find((r) => r.id === repoId);
    if (!repo || repo.shared) {
      await route.fulfill({ status: 404, json: { detail: 'File repository not found' } });
      return;
    }
    for (const other of fileRepositories) {
      if (!other.shared && other.id !== repo.id) other.is_default = false;
    }
    repo.is_default = true;
    repo.updated_at = new Date().toISOString();
    await route.fulfill({ status: 200, json: repo });
  });

  // The API resolves the repository from the path and refuses writes to a
  // missing one or to a shared-org row; mocks that always wrote to
  // 'repo-default' let a spec pass while the app wrote to the wrong place.
  const repoIdFromPath = (url: string) =>
    new URL(url).pathname.split('/file-repositories/')[1]?.split('/')[0] || '';
  const writableRepo = (url: string) => {
    const repo = fileRepositories.find((r) => r.id === repoIdFromPath(url));
    return repo && !repo.shared ? repo : undefined;
  };
  // Files reached through a shared repository are read-only for the caller org.
  const ownFile = (file: { file_repository_id?: string }) =>
    !fileRepositories.find((r) => r.id === file.file_repository_id)?.shared;

  // Stores an uploaded file like the API: the same bytes again come back as
  // the stored file (the API dedups by content; here the size stands in for
  // it), and a name the folder already has is refused.
  const storeUploaded = (
    repo: { id: string },
    upload: {
      filename: string;
      folderPath: string;
      size: number;
      tags: Record<string, unknown>;
      attributes: Record<string, unknown>;
    },
  ): { status: number; json: any } => {
    const sameName = storedFiles.find(
      (f) =>
        f.file_repository_id === repo.id &&
        f.filename === upload.filename &&
        (f.folder_path || '') === upload.folderPath,
    );
    if (sameName && sameName.size_bytes === upload.size) {
      return { status: 201, json: sameName };
    }
    if (sameName) {
      const where = upload.folderPath ? `folder ${upload.folderPath}` : 'the repository root';
      return {
        status: 409,
        json: { detail: `A file named ${upload.filename} already exists in ${where}` },
      };
    }
    const newFile = {
      id: `file-${Date.now()}-${storedFiles.length}`,
      file_repository_id: repo.id,
      type: 'file',
      filename: upload.filename,
      content_type: 'application/octet-stream',
      size_bytes: upload.size,
      sha256: 'x'.repeat(64),
      sha512: null,
      md5: null,
      object_key: `files/${upload.filename}`,
      source: 'upload',
      source_url: null,
      folder_path: upload.folderPath,
      tags: upload.tags,
      attributes: upload.attributes,
      created_at: new Date().toISOString(),
      updated_at: null,
      deleted_at: null,
    };
    storedFiles.push(newFile as any);
    return { status: 201, json: newFile };
  };

  await page.route('**/api/file-repositories/*/files/upload', async (route) => {
    const repo = writableRepo(route.request().url());
    if (!repo) {
      await route.fulfill({ status: 404, json: { detail: 'File repository not found' } });
      return;
    }
    // Reads the multipart form like the API: the file's name and size, the
    // folder, and the tags.
    const body = route.request().postDataBuffer()?.toString('latin1') ?? '';
    const field = (name: string) =>
      body.match(new RegExp(`name="${name}"\\r\\n\\r\\n([^\\r]*)\\r\\n`))?.[1];
    const filePart = body.match(/name="file"; filename="([^"]*)"[^]*?\r\n\r\n([^]*?)\r\n--/);
    await route.fulfill(
      storeUploaded(repo, {
        filename: filePart?.[1] || 'uploaded-file.bin',
        folderPath: field('folder_path') ?? '',
        size: filePart ? filePart[2].length : 1024,
        tags: JSON.parse(field('tags') || '{}'),
        attributes: JSON.parse(field('attributes') || '{}'),
      }),
    );
  });

  // Resumable (tus) uploads: create, offset, chunks, cancel.
  type MockUpload = {
    id: string;
    repoId: string;
    filename: string;
    folderPath: string;
    tags: Record<string, unknown>;
    attributes: Record<string, unknown>;
    length: number;
    received: number;
    storedFile: any;
    completedAt: string | null;
  };
  const uploads = new Map<string, MockUpload>();
  const uploadStatus = (upload: MockUpload) => ({
    id: upload.id,
    file_repository_id: upload.repoId,
    filename: upload.filename,
    folder_path: upload.folderPath,
    length: upload.length,
    received: upload.received,
    expires_at: new Date(Date.now() + 86_400_000).toISOString(),
    completed_at: upload.completedAt,
    stored_file: upload.storedFile,
  });
  const tusHeaders = (upload?: MockUpload) => ({
    'Tus-Resumable': '1.0.0',
    ...(upload ? { 'Upload-Offset': String(upload.received) } : {}),
  });

  await page.route('**/api/file-repositories/*/uploads', async (route) => {
    const request = route.request();
    if (request.method() !== 'POST') return route.fallback();
    const repo = writableRepo(request.url());
    if (!repo) {
      await route.fulfill({ status: 404, json: { detail: 'File repository not found' } });
      return;
    }
    const metadata: Record<string, string> = {};
    for (const pair of (request.headers()['upload-metadata'] ?? '').split(',')) {
      const [key, value = ''] = pair.trim().split(' ');
      if (key) metadata[key] = Buffer.from(value, 'base64').toString('utf-8');
    }
    const length = Number(request.headers()['upload-length'] ?? '0');
    // Tags and attributes may come in a JSON body instead (the UI sends them so).
    const body = (request.postDataJSON() ?? {}) as {
      tags?: Record<string, unknown> | null;
      attributes?: Record<string, unknown> | null;
    };
    const folderPath = metadata.folder_path ?? '';
    const taken = storedFiles.find(
      (f) =>
        f.file_repository_id === repo.id &&
        f.filename === metadata.filename &&
        (f.folder_path || '') === folderPath,
    );
    if (taken && taken.size_bytes !== length) {
      const where = folderPath ? `folder ${folderPath}` : 'the repository root';
      await route.fulfill({
        status: 409,
        json: { detail: `A file named ${metadata.filename} already exists in ${where}` },
      });
      return;
    }
    const upload: MockUpload = {
      id: `upload-${uploads.size + 1}-${Date.now()}`,
      repoId: repo.id,
      filename: metadata.filename,
      folderPath,
      tags: body.tags ?? JSON.parse(metadata.tags || '{}'),
      attributes: body.attributes ?? JSON.parse(metadata.attributes || '{}'),
      length,
      received: 0,
      storedFile: null,
      completedAt: null,
    };
    uploads.set(upload.id, upload);
    await route.fulfill({
      status: 201,
      headers: { ...tusHeaders(upload), Location: `uploads/${upload.id}` },
      json: uploadStatus(upload),
    });
  });

  await page.route('**/api/file-repositories/*/uploads/*', async (route) => {
    const request = route.request();
    const id = new URL(request.url()).pathname.split('/').pop() ?? '';
    const upload = uploads.get(id);
    if (!upload) {
      await route.fulfill({ status: 404, json: { detail: 'Upload not found' } });
      return;
    }
    const method = request.method();
    if (method === 'GET' || method === 'HEAD') {
      await route.fulfill({ status: 200, headers: tusHeaders(upload), json: uploadStatus(upload) });
      return;
    }
    if (method === 'DELETE') {
      uploads.delete(id);
      await route.fulfill({ status: 204, headers: tusHeaders() });
      return;
    }
    if (method !== 'PATCH') return route.fallback();
    const offset = Number(request.headers()['upload-offset']);
    if (offset !== upload.received) {
      await route.fulfill({
        status: 409,
        headers: tusHeaders(upload),
        json: { detail: `The upload is at offset ${upload.received}, not ${offset}` },
      });
      return;
    }
    upload.received += request.postDataBuffer()?.length ?? 0;
    if (upload.received < upload.length) {
      await route.fulfill({ status: 204, headers: tusHeaders(upload) });
      return;
    }
    const stored = storeUploaded(
      { id: upload.repoId },
      {
        filename: upload.filename,
        folderPath: upload.folderPath,
        size: upload.length,
        tags: upload.tags,
        attributes: upload.attributes,
      },
    );
    if (stored.status !== 201) {
      uploads.delete(id);
      await route.fulfill({ ...stored, headers: tusHeaders() });
      return;
    }
    upload.storedFile = stored.json;
    upload.completedAt = new Date().toISOString();
    await route.fulfill({
      status: 204,
      headers: { ...tusHeaders(upload), 'Hegemony-Stored-File-Id': stored.json.id },
    });
  });

  await page.route('**/api/file-repositories/*/files/import', async (route) => {
    const repo = writableRepo(route.request().url());
    if (!repo) {
      await route.fulfill({ status: 404, json: { detail: 'File repository not found' } });
      return;
    }
    // Mock file import
    const body = route.request().postDataJSON();
    const newFile = {
      id: `file-${Date.now()}`,
      file_repository_id: repo.id,
      type: body?.type || 'file',
      filename: body?.filename || 'imported-file.bin',
      content_type: 'application/octet-stream',
      size_bytes: 1073741824,
      sha256: body?.sha256 || 'y'.repeat(64),
      sha512: null,
      md5: null,
      object_key: `files/imported-file-${Date.now()}.bin`,
      source: 'import',
      source_url: body?.url || 'https://example.com/file.bin',
      folder_path: body?.folder_path || '',
      tags: body?.tags || {},
      attributes: body?.attributes || {},
      created_at: new Date().toISOString(),
      updated_at: null,
      deleted_at: null,
    };
    storedFiles.push(newFile as any);
    await route.fulfill({ status: 201, json: newFile });
  });

  await page.route('**/api/file-repositories/*/folders*', async (route) => {
    const reqUrl = new URL(route.request().url());
    const method = route.request().method();
    const fileRepositoryId = repoIdFromPath(reqUrl.href);
    if (method !== 'GET' && !writableRepo(reqUrl.href)) {
      await route.fulfill({ status: 404, json: { detail: 'File repository not found' } });
      return;
    }
    const folders = repositoryFolders[fileRepositoryId] ?? [];

    if (method === 'GET') {
      await route.fulfill({
        status: 200,
        json: folders.map((path, idx) => ({
          id: `folder-${fileRepositoryId}-${idx}`,
          file_repository_id: fileRepositoryId,
          path,
          created_at: new Date().toISOString(),
          updated_at: null,
        })),
      });
      return;
    }

    if (method === 'POST') {
      const body = route.request().postDataJSON() as { path?: string };
      const path = String(body.path || '').trim();
      if (path && !folders.includes(path)) {
        folders.push(path);
      }
      repositoryFolders[fileRepositoryId] = folders;

      await route.fulfill({
        status: 201,
        json: {
          id: `folder-${fileRepositoryId}-${Date.now()}`,
          file_repository_id: fileRepositoryId,
          path,
          created_at: new Date().toISOString(),
          updated_at: null,
        },
      });
      return;
    }

    if (method === 'DELETE') {
      const path = reqUrl.searchParams.get('path') || '';
      repositoryFolders[fileRepositoryId] = folders.filter((f) => f !== path);
      await route.fulfill({ status: 200, json: { status: 'deleted', path } });
      return;
    }

    await route.fallback();
  });

  // Folders created on their own plus those the files imply, ancestors included.
  await page.route('**/api/file-repositories/*/folders/summary', async (route) => {
    const fileRepositoryId = repoIdFromPath(route.request().url());
    if (!fileRepositories.some((r) => r.id === fileRepositoryId)) {
      await route.fulfill({ status: 404, json: { detail: 'File repository not found' } });
      return;
    }
    const registered = new Set(repositoryFolders[fileRepositoryId] ?? []);
    const counts = new Map<string, number>();
    for (const file of storedFiles) {
      const path = file.folder_path || '';
      if (file.file_repository_id !== fileRepositoryId || !path) continue;
      counts.set(path, (counts.get(path) ?? 0) + 1);
    }
    const paths = new Set<string>();
    for (const path of [...registered, ...counts.keys()]) {
      const parts = path.split('/');
      for (let depth = 1; depth <= parts.length; depth += 1) {
        paths.add(parts.slice(0, depth).join('/'));
      }
    }
    await route.fulfill({
      status: 200,
      json: [...paths].sort().map((path) => ({
        path,
        file_count: counts.get(path) ?? 0,
        registered: registered.has(path),
      })),
    });
  });

  await page.route('**/api/file-repositories/*/folders/rename', async (route) => {
    if (route.request().method() !== 'POST') {
      await route.fallback();
      return;
    }

    const url = route.request().url();
    const fileRepositoryId = url.split('/file-repositories/')[1]?.split('/')[0] || 'repo-default';
    const body = route.request().postDataJSON() as { from_path?: string; to_path?: string };
    const fromPath = String(body.from_path || '');
    const toPath = String(body.to_path || '');
    const folders = repositoryFolders[fileRepositoryId] ?? [];

    repositoryFolders[fileRepositoryId] = folders.map((path) => {
      if (path === fromPath) return toPath;
      if (path.startsWith(`${fromPath}/`)) return `${toPath}/${path.slice(fromPath.length + 1)}`;
      return path;
    });

    for (const file of storedFiles) {
      if (file.file_repository_id !== fileRepositoryId) continue;
      const current = file.folder_path || '';
      if (current === fromPath) {
        file.folder_path = toPath;
      } else if (current.startsWith(`${fromPath}/`)) {
        file.folder_path = `${toPath}/${current.slice(fromPath.length + 1)}`;
      }
    }

    await route.fulfill({
      status: 200,
      json: {
        status: 'renamed',
        from_path: fromPath,
        to_path: toPath,
        files_updated: 0,
      },
    });
  });

  // Files endpoints
  await page.route(/\/api\/files(\?.*)?$/, async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      const params = new URL(route.request().url()).searchParams;
      const repoFilter = params.get('file_repository_id');
      // tags[key]=value: a file must carry every named tag with that value.
      const tagFilters = [...params.entries()].flatMap(([name, value]) => {
        const match = /^tags\[(.+)\]$/.exec(name);
        return match ? [[match[1], value] as const] : [];
      });
      // Mirrors the API: an exact folder, a file-name substring, newest first, paged.
      const folderFilter = params.get('folder_path');
      const search = (params.get('search') ?? '').trim().toLowerCase();
      const typeFilter = params.get('file_type');
      const limit = Number(params.get('limit') ?? 200);
      const offset = Number(params.get('offset') ?? 0);
      const files = storedFiles
        .filter(
          (f) =>
            (!repoFilter || f.file_repository_id === repoFilter) &&
            (folderFilter === null ||
              (f.folder_path || '') === folderFilter.replace(/^\/+|\/+$/g, '')) &&
            (!search || f.filename.toLowerCase().includes(search)) &&
            (!typeFilter || f.type === typeFilter) &&
            tagFilters.every(([key, value]) => (f.tags ?? {})[key] === value),
        )
        .sort((a, b) => b.created_at.localeCompare(a.created_at));
      await route.fulfill({ status: 200, json: files.slice(offset, offset + limit) });
    } else {
      await route.fallback();
    }
  });

  // Flows referencing a file (delete blockers); configurable via options.
  await page.route(/\/api\/files\/[\w-]+\/usage$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    await route.fulfill({
      status: 200,
      json: options.fileUsage ?? { flows: [], foreign_flow_count: 0 },
    });
  });

  // Files endpoint: supports both UUIDs and mock IDs like 'file-1'
  await page.route(/\/api\/files\/[\w-]+\/download-url$/, async (route) => {
    await route.fulfill({
      status: 200,
      json: {
        url: 'http://objectstore:9000/hegemony/files/test-file.bin?presigned=true',
        expires_at: new Date(Date.now() + 3600000).toISOString(),
        filename: 'test-file.bin',
      },
    });
  });

  await page.route(/\/api\/files\/[\w-]+$/, async (route) => {
    const method = route.request().method();
    const url = route.request().url();
    const id = url.split('/files/')[1]?.split('?')[0];

    if (method === 'GET') {
      const file = storedFiles.find((f) => f.id === id);
      if (file) {
        await route.fulfill({ status: 200, json: file });
      } else {
        await route.fulfill({ status: 404, json: { detail: 'Not found' } });
      }
    } else if (method === 'DELETE') {
      const idx = storedFiles.findIndex((f) => f.id === id);
      if (idx >= 0 && !ownFile(storedFiles[idx])) {
        await route.fulfill({ status: 404, json: { detail: 'Not found' } });
        return;
      }
      if (idx >= 0) storedFiles.splice(idx, 1);
      await route.fulfill({ status: 204 });
    } else if (method === 'PATCH') {
      // Field-by-field edit: removals first, then the keys to set.
      const file = storedFiles.find((f) => f.id === id);
      if (!file || !ownFile(file)) {
        await route.fulfill({ status: 404, json: { detail: 'File not found' } });
        return;
      }
      const body = route.request().postDataJSON() as StoredFileUpdate;
      if (body.filename && body.filename !== file.filename) {
        const taken = storedFiles.some(
          (other) =>
            other.id !== file.id &&
            other.file_repository_id === file.file_repository_id &&
            (other.folder_path || '') === (file.folder_path || '') &&
            other.filename === body.filename,
        );
        if (taken) {
          await route.fulfill({
            status: 409,
            json: { detail: `A file named ${body.filename} already exists in this folder` },
          });
          return;
        }
        file.filename = body.filename;
      }
      const tags = { ...file.tags };
      for (const key of body.remove_tags ?? []) delete tags[key];
      const attributes: Record<string, unknown> = { ...file.attributes };
      for (const key of body.remove_attributes ?? []) delete attributes[key];
      file.tags = { ...tags, ...body.tags };
      file.attributes = { ...attributes, ...body.attributes };
      await route.fulfill({ status: 200, json: file });
    } else {
      await route.fallback();
    }
  });

  await page.route(/\/api\/files\/[\w-]+\/move$/, async (route) => {
    if (route.request().method() !== 'POST') {
      await route.fallback();
      return;
    }

    const url = route.request().url();
    const id = url.split('/files/')[1]?.split('/move')[0];
    const body = route.request().postDataJSON() as { destination_folder_path?: string };
    const file = storedFiles.find((f) => f.id === id);

    if (!file || !ownFile(file)) {
      await route.fulfill({ status: 404, json: { detail: 'Not found' } });
      return;
    }

    file.folder_path = String(body?.destination_folder_path || '').trim();

    await route.fulfill({ status: 200, json: file });
  });

  // Ensure-default file repository endpoint
  await page.route('**/api/file-repositories/ensure-default', async (route) => {
    if (route.request().method() !== 'POST') {
      await route.fulfill({ status: 405, json: { detail: 'Method Not Allowed' } });
      return;
    }

    const internalRepoName = 'Internal object storage';
    const internalRepo = fileRepositories.find((r) => r.name === internalRepoName);
    if (internalRepo) {
      const responseRepo = {
        ...internalRepo,
        is_default: fileRepositories.some((r) => r.is_default) ? internalRepo.is_default : true,
      };
      await route.fulfill({ status: 200, json: responseRepo });
    } else {
      const hasDefaultRepo = fileRepositories.some((r) => r.is_default);
      const newRepo = {
        id: 'repo-default',
        name: internalRepoName,
        kind: 's3',
        endpoint_url: 'http://objectstore:9000',
        bucket: 'hegemony',
        prefix: 'files',
        is_default: !hasDefaultRepo,
        // The API provisions this row from deployment settings.
        managed: true,
        access_key_id_ref_set: false,
        secret_access_key_ref_set: false,
        shared: false,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      };
      fileRepositories.push(newRepo);
      await route.fulfill({ status: 201, json: newRepo });
    }
  });

  // Variables
  await page.route(/\/api\/variables(\?.*)?$/, async (route) => {
    const method = route.request().method();

    if (method === 'GET') {
      await route.fulfill({ status: 200, json: variables });
    } else if (method === 'POST') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      const now = new Date().toISOString();
      const created: Variable = {
        id: `variable-${Date.now()}`,
        name: String(body.name ?? 'NEW_VARIABLE'),
        description: body.description == null ? null : String(body.description),
        value: body.value ?? '',
        shared: false,
        created_at: now,
        updated_at: now,
      };
      variables.push(created);
      await route.fulfill({ status: 201, json: created });
    } else {
      await route.fallback();
    }
  });

  await page.route(/\/api\/variables\/[^/?]+(\?.*)?$/, async (route) => {
    const method = route.request().method();
    const url = route.request().url();
    const variableId = url.split('/variables/')[1]?.split('?')[0];
    const idx = variables.findIndex((item) => item.id === variableId);

    if (idx < 0) {
      await route.fulfill({ status: 404, json: { detail: 'Variable not found' } });
      return;
    }

    if (method === 'GET') {
      await route.fulfill({ status: 200, json: variables[idx] });
    } else if (method === 'PATCH') {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      variables[idx] = {
        ...variables[idx],
        name: String(body.name ?? variables[idx].name),
        description: (body.description as string | null) ?? variables[idx].description,
        value: body.value ?? variables[idx].value,
        updated_at: new Date().toISOString(),
      } as Variable;
      await route.fulfill({ status: 200, json: variables[idx] });
    } else if (method === 'DELETE') {
      variables.splice(idx, 1);
      await route.fulfill({ status: 204 });
    } else {
      await route.fallback();
    }
  });

  // Schedules
  // Match /api/schedules with or without ?deleted_only=true / ?include_deleted=true
  await page.route(/\/api\/schedules(\?.*)?$/, async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      const url = new URL(route.request().url());
      const includeDeleted = url.searchParams.get('include_deleted') === 'true';
      const deletedOnly = url.searchParams.get('deleted_only') === 'true';
      const isDeletedSchedule = (s: unknown) =>
        Boolean((s as { deleted_at?: string | null }).deleted_at);

      const payload = deletedOnly
        ? schedules.filter(isDeletedSchedule)
        : includeDeleted
          ? schedules
          : schedules.filter((s) => !isDeletedSchedule(s));

      await route.fulfill({ status: 200, json: payload });
    } else if (method === 'POST') {
      const body = route.request().postDataJSON();
      const newSchedule = {
        id: `schedule-${Date.now()}`,
        ...body,
        flow_name: flows.find((f) => f.id === body.flow_id)?.name || 'Unknown Flow',
        status: body.enabled ? 'active' : 'disabled',
        last_run_at: null,
        next_run_at:
          body.schedule_type === 'one_time'
            ? body.run_at
            : new Date(Date.now() + 3600000).toISOString(),
        created_at: new Date().toISOString(),
      };
      schedules.push(newSchedule);
      await route.fulfill({ status: 201, json: newSchedule });
    } else {
      await route.fallback();
    }
  });

  await page.route('**/api/schedules/*', async (route) => {
    const method = route.request().method();
    const url = route.request().url();
    const id = url.split('/schedules/')[1]?.split('?')[0]?.split('/')[0];

    // Handle /run endpoint first to prevent GET/PATCH/DELETE from swallowing it
    if (url.includes('/run')) {
      if (method !== 'POST') {
        await route.fulfill({
          status: 405,
          json: { detail: 'Method not allowed. Only POST is supported for /run endpoint.' },
        });
        return;
      }
      // POST /schedules/{id}/run
      const schedule = schedules.find((s) => s.id === id);
      if (schedule && schedule.status === 'active') {
        const runId = `run-${Date.now()}`;
        await route.fulfill({
          status: 200,
          json: {
            schedule_id: id,
            run_id: runId,
            workflow_id: `workflow-${runId}`,
          },
        });
      } else {
        await route.fulfill({ status: 400, json: { detail: 'Schedule is not active' } });
      }
      return;
    }

    if (method === 'GET') {
      const schedule = schedules.find((s) => s.id === id);
      if (schedule) {
        await route.fulfill({ status: 200, json: schedule });
      } else {
        await route.fulfill({ status: 404, json: { detail: 'Schedule not found' } });
      }
    } else if (method === 'PATCH') {
      const schedule = schedules.find((s) => s.id === id);
      if (schedule) {
        const body = route.request().postDataJSON();
        Object.assign(schedule, body);
        if (body.enabled !== undefined) {
          schedule.status = body.enabled ? 'active' : 'disabled';
        }
        await route.fulfill({ status: 200, json: schedule });
      } else {
        await route.fulfill({ status: 404, json: { detail: 'Schedule not found' } });
      }
    } else if (method === 'DELETE') {
      const index = schedules.findIndex((s) => s.id === id);
      if (index !== -1) {
        // Soft-delete: set deleted_at instead of removing from array
        (schedules[index] as any).deleted_at = new Date().toISOString();
        (schedules[index] as any).status = 'disabled';
        await route.fulfill({ status: 204 });
      } else {
        await route.fulfill({ status: 404, json: { detail: 'Schedule not found' } });
      }
    } else {
      await route.fallback();
    }
  });

  // ── Variable Contexts ──────────────────────────────────────
  await page.route('**/api/variable-contexts*', async (route) => {
    const url = new URL(route.request().url());
    const context = url.searchParams.get('context');

    const globalVarsScope = {
      scope: 'global_variables',
      label: 'Global Variables',
      variables: [
        {
          name: 'site_id',
          insert_text: '{{ vars.site_id }}',
          description: 'Primary site identifier',
        },
      ],
    };

    const runMetadataScope = {
      scope: 'run_metadata',
      label: 'Run Metadata',
      variables: [{ name: 'run_id', insert_text: '{{ run_id }}', description: 'Current run ID' }],
    };

    const stepOutputsScope = {
      scope: 'step_outputs',
      label: 'Step Outputs',
      variables: [],
      groups: [
        {
          group_id: 'check_ssh',
          label: 'Check SSH',
          entries: [
            {
              name: 'check_ssh.summary',
              insert_text: '{{ steps.check_ssh.summary }}',
              description: 'Step summary text',
            },
            {
              name: 'check_ssh.status',
              insert_text: '{{ steps.check_ssh.status }}',
              description: 'Step execution status',
            },
          ],
        },
        {
          group_id: 'apply_config',
          label: 'Apply Config',
          entries: [
            {
              name: 'apply_config.summary',
              insert_text: '{{ steps.apply_config.summary }}',
              description: 'Step summary text',
            },
            {
              name: 'apply_config.output.stdout',
              insert_text: '{{ steps.apply_config.output.stdout }}',
              description: 'Standard output from handler',
            },
          ],
        },
      ],
    };

    const notificationEventFieldsScope = {
      scope: 'notification_event_fields',
      label: 'Notification Event Fields',
      variables: [
        { name: 'title', insert_text: '{{ title }}', description: 'Notification title' },
        { name: 'body', insert_text: '{{ body }}', description: 'Notification body text' },
      ],
    };

    const destinationMessageFieldsScope = {
      scope: 'destination_message_fields',
      label: 'Destination Message Fields',
      variables: [
        { name: 'title', insert_text: '{{ title }}', description: 'Rendered notification title' },
        { name: 'body', insert_text: '{{ body }}', description: 'Rendered notification body' },
      ],
    };

    const deviceContextScope = {
      scope: 'device_context',
      label: 'Device Context',
      variables: [
        {
          name: 'device.hostname',
          insert_text: '{{ device.hostname }}',
          description: 'Target device hostname',
        },
      ],
    };

    const secretsScope = {
      scope: 'secrets',
      label: 'Secrets',
      variables: [],
      groups: [
        {
          group_id: 'secret-1',
          label: 'device_ssh',
          entries: [
            {
              name: 'username',
              insert_text: "{{ secret('vault://ssh/admin/username') }}",
              description: 'Key in vault://ssh/admin',
              type: 'string',
            },
            {
              name: 'password',
              insert_text: "{{ secret('vault://ssh/admin/password') }}",
              description: 'Key in vault://ssh/admin',
              type: 'string',
            },
          ],
        },
      ],
    };

    let scopes;
    if (context === 'notification') {
      scopes = [globalVarsScope, secretsScope, runMetadataScope, notificationEventFieldsScope];
    } else if (context === 'destination_message') {
      scopes = [destinationMessageFieldsScope];
    } else if (context === 'config') {
      scopes = [globalVarsScope, secretsScope];
    } else if (context === 'device') {
      scopes = [globalVarsScope, secretsScope];
    } else {
      // flow context (default)
      scopes = [
        globalVarsScope,
        secretsScope,
        runMetadataScope,
        deviceContextScope,
        stepOutputsScope,
      ];
    }

    await route.fulfill({ status: 200, json: { scopes } });
  });

  // ── Flow Interface Builder (Form tab) ──────────────────────
  // Default stubs so flow-editor specs that don't exercise the Form tab don't
  // hit the catch-all. Specs that test the builder override these afterwards.
  await page.route('**/api/flow-interface/field-types', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        status: 200,
        json: [
          {
            type: 'core.text',
            label: 'Text',
            category: 'Core',
            icon: 'type',
            capabilities: {
              supports_options: false,
              supports_multiple: false,
              supports_default: true,
              supports_validation: true,
              supports_conditions: true,
              supports_subtype: false,
              supports_multiline: false,
              is_target_role: false,
              routes_to: 'inputs',
            },
            default_config: {},
          },
        ],
      });
    } else {
      await route.fallback();
    }
  });

  await page.route('**/api/flow-interface/option-sources', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({ status: 200, json: [] });
    } else {
      await route.fallback();
    }
  });

  // GET a flow's interface graph (empty graph by default; compiled on demand
  // by the API, so the mock just returns no contract). The graph is saved as
  // part of the flow draft — there is no standalone PUT.
  await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract: null },
      });
    } else {
      await route.fallback();
    }
  });

  // Validate / options / preview-resolve — empty, valid defaults.
  await page.route(/\/api\/flows\/[^/]+\/interface\/validate(\?.*)?$/, async (route) => {
    if (route.request().method() === 'POST') {
      await route.fulfill({ status: 200, json: { valid: true, problems: [] } });
    } else {
      await route.fallback();
    }
  });

  await page.route(/\/api\/flows\/[^/]+\/interface\/options(\?.*)?$/, async (route) => {
    if (route.request().method() === 'POST') {
      await route.fulfill({ status: 200, json: { options: [], total: 0, truncated: false } });
    } else {
      await route.fallback();
    }
  });

  await page.route(/\/api\/flows\/[^/]+\/interface\/preview-resolve(\?.*)?$/, async (route) => {
    if (route.request().method() === 'POST') {
      await route.fulfill({
        status: 200,
        json: { resolved: {}, errors: [], warnings: [], related_targets: {} },
      });
    } else {
      await route.fallback();
    }
  });

  // Git Repositories
  await page.route(/\/api\/git-repositories(\?.*)?$/, async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      await route.fulfill({ status: 200, json: gitRepositories });
    } else if (method === 'POST') {
      const body = route.request().postDataJSON();
      const newRepo = {
        id: `gitrepo-${Date.now()}`,
        auth_secret_ref: null,
        ssh_key_secret_ref: null,
        auth_secret_ref_set: false,
        ssh_key_secret_ref_set: false,
        last_connected_at: null,
        created_at: new Date().toISOString(),
        updated_at: null,
        created_by: 'e2e-user',
        sync_stale_seconds: 300,
        ...body,
      };
      gitRepositories.push(newRepo);
      await route.fulfill({ status: 201, json: newRepo });
    } else {
      await route.fallback();
    }
  });

  await page.route(/\/api\/git-repositories\/[^/?]+\/test-connection(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'POST') {
      await route.fallback();
      return;
    }

    const repoId = route
      .request()
      .url()
      .split('/git-repositories/')[1]
      ?.split('/test-connection')[0];
    const repo = gitRepositories.find((item) => item.id === repoId);
    if (repo) {
      repo.last_connected_at = new Date().toISOString();
    }

    await route.fulfill({
      status: 200,
      json: {
        ok: true,
        message: 'Connection successful',
        checked_branch: repo?.branch ?? 'main',
        head_sha: 'abc123def456',
      },
    });
  });

  await page.route(/\/api\/git-repositories\/[^/?]+\/sync-history(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    const repoId = route.request().url().split('/git-repositories/')[1]?.split('/sync-history')[0];
    await route.fulfill({
      status: 200,
      json: {
        items: [
          {
            id: `git-history-${repoId}`,
            repo_id: repoId,
            operation: 'sync',
            status: 'succeeded',
            git_branch: gitRepositories.find((item) => item.id === repoId)?.branch ?? 'main',
            started_at: new Date().toISOString(),
            finished_at: new Date().toISOString(),
            result_sha: 'abc123def456',
          },
        ],
      },
    });
  });

  await page.route(/\/api\/git-repositories\/[^/?]+\/sync(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'POST') {
      await route.fallback();
      return;
    }

    const repoId = route.request().url().split('/git-repositories/')[1]?.split('/sync')[0];
    await route.fulfill({
      status: 200,
      json: {
        ok: true,
        repo_id: repoId,
        message: 'Repository sync completed',
        summary: {
          succeeded: 1,
          skipped: 0,
          failed: 0,
          conflicts: 0,
        },
      },
    });
  });

  await page.route(/\/api\/git-repositories\/[^/?]+\/tree(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    const url = new URL(route.request().url());
    const currentPath = url.searchParams.get('path') ?? '';
    const entries =
      currentPath === ''
        ? [
            { name: 'flows', path: 'flows', type: 'dir', size_bytes: null },
            { name: 'README.md', path: 'README.md', type: 'file', size_bytes: 128 },
          ]
        : [
            {
              name: 'example.yaml',
              path: `${currentPath}/example.yaml`.replace(/^\//, ''),
              type: 'file',
              size_bytes: 256,
            },
          ];

    await route.fulfill({
      status: 200,
      json: {
        path: currentPath,
        entries,
      },
    });
  });

  await page.route(/\/api\/git-repositories\/[^/?]+\/file(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }

    const url = new URL(route.request().url());
    const filePath = url.searchParams.get('path') ?? 'README.md';
    await route.fulfill({
      status: 200,
      json: {
        path: filePath,
        is_binary: false,
        content: `# Mock file\n\nPath: ${filePath}`,
      },
    });
  });

  await page.route('**/api/git-repositories/*', async (route) => {
    const method = route.request().method();
    const url = route.request().url();
    const afterRepos = url.split('/git-repositories/')[1]?.split('?')[0] ?? '';
    const segments = afterRepos.split('/').filter(Boolean);
    // Only handle single-segment paths (detail CRUD); let nested paths (e.g. /sync, /tree) pass through
    if (segments.length !== 1) {
      await route.fallback();
      return;
    }
    const id = segments[0];

    if (method === 'GET') {
      const repo = gitRepositories.find((r) => r.id === id);
      if (repo) {
        await route.fulfill({ status: 200, json: repo });
      } else {
        await route.fulfill({ status: 404, json: { detail: 'Not found' } });
      }
    } else if (method === 'PUT' || method === 'PATCH') {
      const body = route.request().postDataJSON();
      const idx = gitRepositories.findIndex((r) => r.id === id);
      if (idx >= 0) {
        gitRepositories[idx] = { ...gitRepositories[idx], ...body };
        await route.fulfill({ status: 200, json: gitRepositories[idx] });
      } else {
        await route.fulfill({ status: 404, json: { detail: 'Not found' } });
      }
    } else if (method === 'DELETE') {
      const idx = gitRepositories.findIndex((r) => r.id === id);
      if (idx >= 0) gitRepositories.splice(idx, 1);
      await route.fulfill({ status: 204 });
    } else {
      await route.fallback();
    }
  });

  // Permissions
  await page.route('**/api/settings/permissions', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        status: 200,
        json: {
          items: [
            {
              method: 'GET',
              path: '/api/v1/devices',
              action: 'device:view',
              policy: 'viewer',
              yaml_default_policy: 'viewer',
              inherited_policy: 'viewer',
              assignable_policies: ROUTE_POLICIES,
              source: 'default',
              is_overridden: false,
              editable: true,
              override_id: null,
              updated_at: null,
              updated_by: null,
            },
            {
              method: 'POST',
              path: '/api/v1/devices',
              action: 'device:manage',
              policy: 'operator',
              yaml_default_policy: 'operator',
              inherited_policy: 'operator',
              assignable_policies: ROUTE_POLICIES,
              source: 'default',
              is_overridden: false,
              editable: true,
              override_id: null,
              updated_at: null,
              updated_by: null,
            },
            {
              method: 'PATCH',
              path: '/orgs/{org_ref}/idp-mappings/{mapping_id}',
              action: 'org_idp_mapping:manage',
              policy: 'org_admin',
              yaml_default_policy: 'org_admin',
              inherited_policy: 'org_admin',
              assignable_policies: ROUTE_POLICIES,
              source: 'default',
              is_overridden: false,
              editable: true,
              override_id: null,
              updated_at: null,
              updated_by: null,
            },
          ],
          total: 3,
          override_count: 0,
        },
      });
    } else {
      await route.fallback();
    }
  });

  // Permissions: RBAC actions (resource:verb) that group the routes above.
  await page.route('**/api/settings/permissions/actions', async (route) => {
    if (route.request().method() === 'GET') {
      await route.fulfill({
        status: 200,
        json: {
          items: [
            {
              action: 'device:view',
              resource: 'device',
              verb: 'view',
              description: 'Read devices and their details.',
              default_policy: 'viewer',
              assignable_policies: ROUTE_POLICIES,
              policy: 'viewer',
              source: 'default',
              is_overridden: false,
              editable: true,
              routes: ['GET /api/v1/devices'],
              route_override_count: 0,
              override_id: null,
              updated_at: null,
              updated_by: null,
            },
            {
              action: 'device:manage',
              resource: 'device',
              verb: 'manage',
              description: 'Create, update and delete devices.',
              default_policy: 'operator',
              assignable_policies: ROUTE_POLICIES,
              policy: 'operator',
              source: 'default',
              is_overridden: false,
              editable: true,
              routes: ['POST /api/v1/devices'],
              route_override_count: 0,
              override_id: null,
              updated_at: null,
              updated_by: null,
            },
            {
              action: 'org_idp_mapping:manage',
              resource: 'org_idp_mapping',
              verb: 'manage',
              description: 'Manage IdP group-claim mappings of an organization.',
              default_policy: 'org_admin',
              assignable_policies: ROUTE_POLICIES,
              policy: 'org_admin',
              source: 'default',
              is_overridden: false,
              editable: true,
              routes: ['PATCH /orgs/{org_ref}/idp-mappings/{mapping_id}'],
              route_override_count: 0,
              override_id: null,
              updated_at: null,
              updated_by: null,
            },
          ],
          total: 3,
          override_count: 0,
        },
      });
    } else {
      await route.fallback();
    }
  });

  // Step handler types: the flow editor renders every handler config form from
  // this catalog (H2 cutover — no client-side handler schemas remain). The
  // fixture is a real GET /flows/step-handler-types response; regenerate it
  // after handler/schema changes with:
  //   uv run python -c "import asyncio, json; \
  //     from apps.api.routers.flows.handler_types import get_step_handler_types; \
  //     r = asyncio.run(get_step_handler_types()); \
  //     print(json.dumps({'items': [i.model_dump(mode='json') for i in r.items]}, indent=2))" \
  //     > apps/ui/e2e/fixtures/step-handler-types.json
  await page.route('**/api/flows/step-handler-types', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fulfill({ status: 405, json: { detail: 'Method Not Allowed' } });
      return;
    }
    await route.fulfill({ status: 200, json: stepHandlerTypesFixture });
  });
}
