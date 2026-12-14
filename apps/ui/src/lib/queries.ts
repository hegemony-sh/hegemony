// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Centralized React Query hooks for data fetching.
 *
 * Benefits:
 * - Automatic request deduplication (multiple components, one request)
 * - Smart caching with stale-while-revalidate
 * - Background refetch pauses when tab is hidden
 * - Configurable polling intervals per data type
 */

import {
  keepPreviousData,
  useQuery,
  useQueries,
  useMutation,
  useQueryClient,
} from '@tanstack/react-query';
import { useAuth } from '../auth/useAuth';
import {
  listRuns,
  getDashboardStats,
  getOrgHealth,
  getPlatformHealth,
  getSystemVersion,
  listApprovalProviders,
  getRunFilterOptions,
  listFlows,
  listDevices,
  getDevice,
  listInventoryProviders,
  searchDevices,
  listPendingApprovals,
  listApprovals,
  listSites,
  getRun,
  getRunTree,
  createRun,
  cancelRun,
  listSchedules,
  getSchedule,
  createSchedule,
  updateSchedule,
  triggerSchedule,
  deleteSchedule,
  listWebhooks,
  getWebhook,
  updateWebhook,
  getFlow,
  getFlowVersion,
  listMaintenanceJobs,
  listPlatformSyncProfiles,
  getPlatformSyncProfile,
  createPlatformSyncProfile,
  updatePlatformSyncProfile,
  deletePlatformSyncProfile,
  listPlatformSyncProfileRuns,
  exportPlatformSyncProfile,
  deleteFlow,
  permanentDeleteFlow,
  duplicateFlow,
  restoreDeletedFlow,
  setFlowManualRuns,
  listAuditLogs,
  getAuditLogEntry,
  getResourceAuditHistory,
  getAuditLogFilterOptions,
  getAuditLogStats,
  listFieldTypes,
  listFlowAttachments,
  listOptionSources,
  getInterfaceGraph,
  validateInterfaceGraph,
  getInterfaceOptions,
  previewResolveInterface,
  type ListFlowsOptions,
  type AuditLogListParams,
  type DeviceSearchParams,
  type RunListParams,
  type ApprovalListParams,
  type ApprovalListResponse,
} from '../api/client';
import type {
  ApprovalListItem,
  CreateRunRequest,
  InterfaceGraph,
  InterfaceOptionsRequest,
  InterfacePreviewResolveRequest,
  PlatformSyncProfileCreate,
  PlatformSyncProfileUpdate,
  ScheduleCreate,
  ScheduleUpdate,
  WebhookEndpointUpdate,
} from '../api/contract';
import { ACTIVE_RUN_STATUSES } from './runStatus';

// ============================================================
// Query Keys - Centralized for cache invalidation
// ============================================================

export const queryKeys = {
  // Keyed by org: switchOrg() reloads the page, but refreshUser() re-points
  // the X-Org-Id header in place, and the cache survives that. Without the
  // org in the key, Home would keep rendering the previous org's aggregate
  // snapshot while the refetch is in flight. Keying it makes the new org a
  // cache miss, so the page shows its loading state instead of another
  // tenant's numbers.
  dashboardStats: (orgId: string | null, windowDays: number) =>
    ['dashboard', 'stats', { orgId, windowDays }] as const,
  // Org-keyed for the same reason as the stats above, and window-keyed
  // because the sign-in and contributor figures move with the selector.
  orgHealth: (orgId: string | null, windowDays: number) =>
    ['dashboard', 'org-health', { orgId, windowDays }] as const,
  // Deliberately not org-keyed: platform health is cross-tenant by
  // definition, and access to it turns on a platform role, not the active org.
  platformHealth: ['platform', 'health'] as const,
  // Not org-keyed: the release is the same for every organization.
  systemVersion: ['system', 'version'] as const,
  // Not org-keyed: providers are the plugins installed on the platform.
  approvalProviders: ['approvals', 'providers'] as const,
  runs: (params?: RunListParams) => ['runs', params ?? {}] as const,
  runsDeleted: (params?: RunListParams) => ['runs', 'deleted', params ?? {}] as const,
  runFilterOptions: (deletedOnly: boolean, topLevel = false) =>
    ['runs', 'filter-options', { deletedOnly, topLevel }] as const,
  run: (id: string) => ['runs', id] as const,
  // Under 'runs', so invalidateRuns() refreshes open groups with the list.
  runTree: (id: string) => ['runs', 'tree', id] as const,
  flows: (options?: ListFlowsOptions) => ['flows', options ?? {}] as const,
  flow: (id: string) => ['flow', id] as const,
  devices: ['devices'] as const,
  device: (id: string) => ['devices', id] as const,
  deviceSearch: (params?: DeviceSearchParams) => ['devices', 'search', params ?? {}] as const,
  devicesDeleted: ['devices', 'deleted'] as const,
  inventoryProviders: (includeDeleted?: boolean) =>
    ['inventory', 'providers', { includeDeleted: includeDeleted ?? false }] as const,
  approvalsPending: (params?: ApprovalListParams) =>
    ['approvals', 'pending', params ?? {}] as const,
  approvalsAll: ['approvals', 'all'] as const,
  approvalsAllPage: (params?: ApprovalListParams) => ['approvals', 'all', params ?? {}] as const,
  sites: ['sites'] as const,
  sitesDeleted: ['sites', 'deleted'] as const,
  schedules: ['schedules'] as const,
  schedulesDeleted: ['schedules', 'deleted'] as const,
  schedule: (id: string) => ['schedule', id] as const,
  webhooks: ['webhooks'] as const,
  webhook: (id: string) => ['webhook', id] as const,
  flowVersion: (flowId: string, version: number) => ['flow-version', flowId, version] as const,
  auditLogs: (params?: AuditLogListParams) => ['auditLogs', params ?? {}] as const,
  auditLogFilterOptions: ['auditLogs', 'filter-options'] as const,
  auditLogEntry: (entryId: string) => ['auditLogs', 'entry', entryId] as const,
  resourceAuditHistory: (resourceType: string, resourceId: string, limit: number) =>
    ['auditLogs', 'resource', resourceType, resourceId, limit] as const,
  auditLogStats: ['auditLogStats'] as const,
  fieldTypes: ['flowInterface', 'fieldTypes'] as const,
  optionSources: ['flowInterface', 'optionSources'] as const,
  flowAttachments: (flowId: string) => ['flowInterface', 'attachments', flowId] as const,
  interfaceGraph: (flowId: string, version?: number | null) =>
    ['flowInterface', 'graph', flowId, { version: version ?? null }] as const,
  /** Every file repository browser; invalidate it after a change to any file. */
  fileRepositoryBrowsers: ['file-repository-browser'] as const,
  /** Everything one file repository browser shows; invalidate it after a change. */
  fileRepositoryBrowser: (repositoryId: string) =>
    ['file-repository-browser', repositoryId] as const,
  fileRepositoryFolderSummary: (repositoryId: string) =>
    ['file-repository-browser', repositoryId, 'folders'] as const,
  fileRepositoryFiles: (
    repositoryId: string,
    params: { folderPath: string | null; search: string; fileType: string | null },
  ) => ['file-repository-browser', repositoryId, 'files', params] as const,
  maintenanceJobs: ['settings', 'maintenance-jobs'] as const,
  platformSyncProfiles: ['settings', 'platform-sync', 'profiles'] as const,
  platformSyncProfile: (profileId: string) =>
    ['settings', 'platform-sync', 'profiles', profileId] as const,
  platformSyncRuns: (profileId: string) =>
    ['settings', 'platform-sync', 'profiles', profileId, 'runs'] as const,
} as const;

const APPROVALS_PAGE_SIZE = 100;
const MAX_APPROVAL_PAGES = 100;

async function fetchAllApprovalPages(
  fetchPage: (params: { page: number; per_page: number }) => Promise<ApprovalListResponse>,
): Promise<ApprovalListItem[]> {
  const items: ApprovalListItem[] = [];
  let lastPage = 0;
  // Assigned on the first iteration, before any read.
  let lastTotalPages: number;

  for (let page = 1; page <= MAX_APPROVAL_PAGES; page += 1) {
    const response = await fetchPage({ page, per_page: APPROVALS_PAGE_SIZE });
    lastPage = page;
    lastTotalPages = Math.max(1, response.total_pages || 1);
    items.push(...response.items);

    if (response.items.length === 0) {
      break;
    }

    if (page >= lastTotalPages) {
      break;
    }

    if (page === MAX_APPROVAL_PAGES) {
      throw new Error(
        `Approval pagination exceeded MAX_APPROVAL_PAGES=${MAX_APPROVAL_PAGES}; fetched page ${lastPage} of ${lastTotalPages}.`,
      );
    }
  }

  return items;
}

// ============================================================
// Dashboard (Home page) - Poll every 15s (aggregate snapshot)
// ============================================================

export function useDashboardStats(windowDays: number) {
  const { activeOrg } = useAuth();
  return useQuery({
    queryKey: queryKeys.dashboardStats(activeOrg?.id ?? null, windowDays),
    queryFn: () => getDashboardStats(windowDays),
    refetchInterval: 15000,
    refetchIntervalInBackground: false, // Stop polling when tab hidden
  });
}

/**
 * This organization's own health, for its administrators. Same gating rule as
 * platform health below — pass `enabled: false` for everyone else, since the
 * endpoint 403s for non-admins by design.
 *
 * Polled far more slowly than the stats above: role coverage, sign-ins and
 * provider syncs move on the scale of days, not seconds.
 */
export function useOrgHealth(enabled: boolean, windowDays: number) {
  const { activeOrg } = useAuth();
  return useQuery({
    queryKey: queryKeys.orgHealth(activeOrg?.id ?? null, windowDays),
    queryFn: () => getOrgHealth(windowDays),
    enabled,
    refetchInterval: 60000,
    refetchIntervalInBackground: false,
  });
}

/**
 * Deployment-wide health, for platform admins only. Pass `enabled: false`
 * for everyone else so the request is never made: the endpoint 403s for
 * non-platform-admins by design.
 */
export function usePlatformHealth(enabled: boolean) {
  return useQuery({
    queryKey: queryKeys.platformHealth,
    queryFn: getPlatformHealth,
    enabled,
    refetchInterval: 30000,
    refetchIntervalInBackground: false,
  });
}

/**
 * The release the API runs. Polled every five minutes, so a tab left open
 * across an upgrade notices that its UI bundle is now from another release.
 */
export function useSystemVersion() {
  return useQuery({
    queryKey: queryKeys.systemVersion,
    queryFn: getSystemVersion,
    staleTime: 5 * 60 * 1000,
    refetchInterval: 5 * 60 * 1000,
    refetchIntervalInBackground: false,
  });
}

/**
 * The approval providers installed (Jira, ...): their titles, config schemas
 * and poll limits. They change only with a deploy, so they are never refetched.
 */
export function useApprovalProviders(enabled = true) {
  return useQuery({
    queryKey: queryKeys.approvalProviders,
    queryFn: listApprovalProviders,
    staleTime: Number.POSITIVE_INFINITY,
    enabled,
  });
}

// ============================================================
// Runs - Poll every 5s (status changes frequently)
// ============================================================

export function useRuns() {
  return useQuery({
    queryKey: queryKeys.runs({ deleted_only: false, page: 1, per_page: 500 }),
    queryFn: async () => (await listRuns({ deleted_only: false, page: 1, per_page: 500 })).items,
    refetchInterval: 5000,
    refetchIntervalInBackground: false, // Stop polling when tab hidden
  });
}

export function useDeletedRuns() {
  return useQuery({
    queryKey: queryKeys.runsDeleted({ deleted_only: true, page: 1, per_page: 500 }),
    queryFn: async () => (await listRuns({ deleted_only: true, page: 1, per_page: 500 })).items,
    refetchInterval: 30000, // Poll less frequently for deleted runs
    refetchIntervalInBackground: false,
  });
}

export function useRunsPage(params: {
  deletedOnly?: boolean;
  page: number;
  perPage: number;
  sortBy?: RunListParams['sort_by'];
  sortDir?: RunListParams['sort_dir'];
  status?: string;
  name?: string;
  flowName?: string;
  statuses?: string[];
  flowNames?: string[];
  triggeredBy?: string[];
  createdBy?: string[];
  finishedAfter?: string;
  topLevel?: boolean;
  includeDescendants?: boolean;
}) {
  const queryParams: RunListParams = {
    deleted_only: params.deletedOnly ?? false,
    page: params.page,
    per_page: params.perPage,
    sort_by: params.sortBy,
    sort_dir: params.sortDir,
    status: params.status,
    name: params.name,
    flow_name: params.flowName,
    statuses: params.statuses,
    flow_names: params.flowNames,
    triggered_by: params.triggeredBy,
    created_by: params.createdBy,
    finished_after: params.finishedAfter,
    // Left out rather than sent as false, so a flat list keeps the request
    // (and the cache key) it always had.
    top_level: params.topLevel || undefined,
    include_descendants: params.includeDescendants || undefined,
  };

  return useQuery({
    queryKey: params.deletedOnly ? queryKeys.runsDeleted(queryParams) : queryKeys.runs(queryParams),
    queryFn: () => listRuns(queryParams),
    // Keep the previous page on screen while a new key loads. `finished_after`
    // is a trailing cutoff floored to the minute, so it advances once a minute
    // on its own and mints a key with no cached data. Without this the Runs
    // page hits its `isLoading` branch and replaces the whole table with
    // "Loading runs..." every 60s for as long as a window chip is active,
    // taking filter focus, selection and scroll position with it. It also
    // stops the table blanking when the user changes a filter or page.
    placeholderData: keepPreviousData,
    refetchInterval: params.deletedOnly ? 30000 : 5000,
    refetchIntervalInBackground: false,
  });
}

/**
 * Distinct values for the run list's dropdown filters (status, flow, trigger
 * kind), among top-level runs only when `topLevel` is set.
 */
export function useRunFilterOptions(deletedOnly: boolean, topLevel = false) {
  return useQuery({
    queryKey: queryKeys.runFilterOptions(deletedOnly, topLevel),
    queryFn: () => getRunFilterOptions(deletedOnly, topLevel),
    staleTime: 30000,
    refetchInterval: 30000,
    refetchIntervalInBackground: false,
  });
}

/**
 * The runs below one run, for its group in the grouped run list.
 *
 * Fetched only once the group is opened (`enabled`) and kept per run, so a
 * group closed and opened again shows at once while it refreshes. Polls at
 * the list's pace while the run or anything below it is still going.
 */
export function useRunTree(runId: string, options: { enabled: boolean; rootActive: boolean }) {
  return useQuery({
    queryKey: queryKeys.runTree(runId),
    queryFn: () => getRunTree(runId),
    enabled: options.enabled,
    refetchInterval: (query) =>
      options.rootActive ||
      (query.state.data?.nodes ?? []).some((node) => ACTIVE_RUN_STATUSES.has(node.status))
        ? 5000
        : false,
    refetchIntervalInBackground: false,
  });
}

export function useRunDetail(runId: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.run(runId),
    queryFn: () => getRun(runId),
    enabled,
    refetchInterval: (query) => {
      // Poll every 2s for active runs, stop for terminal states
      const status = query.state.data?.run?.status;
      const terminalStatuses = ['COMPLETED', 'FAILED', 'CANCELLED'];
      if (status && terminalStatuses.includes(status)) {
        return false; // Stop polling for completed runs
      }
      return 2000;
    },
    refetchIntervalInBackground: false,
  });
}

// Active runs count for nav badge
export function useActiveRunsCount() {
  const activeStatuses = ['RUNNING', 'PENDING', 'PAUSED', 'WAITING_APPROVAL', 'WAITING_WINDOW'];

  const activeCountQueries = useQueries({
    queries: activeStatuses.map((status) => ({
      queryKey: queryKeys.runs({ deleted_only: false, page: 1, per_page: 1, status }),
      queryFn: () => listRuns({ deleted_only: false, page: 1, per_page: 1, status }),
      refetchInterval: 5000,
      refetchIntervalInBackground: false,
    })),
  });

  return activeCountQueries.reduce((sum, query) => sum + (query.data?.total ?? 0), 0);
}

// ============================================================
// Flows - Poll every 30s (rarely changes)
// ============================================================

export function useFlows(options?: ListFlowsOptions) {
  return useQuery({
    queryKey: queryKeys.flows(options),
    queryFn: () => listFlows(options),
    staleTime: 10000, // Consider fresh for 10s
    refetchInterval: 30000, // Poll every 30s
    refetchIntervalInBackground: false,
  });
}

/** One flow by id — for callers that need a single flow's metadata and would
 *  otherwise pull (and poll) the whole flow list to find it. */
export function useFlow(flowId: string | undefined) {
  return useQuery({
    queryKey: queryKeys.flow(flowId ?? ''),
    queryFn: () => getFlow(flowId as string),
    enabled: !!flowId,
    staleTime: 10000,
  });
}

export function useActiveFlows() {
  return useQuery({
    queryKey: queryKeys.flows({ deletedOnly: false }),
    queryFn: () => listFlows({ deletedOnly: false }),
    staleTime: 10000,
    refetchInterval: 30000,
    refetchIntervalInBackground: false,
  });
}

export function useDeletedFlows() {
  return useQuery({
    queryKey: queryKeys.flows({ deletedOnly: true }),
    queryFn: () => listFlows({ deletedOnly: true }),
    staleTime: 10000,
    refetchInterval: 30000,
    refetchIntervalInBackground: false,
  });
}

// ============================================================
// Devices - No polling (almost never changes without user action)
// ============================================================

export function useDevices() {
  return useQuery({
    queryKey: queryKeys.devices,
    queryFn: () => listDevices(false),
    staleTime: 60000, // Consider fresh for 60s
    refetchInterval: false, // Only refetch on focus or manual
  });
}

export function useDevicesByIds(deviceIds: string[], enabled = true) {
  const uniqueDeviceIds = Array.from(new Set(deviceIds.filter(Boolean)));

  return useQueries({
    queries: uniqueDeviceIds.map((deviceId) => ({
      queryKey: queryKeys.device(deviceId),
      queryFn: () => getDevice(deviceId),
      enabled: enabled && Boolean(deviceId),
      staleTime: 60000,
      refetchInterval: false as const,
    })),
  });
}

export function useDeviceSearch(params: DeviceSearchParams, enabled = true) {
  return useQuery({
    queryKey: queryKeys.deviceSearch(params),
    queryFn: () => searchDevices(params),
    enabled,
    staleTime: 30000,
    refetchInterval: false,
  });
}

export function useInventoryProviders(includeDeleted = false) {
  return useQuery({
    queryKey: queryKeys.inventoryProviders(includeDeleted),
    queryFn: () => listInventoryProviders(includeDeleted),
    staleTime: 60000,
    refetchInterval: false,
  });
}

// ============================================================
// Approvals - Poll every 10s for pending
// ============================================================

export function usePendingApprovals() {
  return useQuery({
    queryKey: queryKeys.approvalsPending({ page: 1, per_page: 100 }),
    queryFn: async () =>
      fetchAllApprovalPages(({ page, per_page }) => listPendingApprovals({ page, per_page })),
    refetchInterval: 10000,
    refetchIntervalInBackground: false,
  });
}

export function usePendingApprovalsCount() {
  return useQuery({
    queryKey: queryKeys.approvalsPending({ page: 1, per_page: 1 }),
    queryFn: async () => (await listPendingApprovals({ page: 1, per_page: 1 })).total,
    refetchInterval: 10000,
    refetchIntervalInBackground: false,
  });
}

export function usePendingApprovalsPage(params: {
  page: number;
  perPage: number;
  sortBy?: ApprovalListParams['sort_by'];
  sortDir?: ApprovalListParams['sort_dir'];
  statusText?: string;
  title?: string;
  runName?: string;
  flowName?: string;
}) {
  const queryParams: ApprovalListParams = {
    page: params.page,
    per_page: params.perPage,
    sort_by: params.sortBy,
    sort_dir: params.sortDir,
    status_text: params.statusText,
    title: params.title,
    run_name: params.runName,
    flow_name: params.flowName,
  };

  return useQuery({
    queryKey: queryKeys.approvalsPending(queryParams),
    queryFn: () => listPendingApprovals(queryParams),
    refetchInterval: 10000,
    refetchIntervalInBackground: false,
  });
}

// ============================================================
// Schedules - Poll every 15s
// ============================================================

export function useSchedules() {
  return useQuery({
    queryKey: queryKeys.schedules,
    queryFn: () => listSchedules(false),
    refetchInterval: 15000,
    refetchIntervalInBackground: false,
  });
}

export function useDeletedSchedules() {
  return useQuery({
    queryKey: queryKeys.schedulesDeleted,
    queryFn: () => listSchedules(true),
    refetchInterval: 30000,
    refetchIntervalInBackground: false,
  });
}

export function useSchedule(scheduleId: string) {
  return useQuery({
    queryKey: queryKeys.schedule(scheduleId),
    queryFn: () => getSchedule(scheduleId),
    enabled: !!scheduleId,
  });
}

export function useCreateSchedule() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: ScheduleCreate) => createSchedule(payload),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.schedules }),
  });
}

export function useUpdateSchedule() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, payload }: { id: string; payload: ScheduleUpdate }) =>
      updateSchedule(id, payload),
    onSuccess: (_data, variables) => {
      queryClient.invalidateQueries({ queryKey: queryKeys.schedules });
      queryClient.invalidateQueries({ queryKey: ['schedule', variables.id] });
    },
  });
}

export function useTriggerSchedule(options?: { onSuccess?: (runId: string) => void }) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (scheduleId: string) => triggerSchedule(scheduleId),
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: queryKeys.schedules });
      options?.onSuccess?.(data.run_id);
    },
  });
}

export function useDeleteSchedule(options?: { onSuccess?: () => void }) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (scheduleId: string) => deleteSchedule(scheduleId),
    onSuccess: (_data, scheduleId) => {
      queryClient.invalidateQueries({ queryKey: queryKeys.schedules });
      queryClient.invalidateQueries({ queryKey: queryKeys.schedulesDeleted });
      queryClient.invalidateQueries({ queryKey: queryKeys.schedule(scheduleId) });
      options?.onSuccess?.();
    },
  });
}

// ============================================================
// Webhooks - Poll every 15s (matches schedules)
// ============================================================

export function useWebhooks(options?: { enabled?: boolean }) {
  return useQuery({
    queryKey: queryKeys.webhooks,
    queryFn: () => listWebhooks(false),
    refetchInterval: 15000,
    refetchIntervalInBackground: false,
    enabled: options?.enabled ?? true,
  });
}

export function useWebhook(webhookId: string | undefined) {
  return useQuery({
    queryKey: queryKeys.webhook(webhookId ?? ''),
    queryFn: () => getWebhook(webhookId as string),
    enabled: !!webhookId,
  });
}

export function useUpdateWebhook() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, payload }: { id: string; payload: WebhookEndpointUpdate }) =>
      updateWebhook(id, payload),
    onSuccess: (_data, variables) => {
      queryClient.invalidateQueries({ queryKey: queryKeys.webhooks });
      queryClient.invalidateQueries({ queryKey: queryKeys.webhook(variables.id) });
    },
  });
}

/**
 * Allow or refuse hand-started runs of a flow.
 *
 * Alongside useUpdateSchedule and useUpdateWebhook rather than with the flow
 * save: the Manual card on the Start node acts on the flow the same way the
 * schedule and webhook cards act on theirs - immediately, with no commit.
 * Invalidates the list too, because the Run button on every flow card reads it.
 */
export function useSetFlowManualRuns() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, enabled }: { id: string; enabled: boolean }) =>
      setFlowManualRuns(id, enabled),
    onSuccess: (_data, variables) => {
      queryClient.invalidateQueries({ queryKey: queryKeys.flow(variables.id) });
      queryClient.invalidateQueries({ queryKey: ['flows'] });
    },
  });
}

/** One committed flow version's definition; immutable, so cache it hard. */
export function useFlowVersionDefinition(flowId: string | undefined, version: number | null) {
  return useQuery({
    queryKey: queryKeys.flowVersion(flowId ?? '', version ?? 0),
    queryFn: () => getFlowVersion(flowId as string, version as number),
    enabled: !!flowId && version != null,
    staleTime: Infinity,
  });
}

export function useAllApprovals() {
  return useQuery({
    queryKey: queryKeys.approvalsAll,
    queryFn: async (): Promise<ApprovalListItem[]> =>
      fetchAllApprovalPages(({ page, per_page }) => listApprovals({ page, per_page })),
    staleTime: 30000,
    refetchInterval: 30000,
    refetchIntervalInBackground: false,
  });
}

export function useAllApprovalsPage(params: {
  page: number;
  perPage: number;
  sortBy?: ApprovalListParams['sort_by'];
  sortDir?: ApprovalListParams['sort_dir'];
  statusText?: string;
  statuses?: string[];
  title?: string;
  runName?: string;
  flowName?: string;
}) {
  const queryParams: ApprovalListParams = {
    page: params.page,
    per_page: params.perPage,
    sort_by: params.sortBy,
    sort_dir: params.sortDir,
    status_text: params.statusText,
    statuses: params.statuses,
    title: params.title,
    run_name: params.runName,
    flow_name: params.flowName,
  };

  return useQuery({
    queryKey: queryKeys.approvalsAllPage(queryParams),
    queryFn: () => listApprovals(queryParams),
    staleTime: 30000,
    refetchInterval: 30000,
    refetchIntervalInBackground: false,
  });
}

// ============================================================
// Sites - No polling
// ============================================================

export function useSites() {
  return useQuery({
    queryKey: queryKeys.sites,
    queryFn: () => listSites(undefined, true, false),
    staleTime: 60000,
    refetchInterval: false,
  });
}

// ============================================================
// Audit Logs - Poll every 30s for admin views
// ============================================================

export function useAuditLogs(params?: AuditLogListParams) {
  return useQuery({
    queryKey: queryKeys.auditLogs(params),
    queryFn: () => listAuditLogs(params),
    staleTime: 10000,
    refetchInterval: 30000,
    refetchIntervalInBackground: false,
    // Paging and filtering keep the previous page on screen instead of
    // flashing the loading state on every change.
    placeholderData: keepPreviousData,
  });
}

/** One entry by id, for deep links (`?entry=<id>`); disabled without an id. */
export function useAuditLogEntry(entryId: string | null) {
  return useQuery({
    queryKey: queryKeys.auditLogEntry(entryId ?? ''),
    queryFn: () => getAuditLogEntry(entryId ?? ''),
    enabled: entryId !== null && entryId !== '',
    staleTime: 60000,
    retry: false,
  });
}

/** The most recent entries about one object, for the History card on its page. */
export function useResourceAuditHistory(
  resourceType: string,
  resourceId: string | null | undefined,
  limit = 20,
) {
  return useQuery({
    queryKey: queryKeys.resourceAuditHistory(resourceType, resourceId ?? '', limit),
    queryFn: () => getResourceAuditHistory(resourceType, resourceId ?? '', limit),
    enabled: !!resourceId,
    staleTime: 30000,
    refetchInterval: 60000,
    refetchIntervalInBackground: false,
  });
}

/** Distinct values for the audit log's dropdown filters (action, outcome, ...). */
export function useAuditLogFilterOptions() {
  return useQuery({
    queryKey: queryKeys.auditLogFilterOptions,
    queryFn: () => getAuditLogFilterOptions(),
    staleTime: 30000,
    refetchInterval: 30000,
    refetchIntervalInBackground: false,
  });
}

export function useAuditLogStats() {
  return useQuery({
    queryKey: queryKeys.auditLogStats,
    queryFn: getAuditLogStats,
    staleTime: 30000,
    refetchInterval: 60000,
    refetchIntervalInBackground: false,
  });
}

// ============================================================
// Maintenance Jobs - Poll every 30s for admin operations views
// ============================================================

export function useMaintenanceJobs(enabled = true) {
  return useQuery({
    queryKey: queryKeys.maintenanceJobs,
    queryFn: listMaintenanceJobs,
    enabled,
    staleTime: 15000,
    refetchInterval: 30000,
    refetchIntervalInBackground: false,
  });
}

// ============================================================
// Platform Sync (export to Git) - admin operations page
// ============================================================

export function usePlatformSyncProfiles(enabled = true) {
  return useQuery({
    queryKey: queryKeys.platformSyncProfiles,
    queryFn: listPlatformSyncProfiles,
    enabled,
    staleTime: 10000,
    retry: 1,
    refetchInterval: 30000,
    refetchIntervalInBackground: false,
  });
}

export function usePlatformSyncProfile(profileId: string | null, enabled = true) {
  return useQuery({
    queryKey: queryKeys.platformSyncProfile(profileId ?? 'none'),
    queryFn: () => getPlatformSyncProfile(profileId as string),
    enabled: enabled && !!profileId,
    staleTime: 10000,
  });
}

export function usePlatformSyncProfileRuns(profileId: string | null, enabled = true) {
  return useQuery({
    queryKey: queryKeys.platformSyncRuns(profileId ?? 'none'),
    queryFn: () => listPlatformSyncProfileRuns(profileId as string, 25, 0),
    enabled: enabled && !!profileId,
    staleTime: 5000,
  });
}

// ============================================================
// Mutations with cache invalidation
// ============================================================

export function useCreateRun() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ request, stepMode }: { request: CreateRunRequest; stepMode?: boolean }) =>
      createRun(request, { stepMode }),
    onSuccess: () => {
      // Invalidate runs list to show new run
      queryClient.invalidateQueries({ queryKey: ['runs'] });
    },
  });
}

export function useCancelRun() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (runId: string) => cancelRun(runId),
    onSuccess: (_, runId) => {
      queryClient.invalidateQueries({ queryKey: ['runs'] });
      queryClient.invalidateQueries({ queryKey: queryKeys.run(runId) });
    },
  });
}

export function useDeleteFlow() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ flowId, force }: { flowId: string; force?: boolean }) =>
      force ? permanentDeleteFlow(flowId) : deleteFlow(flowId),
    onSuccess: () => {
      // Invalidate all flow queries
      queryClient.invalidateQueries({ queryKey: ['flows'] });
    },
  });
}

export function useDuplicateFlow() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (flowId: string) => duplicateFlow(flowId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['flows'] });
    },
  });
}

export function useRestoreFlow() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (flowId: string) => restoreDeletedFlow(flowId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['flows'] });
    },
  });
}

function invalidatePlatformSyncQueries(
  queryClient: ReturnType<typeof useQueryClient>,
  profileId?: string,
) {
  queryClient.invalidateQueries({ queryKey: queryKeys.platformSyncProfiles });
  if (profileId) {
    queryClient.invalidateQueries({ queryKey: queryKeys.platformSyncProfile(profileId) });
    queryClient.invalidateQueries({ queryKey: queryKeys.platformSyncRuns(profileId) });
  }
}

export function useCreatePlatformSyncProfile() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: PlatformSyncProfileCreate) => createPlatformSyncProfile(payload),
    onSuccess: (created) => invalidatePlatformSyncQueries(queryClient, created.id),
  });
}

export function useUpdatePlatformSyncProfile() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      profileId,
      payload,
    }: {
      profileId: string;
      payload: PlatformSyncProfileUpdate;
    }) => updatePlatformSyncProfile(profileId, payload),
    onSuccess: (_updated, variables) =>
      invalidatePlatformSyncQueries(queryClient, variables.profileId),
  });
}

export function useDeletePlatformSyncProfile() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (profileId: string) => deletePlatformSyncProfile(profileId),
    onSuccess: (_void, profileId) => {
      invalidatePlatformSyncQueries(queryClient, profileId);
      queryClient.removeQueries({ queryKey: queryKeys.platformSyncProfile(profileId) });
    },
  });
}

export function usePlatformSyncExport() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (profileId: string) => exportPlatformSyncProfile(profileId),
    onSuccess: (_res, profileId) => invalidatePlatformSyncQueries(queryClient, profileId),
  });
}

// ============================================================
// Flow Interface Builder hooks
// ============================================================

export function useFieldTypes() {
  return useQuery({
    queryKey: queryKeys.fieldTypes,
    queryFn: () => listFieldTypes(),
    staleTime: 5 * 60 * 1000, // Field types rarely change
  });
}

export function useOptionSources() {
  return useQuery({
    queryKey: queryKeys.optionSources,
    queryFn: () => listOptionSources(),
    staleTime: 5 * 60 * 1000,
  });
}

export function useFlowAttachments(flowId: string | undefined) {
  return useQuery({
    queryKey: queryKeys.flowAttachments(flowId ?? ''),
    queryFn: () => listFlowAttachments(flowId!),
    enabled: Boolean(flowId),
    staleTime: 60 * 1000,
  });
}

export function useInterfaceGraph(flowId: string | undefined, version?: number | null) {
  const normalizedVersion = version ?? undefined;

  return useQuery({
    queryKey: queryKeys.interfaceGraph(flowId ?? '', normalizedVersion),
    queryFn: () => getInterfaceGraph(flowId!, normalizedVersion),
    enabled: Boolean(flowId),
  });
}

export function useValidateInterface() {
  return useMutation({
    mutationFn: ({ flowId, graph }: { flowId: string; graph?: InterfaceGraph }) =>
      validateInterfaceGraph(flowId, graph),
  });
}

export function useInterfaceOptions() {
  return useMutation({
    mutationFn: ({
      flowId,
      body,
      version,
    }: {
      flowId: string;
      body: InterfaceOptionsRequest;
      version?: number | null;
    }) => getInterfaceOptions(flowId, body, version),
  });
}

export function usePreviewResolve() {
  return useMutation({
    mutationFn: ({
      flowId,
      body,
      version,
    }: {
      flowId: string;
      body: InterfacePreviewResolveRequest;
      version?: number | null;
    }) => previewResolveInterface(flowId, body, version),
  });
}

// ============================================================
// Utility hook for manual refresh
// ============================================================

export function useInvalidateQueries() {
  const queryClient = useQueryClient();

  return {
    invalidateRuns: () => {
      queryClient.invalidateQueries({ queryKey: ['runs'] });
    },
    invalidateFlows: () => queryClient.invalidateQueries({ queryKey: ['flows'] }),
    invalidateDevices: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.devices });
      queryClient.invalidateQueries({ queryKey: queryKeys.devicesDeleted });
    },
    invalidateApprovals: () => queryClient.invalidateQueries({ queryKey: ['approvals'] }),
    invalidateSchedules: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.schedules });
      queryClient.invalidateQueries({ queryKey: queryKeys.schedulesDeleted });
    },
    invalidateSites: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.sites });
      queryClient.invalidateQueries({ queryKey: queryKeys.sitesDeleted });
    },
    invalidateAuditLogs: () => {
      queryClient.invalidateQueries({ queryKey: ['auditLogs'] });
      queryClient.invalidateQueries({ queryKey: queryKeys.auditLogStats });
    },
    invalidateAll: () => queryClient.invalidateQueries(),
  };
}
