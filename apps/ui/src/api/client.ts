// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * API client for Hegemony
 */

import type {
  ApprovalDecisionRequest,
  ApprovalListItem,
  ApprovalNodeDefaultsResponse,
  ApprovalProviderResponse,
  FlowNotificationDefaultsResponse,
  ApprovalRequest,
  BinaryArtifactListResponse,
  DashboardStats,
  OrgHealth,
  PlatformHealth,
  Device,
  DeviceCreate,
  DeviceOverlayUpdate,
  DeviceListResponse,
  DeviceSearchParams,
  DeviceSelectionResponse,
  InventoryProviderSyncHistoryResponse,
  InventoryProviderSyncTriggerResponse,
  InventoryProviderConfigCreate,
  InventoryProviderConfigListResponse,
  InventoryProviderConfigRead,
  InventoryProviderConfigUpdate,
  InventoryProviderInventoryPurgeResponse,
  InventoryProviderInventorySummary,
  InventoryProviderInventorySummaryListResponse,
  InventoryProviderDiscoveryResponse,
  InventoryProviderTestResponse,
  InventoryProviderTypeInfo,
  InventoryProviderTypesResponse,
  InventoryObjectTypeManifest,
  InventoryObjectTypeCountsResponse,
  InventoryObjectTypesResponse,
  InventoryObjectRead,
  InventoryObjectListResponse,
  InventoryObjectListParams,
  InventoryReferencedBy,
  InventoryReferencingListResponse,
  InstalledPluginsResponse,
  ExtensionAdminListResponse,
  ExtensionAdminRead,
  ExtensionListResponse,
  SecretBackendCreate,
  SecretBackendInfo,
  DiscoveredSecretItem,
  DiscoveredSecretsResponse,
  StepSecretWritePolicyRead,
  StepSecretWritePolicyUpdate,
  SecretBackendItemsResponse,
  SecretBackendRead,
  SecretBackendTestResponse,
  SecretBackendTypeInfo,
  SecretBackendTypesResponse,
  StepHandlerTypeInfo,
  StepHandlerDocResponse,
  StepHandlerTypesResponse,
  StepTagKeySuggestion,
  StepTagSuggestionsResponse,
  SecretBackendUpdate,
  EnvironmentVariablesAdminResponse,
  PlatformConfigurationResponse,
  PlatformSettingProblem,
  PlatformSettingRead,
  PlatformSettingUpdate,
  MaintenanceJobsResponse,
  Variable,
  VariableCreate,
  VariableUpdate,
  SecretCreate,
  SecretRead,
  SecretUpdate,
  TfStateEventRead,
  TfStateRead,
  TfStateRollbackRequest,
  TfStateVersionRead,
  Site,
  SiteCreate,
  SiteTreeNode,
  Flow,
  FlowDetail,
  FlowCreate,
  FlowDeleteConflictDetail,
  FlowLaunchContract,
  FlowValidation,
  FlowYamlCheck,
  FlowYamlIssue,
  FlowVersioningInfo,
  AuditLogFilterOptions,
  Run,
  RunFilterOptions,
  RunListItem,
  RunDetail,
  RunSourceInfo,
  RunTree,
  RunWindowResponse,
  RunWindowUpdateRequest,
  RunEvent,
  CreateRunRequest,
  CreateRunResponse,
  Monitor,
  MonitorListResponse,
  MonitorSamplesResponse,
  Schedule,
  ScheduleCreate,
  ScheduleListItem,
  ScheduleTriggerResponse,
  ScheduleUpdate,
  WebhookDeliveryRead,
  WebhookEndpoint,
  WebhookEndpointCreate,
  WebhookEndpointListItem,
  WebhookEndpointUpdate,
  WebhookRotateSecretRequest,
  WebhookTestResponse,
  FlowAttachmentRead,
  FlowAttachmentDetail,
  FlowAttachmentCreate,
  FlowAttachmentUpdate,
  BulkAttachmentCreateRequest,
  BulkAttachmentCreateResponse,
  BulkResourceActionRequest,
  BulkResourceActionResponse,
  VariableContextResponse,
  TemplateValidateResponse,
  GitRepositoryRead,
  GitRepositoryCreate,
  GitRepositoryUpdate,
  RegistryCredential,
  RegistryCredentialCreate,
  RegistryCredentialUpdate,
  RegistryCredentialTestResult,
  TrustedCa,
  TrustedCaCreate,
  TrustedCaUpdate,
  SshHostKey,
  SshHostKeyAccept,
  SshHostKeyExemption,
  SshHostKeyExemptionCreate,
  SshHostKeyMode,
  SshHostKeyPin,
  SshHostKeyPolicy,
  SshHostKeyRefusal,
  GitTestConnectionResult,
  GitTreeResponse,
  GitFileResponse,
  FlowGitConfigUpdate,
  FlowSyncFromGitRequest,
  FlowSyncFromGitResponse,
  FlowPushToGitRequest,
  FlowPushToGitResponse,
  GitRepositorySyncRequest,
  GitRepositorySyncResponse,
  GitSyncHistoryListResponse,
  FlowCommitResponse,
  ConfigExchangeOperationListResponse,
  ConfigExchangeOperationRecord,
  ConfigExchangeOperationRequest,
  ConfigExchangeProjectionFilters,
  ConfigExchangeSchemaResponse,
  ConfigExchangeTransferFlowsResponse,
  ConfigExchangeTransferRequest,
  ConfigExchangeTransferResponse,
  ResourceFamiliesResponse,
  PermissionsListResponse,
  PermissionOverrideUpsertRequest,
  PermissionOverrideUpsertResponse,
  PermissionOverrideDeleteRequest,
  PermissionOverrideDeleteResponse,
  ActionsListResponse,
  ActionOverrideUpsertRequest,
  ActionOverrideUpsertResponse,
  ActionOverrideDeleteRequest,
  ActionOverrideDeleteResponse,
  ActionStepUpUpsertRequest,
  ActionStepUpResponse,
  PersonalAccessTokenCreateRequest,
  PersonalAccessTokenCreateResponse,
  PersonalAccessTokenListResponse,
  PersonalAccessTokenRevokeResponse,
  PlatformSyncOperationResponse,
  PlatformSyncProfileCreate,
  PlatformSyncProfileListItem,
  PlatformSyncProfileRead,
  PlatformSyncProfileUpdate,
  PlatformSyncRunListItem,
  PlatformSyncRunRead,
  WorkerInfo,
  OrganizationItem,
  OrganizationListResponse,
  OrganizationCreateRequest,
  OrganizationUpdateRequest,
  OrgMemberItem,
  OrgMemberListResponse,
  OrgMemberAddRequest,
  OrgMemberUpdateRequest,
  OrgAddableUserItem,
  OrgAddableUsersResponse,
  OrgIdpMappingItem,
  OrgIdpMappingListResponse,
  OrgIdpMappingCreateRequest,
  OrgIdpMappingUpdateRequest,
  CapabilityItem,
  CapabilitiesResponse,
  VersionInfo,
  AuditSinkRead,
  AuditSinkCreate,
  AuditSinkUpdate,
  AuditSinkTypeRead,
  AuditSinkTestResponse,
} from './contract';
import type { ProviderSchema } from '@/lib/secrets/types';
import { parseStepUpChallenge, requestStepUp } from '@/auth/stepUp';

export type { DeviceSearchParams, InventoryObjectListParams } from './contract';

const API_BASE = '/api';

/**
 * Every request of this client goes through here, because the constant below
 * takes the place of the global `fetch` in this module.
 *
 * A route that needs step-up authentication refuses a sign-in that is too old
 * (see auth/stepUp.ts). The user is then asked to sign in again, and the
 * request is repeated once with the new token, so the caller sees only the
 * final answer. If the user gives up, the refusal is returned as it came.
 */
async function fetchWithStepUp(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const response = await globalThis.fetch(input, init);
  const challenge = parseStepUpChallenge(response);
  // A stream body is spent by the first attempt and cannot be sent again.
  if (challenge === null || init?.body instanceof ReadableStream) return response;
  if (!(await requestStepUp(challenge))) return response;
  const headers = new Headers(init?.headers);
  const token = getAccessToken();
  if (token) headers.set('Authorization', `Bearer ${token}`);
  return globalThis.fetch(input, { ...init, headers });
}

const fetch = fetchWithStepUp;

/**
 * Module-level token storage.
 * Set by AuthProvider when token changes, read by API client.
 * This avoids race conditions with sessionStorage during token refresh.
 */
let currentAccessToken: string | null = null;

/**
 * Set the current access token.
 * Called by AuthProvider when the OIDC token changes.
 */
export function setAccessToken(token: string | null): void {
  currentAccessToken = token;
}

/**
 * Module-level active-organization id (multi-tenancy).
 *
 * Sent as the `X-Org-Id` header on every request so the API resolves the
 * caller's active organization. A global mirror is persisted in
 * localStorage so a full-page reload (how org switching is applied)
 * restores the header before AuthProvider remounts; AuthProvider owns the
 * durable per-user (sub-keyed) preference.
 */
const ACTIVE_ORG_STORAGE_KEY = 'hegemony.activeOrgId';

function readStoredActiveOrg(): string | null {
  try {
    return window.localStorage.getItem(ACTIVE_ORG_STORAGE_KEY);
  } catch {
    return null;
  }
}

let activeOrgId: string | null = readStoredActiveOrg();

/**
 * Set the active organization id sent via the `X-Org-Id` header.
 * Passing `null` clears it (the API then falls back to sole membership or
 * the platform-admin default).
 */
export function setActiveOrg(orgId: string | null): void {
  activeOrgId = orgId;
  try {
    if (orgId) {
      window.localStorage.setItem(ACTIVE_ORG_STORAGE_KEY, orgId);
    } else {
      window.localStorage.removeItem(ACTIVE_ORG_STORAGE_KEY);
    }
  } catch {
    // localStorage unavailable (private mode / SSR) — header still works
    // for the current session via the module variable.
  }
}

/**
 * Get the active organization id currently sent via `X-Org-Id`.
 */
export function getActiveOrg(): string | null {
  return activeOrgId;
}

/**
 * Get the current access token.
 * Returns the token set by AuthProvider, or falls back to sessionStorage.
 */
function getAccessToken(): string | null {
  // First, try the module-level token (set by AuthProvider)
  if (currentAccessToken) {
    return currentAccessToken;
  }
  // Fallback: Check sessionStorage for OIDC user
  // This handles edge cases where the API client is used before AuthProvider mounts
  try {
    const keys: string[] = [];
    for (let i = 0; i < sessionStorage.length; i++) {
      const key = sessionStorage.key(i);
      if (key?.startsWith('oidc.user:')) {
        keys.push(key);
      }
    }
    for (const key of keys) {
      const userData = sessionStorage.getItem(key);
      if (userData) {
        const user = JSON.parse(userData);
        return user.access_token ?? null;
      }
    }
  } catch {
    // Ignore errors (e.g., auth disabled)
  }
  return null;
}

/**
 * Create headers with optional Authorization.
 */
function createHeaders(contentType?: string): HeadersInit {
  const headers: HeadersInit = {};
  const token = getAccessToken();
  if (token) {
    headers['Authorization'] = `Bearer ${token}`;
  }
  if (activeOrgId) {
    headers['X-Org-Id'] = activeOrgId;
  }
  if (contentType) {
    headers['Content-Type'] = contentType;
  }
  return headers;
}

/**
 * Custom event name for 401 unauthorized responses.
 * AuthProvider listens for this to trigger login redirect.
 */
export const AUTH_UNAUTHORIZED_EVENT = 'auth:unauthorized';

function emitAuthUnauthorized(): void {
  console.warn('Received 401, dispatching auth:unauthorized event');
  window.dispatchEvent(new CustomEvent(AUTH_UNAUTHORIZED_EVENT));
}

function handleUnauthorizedResponse(response: Response): void {
  // A step-up refusal is not an expired session: the user gave up signing in
  // again, or it did not help. The caller shows the error; nothing redirects.
  if (response.status === 401 && parseStepUpChallenge(response) === null) {
    emitAuthUnauthorized();
  }
}

function formatApiErrorDetail(detail: unknown): string | null {
  if (typeof detail === 'string') {
    return detail;
  }

  if (Array.isArray(detail)) {
    const messages = detail
      .map((entry) => {
        if (typeof entry === 'string') {
          return entry;
        }
        if (!entry || typeof entry !== 'object') {
          return null;
        }

        const record = entry as Record<string, unknown>;
        const message =
          typeof record.msg === 'string'
            ? record.msg
            : typeof record.detail === 'string'
              ? record.detail
              : null;

        const location = Array.isArray(record.loc)
          ? record.loc
              .filter((part) => part !== 'body')
              .map((part) => String(part))
              .join(' → ')
          : '';

        if (!message) {
          try {
            return JSON.stringify(entry);
          } catch {
            return null;
          }
        }

        return location ? `${location}: ${message}` : message;
      })
      .filter((message): message is string => Boolean(message));

    return messages.length > 0 ? messages.join('; ') : null;
  }

  if (detail && typeof detail === 'object') {
    const record = detail as Record<string, unknown>;
    if ('detail' in record) {
      return formatApiErrorDetail(record.detail);
    }
    if (typeof record.message === 'string') {
      // A refusal that lists its reasons ({message, errors: [...]}, as a
      // flow commit does) shows them: the headline alone does not say what
      // to fix.
      const reasons = Array.isArray(record.errors)
        ? record.errors.filter((e): e is string => typeof e === 'string')
        : [];
      return reasons.length > 0 ? `${record.message}: ${reasons.join('; ')}` : record.message;
    }
    try {
      return JSON.stringify(detail);
    } catch {
      return null;
    }
  }

  return null;
}

class ApiError<TPayload = unknown> extends Error {
  status: number;
  payload: TPayload | null;
  /** The wait the answer's Retry-After header asked for, or null. */
  retryAfterSeconds: number | null;

  constructor(
    message: string,
    status: number,
    payload: TPayload | null,
    retryAfterSeconds: number | null = null,
  ) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.payload = payload;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object';
}

async function parseApiErrorPayload(
  response: Response,
): Promise<{ payload: unknown | null; rawText: string | null }> {
  const responseText = await response.text();
  if (!responseText) {
    return { payload: null, rawText: null };
  }

  try {
    return {
      payload: JSON.parse(responseText) as unknown,
      rawText: responseText,
    };
  } catch {
    return {
      payload: responseText,
      rawText: responseText,
    };
  }
}

function getApiErrorMessage(
  status: number,
  payload: unknown | null,
  rawText: string | null,
): string {
  const detail = formatApiErrorDetail(payload);
  if (detail) {
    return `API Error: ${status} - ${detail}`;
  }

  if (rawText) {
    return `API Error: ${status} - ${rawText}`;
  }

  return `API Error: ${status}`;
}

async function buildApiError(response: Response): Promise<ApiError> {
  const { payload, rawText } = await parseApiErrorPayload(response);
  return new ApiError(
    getApiErrorMessage(response.status, payload, rawText),
    response.status,
    payload,
    parseRetryAfter(response.headers.get('Retry-After')),
  );
}

/** Seconds a Retry-After value (seconds or an HTTP date) asks for, or null if unusable. */
function parseRetryAfter(value: string | null): number | null {
  const text = value?.trim();
  if (!text) return null;
  const seconds = /^\d+$/.test(text) ? Number(text) : (Date.parse(text) - Date.now()) / 1000;
  // A number too long to hold becomes Infinity: a long wait, not an unusable one.
  return Number.isNaN(seconds) ? null : Math.max(seconds, 0);
}

/** Milliseconds a rate-limited (HTTP 429) answer asked to wait; 0 when it asked for none. */
export function apiRateLimitWaitMs(error: unknown): number {
  if (!(error instanceof ApiError) || error.status !== 429) return 0;
  return (error.retryAfterSeconds ?? 0) * 1000;
}

async function handleResponse<T>(response: Response): Promise<T> {
  if (!response.ok) {
    // Handle 401 by dispatching event for AuthProvider to handle redirect
    handleUnauthorizedResponse(response);
    throw await buildApiError(response);
  }
  return response.json();
}

/** Status code of a thrown API error, or undefined for non-API errors. */
export function apiErrorStatus(error: unknown): number | undefined {
  return error instanceof ApiError ? error.status : undefined;
}

/** The API's own reason for a thrown API error (its `detail`), or null when it gave none. */
export function apiErrorDetail(error: unknown): string | null {
  return error instanceof ApiError ? formatApiErrorDetail(error.payload) : null;
}

async function ensureResponseOk(response: Response): Promise<void> {
  if (!response.ok) {
    handleUnauthorizedResponse(response);
    throw await buildApiError(response);
  }
}

function sanitizeDownloadFilename(filename: string, fallback = 'artifact'): string {
  const basename = (filename || fallback).replace(/\\/g, '/').split('/').pop() || fallback;
  const withoutUnsafeChars = Array.from(basename)
    .map((char) => {
      const code = char.charCodeAt(0);
      return code < 32 || code === 127 || char === '"' || char === '\\' || char === '/'
        ? '_'
        : char;
    })
    .join('');
  const cleaned = withoutUnsafeChars
    .replace(/[^\p{L}\p{N}\p{M}._ -]+/gu, '_')
    .trim()
    .replace(/^[. ]+|[. ]+$/g, '');
  return cleaned || fallback;
}

export function getFlowDeleteConflictDetail(error: unknown): FlowDeleteConflictDetail | null {
  if (!(error instanceof ApiError)) {
    return null;
  }

  const payload = error.payload;
  if (!isRecord(payload)) {
    return null;
  }

  const candidate = isRecord(payload.detail) ? payload.detail : payload;
  if (!isRecord(candidate) || candidate.code !== 'flow_delete_blocked_by_references') {
    return null;
  }

  return candidate as FlowDeleteConflictDetail;
}

// ============================================================
// Secrets API
// ============================================================

export async function listSecretBackends(): Promise<SecretBackendInfo[]> {
  const response = await fetch(`${API_BASE}/settings/secrets-backends`, {
    headers: createHeaders(),
  });
  return handleResponse<SecretBackendInfo[]>(response);
}

export async function fetchSecretBackendTypes(): Promise<SecretBackendTypeInfo[]> {
  const response = await fetch(`${API_BASE}/settings/secret-backend-types`, {
    headers: createHeaders(),
  });
  const payload = await handleResponse<SecretBackendTypesResponse>(response);
  return payload.items;
}

export async function fetchStepHandlerTypes(): Promise<StepHandlerTypeInfo[]> {
  const response = await fetch(`${API_BASE}/flows/step-handler-types`, {
    headers: createHeaders(),
  });
  const payload = await handleResponse<StepHandlerTypesResponse>(response);
  return payload.items;
}

export async function fetchStepTagKeys(): Promise<StepTagKeySuggestion[]> {
  const response = await fetch(`${API_BASE}/flows/step-tag-keys`, {
    headers: createHeaders(),
  });
  const payload = await handleResponse<StepTagSuggestionsResponse>(response);
  return payload.keys;
}

export async function fetchStepHandlerDoc(handlerId: string): Promise<StepHandlerDocResponse> {
  const response = await fetch(
    `${API_BASE}/flows/step-handler-types/${encodeURIComponent(handlerId)}/docs`,
    { headers: createHeaders() },
  );
  return handleResponse<StepHandlerDocResponse>(response);
}

export async function listDiscoveredSecrets(): Promise<DiscoveredSecretItem[]> {
  const response = await fetch(`${API_BASE}/secrets/discovered`, {
    headers: createHeaders(),
  });
  const payload = await handleResponse<DiscoveredSecretsResponse>(response);
  return payload.items;
}

export async function browseSecretBackend(
  backendId: string,
  path: string,
): Promise<SecretBackendItemsResponse> {
  const query = path ? `?path=${encodeURIComponent(path)}` : '';
  const response = await fetch(`${API_BASE}/settings/secrets-backends/${backendId}/items${query}`, {
    headers: createHeaders(),
  });
  return handleResponse<SecretBackendItemsResponse>(response);
}

export async function listSecretProviders(): Promise<ProviderSchema[]> {
  const response = await fetch(`${API_BASE}/secrets/providers`, {
    headers: createHeaders(),
  });
  return handleResponse<ProviderSchema[]>(response);
}

// ============================================================
// Settings - Environment variables (read-only discovery)
// ============================================================

export async function getEnvironmentVariables(): Promise<EnvironmentVariablesAdminResponse> {
  const response = await fetch(`${API_BASE}/settings/environment-variables`, {
    headers: createHeaders(),
  });
  return handleResponse<EnvironmentVariablesAdminResponse>(response);
}

// ============================================================
// Settings - Platform configuration (read-only, secrets masked)
// ============================================================

export async function getPlatformConfiguration(): Promise<PlatformConfigurationResponse> {
  const response = await fetch(`${API_BASE}/settings/platform-configuration`, {
    headers: createHeaders(),
  });
  return handleResponse<PlatformConfigurationResponse>(response);
}

/** Raise a refused value's reasons, setting by setting, as the error message. */
async function platformSettingResponse(response: Response): Promise<PlatformSettingRead> {
  if (response.status === 422) {
    let problems: PlatformSettingProblem['problems'] = {};
    try {
      problems = ((await response.clone().json()) as PlatformSettingProblem).problems ?? {};
    } catch {
      // Not the refusal body: fall through to the generic error below.
    }
    const reasons = Object.entries(problems).map(([key, reason]) => `${key}: ${reason}`);
    if (reasons.length > 0) {
      throw new Error(reasons.join('; '));
    }
  }
  return handleResponse<PlatformSettingRead>(response);
}

/** Store a value for an editable platform setting; it wins over the environment. */
export async function updatePlatformSetting(
  key: string,
  value: PlatformSettingUpdate['value'],
): Promise<PlatformSettingRead> {
  const response = await fetch(
    `${API_BASE}/settings/platform-configuration/${encodeURIComponent(key)}`,
    {
      method: 'PUT',
      headers: createHeaders('application/json'),
      body: JSON.stringify({ value }),
    },
  );
  return platformSettingResponse(response);
}

/** Remove a stored value: the environment variable or the default applies again. */
export async function resetPlatformSetting(key: string): Promise<PlatformSettingRead> {
  const response = await fetch(
    `${API_BASE}/settings/platform-configuration/${encodeURIComponent(key)}`,
    {
      method: 'DELETE',
      headers: createHeaders(),
    },
  );
  return platformSettingResponse(response);
}

/** Download every platform setting as a JSON file; secrets are never included. */
export async function downloadPlatformConfigurationExport(): Promise<void> {
  const response = await fetch(`${API_BASE}/settings/platform-configuration/export`, {
    headers: createHeaders(),
  });
  const stamp = new Date().toISOString().replace(/[-:]/g, '').replace(/\..*/, 'Z');
  await saveResponseAsFile(response, `hegemony-platform-configuration-${stamp}.json`);
}

// ============================================================
// Settings - Maintenance jobs (read-only health)
// ============================================================

export async function listMaintenanceJobs(): Promise<MaintenanceJobsResponse> {
  const response = await fetch(`${API_BASE}/settings/maintenance/jobs`, {
    headers: createHeaders(),
  });
  return handleResponse<MaintenanceJobsResponse>(response);
}

// ============================================================
// Configuration Exchange API
// ============================================================

export async function getConfigExchangeSchema(): Promise<string> {
  const response = await fetch(`${API_BASE}/config-exchange/schema`, {
    headers: createHeaders(),
  });
  const data = await handleResponse<ConfigExchangeSchemaResponse>(response);
  return data.schema;
}

export async function listConfigExchangeResourceFamilies(): Promise<ResourceFamiliesResponse> {
  const response = await fetch(`${API_BASE}/config-exchange/resource-families`, {
    headers: createHeaders(),
  });
  return handleResponse<ResourceFamiliesResponse>(response);
}

export async function dispatchConfigExchangeOperation(
  request: ConfigExchangeOperationRequest,
): Promise<Response> {
  const response = await fetch(`${API_BASE}/config-exchange/operations`, {
    method: 'POST',
    headers: {
      ...createHeaders('application/json'),
      'X-Correlation-ID': crypto.randomUUID(),
    },
    body: JSON.stringify(request),
  });
  handleUnauthorizedResponse(response);
  if (!response.ok) {
    throw await buildApiError(response);
  }
  return response;
}

export async function getConfigExchangeOperation(
  correlationId: string,
): Promise<ConfigExchangeOperationRecord> {
  const response = await fetch(`${API_BASE}/config-exchange/operations/${correlationId}`, {
    headers: createHeaders(),
  });
  return handleResponse<ConfigExchangeOperationRecord>(response);
}

export async function listConfigExchangeProjection(
  filters: ConfigExchangeProjectionFilters = {},
): Promise<ConfigExchangeOperationListResponse> {
  const params = new URLSearchParams();
  if (filters.operation) params.set('operation', filters.operation);
  if (filters.transport) params.set('transport', filters.transport);
  if (filters.layout) params.set('layout', filters.layout);
  if (filters.scope) params.set('scope', filters.scope);
  if (filters.status) params.set('status', filters.status);
  if (filters.trigger_source) params.set('trigger_source', filters.trigger_source);
  if (filters.actor) params.set('actor', filters.actor);
  if (filters.profile_id) params.set('profile_id', filters.profile_id);
  if (filters.flow_id) params.set('flow_id', filters.flow_id);
  if (filters.git_repo_id) params.set('git_repo_id', filters.git_repo_id);
  if (filters.correlation_id) params.set('correlation_id', filters.correlation_id);
  if (filters.native_record_kind) params.set('native_record_kind', filters.native_record_kind);
  if (filters.started_at_from) params.set('started_at_from', filters.started_at_from);
  if (filters.started_at_to) params.set('started_at_to', filters.started_at_to);
  if (filters.cursor) params.set('cursor', filters.cursor);
  if (filters.limit != null) params.set('limit', String(filters.limit));

  const query = params.toString();
  const response = await fetch(
    `${API_BASE}/config-exchange/projection${query ? `?${query}` : ''}`,
    {
      headers: createHeaders(),
    },
  );
  return handleResponse<ConfigExchangeOperationListResponse>(response);
}

export async function listConfigExchangeTransferFlows(
  organization: string,
): Promise<ConfigExchangeTransferFlowsResponse> {
  const params = new URLSearchParams({ organization });
  const response = await fetch(`${API_BASE}/config-exchange/transfer/flows?${params}`, {
    headers: createHeaders(),
  });
  return handleResponse<ConfigExchangeTransferFlowsResponse>(response);
}

export async function buildConfigExchangeTransferBundle(
  request: ConfigExchangeTransferRequest,
): Promise<ConfigExchangeTransferResponse> {
  const response = await fetch(`${API_BASE}/config-exchange/transfer/bundle`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request),
  });
  return handleResponse<ConfigExchangeTransferResponse>(response);
}

// ============================================================
// Settings - Platform Sync (export to Git)
// ============================================================

export async function listPlatformSyncProfiles(): Promise<PlatformSyncProfileListItem[]> {
  const response = await fetch(`${API_BASE}/platform-sync/profiles`, {
    headers: createHeaders(),
  });
  return handleResponse<PlatformSyncProfileListItem[]>(response);
}

export async function createPlatformSyncProfile(
  payload: PlatformSyncProfileCreate,
): Promise<PlatformSyncProfileRead> {
  const response = await fetch(`${API_BASE}/platform-sync/profiles`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<PlatformSyncProfileRead>(response);
}

export async function getPlatformSyncProfile(profileId: string): Promise<PlatformSyncProfileRead> {
  const response = await fetch(`${API_BASE}/platform-sync/profiles/${profileId}`, {
    headers: createHeaders(),
  });
  return handleResponse<PlatformSyncProfileRead>(response);
}

export async function updatePlatformSyncProfile(
  profileId: string,
  payload: PlatformSyncProfileUpdate,
): Promise<PlatformSyncProfileRead> {
  const response = await fetch(`${API_BASE}/platform-sync/profiles/${profileId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<PlatformSyncProfileRead>(response);
}

export async function deletePlatformSyncProfile(profileId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/platform-sync/profiles/${profileId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    handleUnauthorizedResponse(response);
    throw await buildApiError(response);
  }
}

export async function listPlatformSyncProfileRuns(
  profileId: string,
  limit = 25,
  offset = 0,
): Promise<PlatformSyncRunListItem[]> {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  const response = await fetch(`${API_BASE}/platform-sync/profiles/${profileId}/runs?${params}`, {
    headers: createHeaders(),
  });
  return handleResponse<PlatformSyncRunListItem[]>(response);
}

export async function getPlatformSyncRun(runId: string): Promise<PlatformSyncRunRead> {
  const response = await fetch(`${API_BASE}/platform-sync/runs/${runId}`, {
    headers: createHeaders(),
  });
  return handleResponse<PlatformSyncRunRead>(response);
}

export async function exportPlatformSyncProfile(
  profileId: string,
): Promise<PlatformSyncOperationResponse> {
  const response = await fetch(`${API_BASE}/platform-sync/profiles/${profileId}/export`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify({}),
  });
  return handleResponse<PlatformSyncOperationResponse>(response);
}

// ============================================================
// Settings - Secret Backends Management API
// ============================================================

export async function getSecretBackend(backendId: string): Promise<SecretBackendRead> {
  const response = await fetch(`${API_BASE}/settings/secrets-backends/${backendId}`, {
    headers: createHeaders(),
  });
  return handleResponse<SecretBackendRead>(response);
}

export async function createSecretBackend(
  backend: SecretBackendCreate,
): Promise<SecretBackendRead> {
  const response = await fetch(`${API_BASE}/settings/secrets-backends`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(backend),
  });
  return handleResponse<SecretBackendRead>(response);
}

export async function updateSecretBackend(
  backendId: string,
  backend: SecretBackendUpdate,
): Promise<SecretBackendRead> {
  const response = await fetch(`${API_BASE}/settings/secrets-backends/${backendId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(backend),
  });
  return handleResponse<SecretBackendRead>(response);
}

export async function deleteSecretBackend(backendId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/settings/secrets-backends/${backendId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function testSecretBackend(backendId: string): Promise<SecretBackendTestResponse> {
  const response = await fetch(`${API_BASE}/settings/secrets-backends/${backendId}/test`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<SecretBackendTestResponse>(response);
}

export async function listSecrets(): Promise<SecretRead[]> {
  const response = await fetch(`${API_BASE}/secrets`, {
    headers: createHeaders(),
  });
  return handleResponse<SecretRead[]>(response);
}

export async function getSecret(secretId: string): Promise<SecretRead> {
  const response = await fetch(`${API_BASE}/secrets/${secretId}`, {
    headers: createHeaders(),
  });
  return handleResponse<SecretRead>(response);
}

export async function createSecret(secret: SecretCreate): Promise<SecretRead> {
  const response = await fetch(`${API_BASE}/secrets`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(secret),
  });
  return handleResponse<SecretRead>(response);
}

/** Whether steps of the active organization may write secrets, and under which paths. */
export async function getStepSecretWritePolicy(): Promise<StepSecretWritePolicyRead> {
  const response = await fetch(`${API_BASE}/secrets/step-writes`, {
    headers: createHeaders(),
  });
  return handleResponse<StepSecretWritePolicyRead>(response);
}

/** Switch secret writes by steps on or off and set the prefixes they may use (org admins). */
export async function updateStepSecretWritePolicy(
  policy: StepSecretWritePolicyUpdate,
): Promise<StepSecretWritePolicyRead> {
  const response = await fetch(`${API_BASE}/secrets/step-writes`, {
    method: 'PUT',
    headers: createHeaders('application/json'),
    body: JSON.stringify(policy),
  });
  return handleResponse<StepSecretWritePolicyRead>(response);
}

export async function updateSecret(secretId: string, secret: SecretUpdate): Promise<SecretRead> {
  const response = await fetch(`${API_BASE}/secrets/${secretId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(secret),
  });
  return handleResponse<SecretRead>(response);
}

export async function deleteSecret(secretId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/secrets/${secretId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

// ============================================================
// Variables API
// ============================================================

export async function listVariables(deletedOnly: boolean = false): Promise<Variable[]> {
  const params = new URLSearchParams();
  if (deletedOnly) params.append('deleted_only', 'true');
  const url = `${API_BASE}/variables${params.toString() ? `?${params}` : ''}`;
  const response = await fetch(url, {
    headers: createHeaders(),
  });
  return handleResponse<Variable[]>(response);
}

export async function getVariable(variableId: string): Promise<Variable> {
  const response = await fetch(`${API_BASE}/variables/${variableId}`, {
    headers: createHeaders(),
  });
  return handleResponse<Variable>(response);
}

export async function createVariable(variable: VariableCreate): Promise<Variable> {
  const response = await fetch(`${API_BASE}/variables`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(variable),
  });
  return handleResponse<Variable>(response);
}

export async function updateVariable(
  variableId: string,
  variable: VariableUpdate,
): Promise<Variable> {
  const response = await fetch(`${API_BASE}/variables/${variableId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(variable),
  });
  return handleResponse<Variable>(response);
}

export async function deleteVariable(variableId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/variables/${variableId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function restoreVariable(variableId: string): Promise<Variable> {
  const response = await fetch(`${API_BASE}/variables/${variableId}/restore`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<Variable>(response);
}

export async function permanentDeleteVariable(variableId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/variables/${variableId}/permanent`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

// Note: Secret duplication is not supported because values are not copied from the backend.
// Create a new secret and set its value explicitly.

// ============================================================
// Variable Contexts API
// ============================================================

export async function listVariableContexts(
  flowId?: string,
  context?:
    | 'flow'
    | 'notification'
    | 'notification_template'
    | 'approval_template'
    | 'notification_step'
    | 'destination_message'
    | 'config'
    | 'device',
  nodeId?: string,
  definitionOverride?: Record<string, unknown>,
): Promise<VariableContextResponse> {
  // When an in-memory definition is provided, use POST so the server can resolve
  // step outputs from the unsaved graph the user is currently editing.
  if (definitionOverride) {
    const response = await fetch(`${API_BASE}/variable-contexts`, {
      method: 'POST',
      headers: createHeaders('application/json'),
      body: JSON.stringify({
        flow_id: flowId,
        context,
        node_id: nodeId,
        definition_json: definitionOverride,
      }),
    });
    return handleResponse<VariableContextResponse>(response);
  }
  const params = new URLSearchParams();
  if (flowId) params.append('flow_id', flowId);
  if (context) params.append('context', context);
  if (nodeId) params.append('node_id', nodeId);
  const url = `${API_BASE}/variable-contexts${params.toString() ? `?${params}` : ''}`;
  const response = await fetch(url, {
    headers: createHeaders(),
  });
  return handleResponse<VariableContextResponse>(response);
}

export async function validateTemplate(
  template: string,
  flowId?: string,
): Promise<TemplateValidateResponse> {
  const response = await fetch(`${API_BASE}/variable-contexts/validate`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify({ template, flow_id: flowId }),
  });
  return handleResponse<TemplateValidateResponse>(response);
}

// ============================================================
// Sites API
// ============================================================

export async function listSites(
  parentId?: string,
  includeChildren?: boolean,
  deletedOnly?: boolean,
): Promise<Site[]> {
  const params = new URLSearchParams();
  if (parentId) params.set('parent_id', parentId);
  if (includeChildren) params.set('include_children', 'true');
  if (deletedOnly) params.set('deleted_only', 'true');
  const query = params.toString();
  const response = await fetch(`${API_BASE}/sites${query ? `?${query}` : ''}`, {
    headers: createHeaders(),
  });
  return handleResponse<Site[]>(response);
}

export async function getSiteTree(): Promise<SiteTreeNode[]> {
  const response = await fetch(`${API_BASE}/sites/tree`, {
    headers: createHeaders(),
  });
  return handleResponse<SiteTreeNode[]>(response);
}

export async function getSite(siteId: string): Promise<Site> {
  const response = await fetch(`${API_BASE}/sites/${siteId}`, {
    headers: createHeaders(),
  });
  return handleResponse<Site>(response);
}

export async function listWorkers(includeStale = true): Promise<WorkerInfo[]> {
  const params = new URLSearchParams();
  if (!includeStale) params.set('include_stale', 'false');
  const query = params.toString();
  const response = await fetch(`${API_BASE}/workers${query ? `?${query}` : ''}`, {
    headers: createHeaders(),
  });
  return handleResponse<WorkerInfo[]>(response);
}

export async function createSite(site: SiteCreate): Promise<Site> {
  const response = await fetch(`${API_BASE}/sites`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(site),
  });
  return handleResponse<Site>(response);
}

export async function updateSite(siteId: string, site: Partial<SiteCreate>): Promise<Site> {
  const response = await fetch(`${API_BASE}/sites/${siteId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(site),
  });
  return handleResponse<Site>(response);
}

export async function deleteSite(siteId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/sites/${siteId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function bulkDeleteSites(siteIds: string[]): Promise<BulkResourceActionResponse> {
  const payload: BulkResourceActionRequest = { ids: siteIds };
  const response = await fetch(`${API_BASE}/sites/bulk/delete`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<BulkResourceActionResponse>(response);
}

export async function restoreSite(siteId: string): Promise<Site> {
  const response = await fetch(`${API_BASE}/sites/${siteId}/restore`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<Site>(response);
}

export async function bulkRestoreSites(siteIds: string[]): Promise<BulkResourceActionResponse> {
  const payload: BulkResourceActionRequest = { ids: siteIds };
  const response = await fetch(`${API_BASE}/sites/bulk/restore`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<BulkResourceActionResponse>(response);
}

export async function permanentDeleteSite(siteId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/sites/${siteId}/permanent`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function bulkPermanentDeleteSites(
  siteIds: string[],
): Promise<BulkResourceActionResponse> {
  const payload: BulkResourceActionRequest = { ids: siteIds };
  const response = await fetch(`${API_BASE}/sites/bulk/permanent`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<BulkResourceActionResponse>(response);
}

export async function duplicateSite(siteId: string): Promise<Site> {
  const response = await fetch(`${API_BASE}/sites/${siteId}/duplicate`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<Site>(response);
}

// ============================================================
// Devices API
// ============================================================

function appendDeviceSearchParams(params: URLSearchParams, options: DeviceSearchParams): void {
  if (options.page != null) params.set('page', String(options.page));
  if (options.per_page != null) params.set('per_page', String(options.per_page));
  if (options.include_deleted) params.set('include_deleted', 'true');
  if (options.q) params.set('q', options.q);
  if (options.site_id) params.set('site_id', options.site_id);
  if (options.include_site_descendants) params.set('include_site_descendants', 'true');
  if (options.provider_id) params.set('provider_id', options.provider_id);
  if (options.platform) params.set('platform', options.platform);
  if (options.vendor) params.set('vendor', options.vendor);
  if (options.sort_by) params.set('sort_by', options.sort_by);
  if (options.sort_dir) params.set('sort_dir', options.sort_dir);
  if (options.limit != null) params.set('limit', String(options.limit));
  for (const [key, value] of Object.entries(options.tags ?? {})) {
    const tagKey = key.trim();
    const tagValue = String(value).trim();
    if (tagKey && tagValue) {
      params.set(`tags[${tagKey}]`, tagValue);
    }
  }
}

export async function searchDevices(options: DeviceSearchParams = {}): Promise<DeviceListResponse> {
  const params = new URLSearchParams();
  appendDeviceSearchParams(params, options);
  const query = params.toString();
  const response = await fetch(`${API_BASE}/devices/search${query ? `?${query}` : ''}`, {
    headers: createHeaders(),
  });
  return handleResponse<DeviceListResponse>(response);
}

export async function selectMatchingDeviceIds(
  options: DeviceSearchParams = {},
): Promise<DeviceSelectionResponse> {
  const params = new URLSearchParams();
  appendDeviceSearchParams(params, options);
  const query = params.toString();
  const response = await fetch(`${API_BASE}/devices/search/ids${query ? `?${query}` : ''}`, {
    headers: createHeaders(),
  });
  return handleResponse<DeviceSelectionResponse>(response);
}

export async function listDevices(includeDeleted: boolean = false): Promise<Device[]> {
  const params = new URLSearchParams();
  if (includeDeleted) params.append('include_deleted', 'true');
  const url = `${API_BASE}/devices${params.toString() ? `?${params}` : ''}`;
  const response = await fetch(url, {
    headers: createHeaders(),
  });
  return handleResponse<Device[]>(response);
}

export async function getDevice(deviceId: string): Promise<Device> {
  const response = await fetch(`${API_BASE}/devices/${deviceId}`, {
    headers: createHeaders(),
  });
  return handleResponse<Device>(response);
}

export async function createDevice(device: DeviceCreate): Promise<Device> {
  const response = await fetch(`${API_BASE}/devices`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(device),
  });
  return handleResponse<Device>(response);
}

export async function updateDevice(
  deviceId: string,
  device: Partial<DeviceCreate>,
): Promise<Device> {
  const response = await fetch(`${API_BASE}/devices/${deviceId}`, {
    method: 'PUT',
    headers: createHeaders('application/json'),
    body: JSON.stringify(device),
  });
  return handleResponse<Device>(response);
}

/**
 * Set or clear the operator-owned overlay beside a device's provider data:
 * the local tags and the maintenance-state override. The one write a
 * provider-sourced device accepts; `null` clears a field.
 */
export async function updateDeviceOverlay(
  deviceId: string,
  overlay: DeviceOverlayUpdate,
): Promise<Device> {
  const response = await fetch(`${API_BASE}/devices/${deviceId}/overlay`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(overlay),
  });
  return handleResponse<Device>(response);
}

export async function deleteDevice(deviceId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/devices/${deviceId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function bulkDeleteDevices(deviceIds: string[]): Promise<BulkResourceActionResponse> {
  const payload: BulkResourceActionRequest = { ids: deviceIds };
  const response = await fetch(`${API_BASE}/devices/bulk/delete`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<BulkResourceActionResponse>(response);
}

export async function restoreDevice(deviceId: string): Promise<Device> {
  const response = await fetch(`${API_BASE}/devices/${deviceId}/restore`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<Device>(response);
}

export async function bulkRestoreDevices(deviceIds: string[]): Promise<BulkResourceActionResponse> {
  const payload: BulkResourceActionRequest = { ids: deviceIds };
  const response = await fetch(`${API_BASE}/devices/bulk/restore`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<BulkResourceActionResponse>(response);
}

export async function permanentDeleteDevice(deviceId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/devices/${deviceId}/permanent`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function bulkPermanentDeleteDevices(
  deviceIds: string[],
): Promise<BulkResourceActionResponse> {
  const payload: BulkResourceActionRequest = { ids: deviceIds };
  const response = await fetch(`${API_BASE}/devices/bulk/permanent`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<BulkResourceActionResponse>(response);
}

// ============================================================
// Inventory Providers API
// ============================================================

export async function listInventoryProviderTypes(): Promise<InventoryProviderTypeInfo[]> {
  const response = await fetch(`${API_BASE}/inventory/provider-types`, {
    headers: createHeaders(),
  });
  const payload = await handleResponse<InventoryProviderTypesResponse>(response);
  return payload.items;
}

export async function getInstalledPlugins(): Promise<InstalledPluginsResponse> {
  const response = await fetch(`${API_BASE}/settings/plugins`, {
    headers: createHeaders(),
  });
  return handleResponse<InstalledPluginsResponse>(response);
}

/** The extensions enabled on this platform, with their pages and menu entries. */
export async function listEnabledExtensions(): Promise<ExtensionListResponse> {
  const response = await fetch(`${API_BASE}/extensions`, {
    headers: createHeaders(),
  });
  return handleResponse<ExtensionListResponse>(response);
}

/** Every installed extension with its switch; refused ones carry the reason. */
export async function listInstalledExtensions(): Promise<ExtensionAdminListResponse> {
  const response = await fetch(`${API_BASE}/settings/extensions`, {
    headers: createHeaders(),
  });
  return handleResponse<ExtensionAdminListResponse>(response);
}

/** Enable or disable an installed extension, platform-wide. */
export async function setExtensionEnabled(
  extensionId: string,
  enabled: boolean,
): Promise<ExtensionAdminRead> {
  const response = await fetch(
    `${API_BASE}/settings/extensions/${encodeURIComponent(extensionId)}`,
    {
      method: 'PUT',
      headers: createHeaders('application/json'),
      body: JSON.stringify({ enabled }),
    },
  );
  return handleResponse<ExtensionAdminRead>(response);
}

/**
 * Call one of an extension's own routes for a page the web app draws.
 *
 * `path` is the route with its placeholders already filled (each value
 * URL-encoded). The response may be empty (a 204 after a delete), which
 * resolves to null.
 */
export async function extensionRequest(
  method: string,
  path: string,
  options: { query?: Record<string, string>; body?: unknown } = {},
): Promise<unknown> {
  if (!path.startsWith('/') || path.startsWith('//')) {
    throw new Error(`Not an API path: ${path}`);
  }
  const query = new URLSearchParams(options.query ?? {}).toString();
  const response = await fetch(`${API_BASE}${path}${query ? `?${query}` : ''}`, {
    method,
    headers: createHeaders(options.body === undefined ? undefined : 'application/json'),
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
  });
  await ensureResponseOk(response);
  const text = await response.text();
  return text ? (JSON.parse(text) as unknown) : null;
}

/**
 * The file name a Content-Disposition header gives, or null. Both forms match
 * only a whole parameter name, at the header's start or after a `;`, and in
 * any case, so a parameter such as `x-filename` is never taken for it.
 */
function contentDispositionFilename(header: string | null): string | null {
  if (!header) return null;
  const encoded = /(?:^|;)\s*filename\*\s*=\s*UTF-8''([^;]+)/i.exec(header);
  if (encoded) {
    try {
      return decodeURIComponent(encoded[1].trim());
    } catch {
      // Fall through to the plain form.
    }
  }
  const plain = /(?:^|;)\s*filename\s*=\s*"?([^";]+)"?/i.exec(header);
  return plain ? plain[1].trim() : null;
}

/**
 * Save what one of an extension's own GET routes answers as a file, named as
 * its Content-Disposition header says (else after the path's last segment).
 */
export async function extensionDownload(
  path: string,
  options: { query?: Record<string, string> } = {},
): Promise<void> {
  if (!path.startsWith('/') || path.startsWith('//')) {
    throw new Error(`Not an API path: ${path}`);
  }
  const query = new URLSearchParams(options.query ?? {}).toString();
  const response = await fetch(`${API_BASE}${path}${query ? `?${query}` : ''}`, {
    headers: createHeaders(),
  });
  await ensureResponseOk(response);
  const segment = path.split('/').pop() || 'download';
  let fallback = segment;
  try {
    fallback = decodeURIComponent(segment);
  } catch {
    // A malformed escape: keep the segment as it is.
  }
  await saveResponseAsFile(
    response,
    contentDispositionFilename(response.headers.get('Content-Disposition')) ?? fallback,
  );
}

/**
 * Send a file as the request body to one of an extension's own routes,
 * reporting the upload's progress. Resolves to the parsed answer (null when
 * empty).
 */
export function extensionUpload(
  method: string,
  path: string,
  file: File,
  options: {
    query?: Record<string, string>;
    onProgress?: (loaded: number, total: number) => void;
  } = {},
): Promise<unknown> {
  if (!path.startsWith('/') || path.startsWith('//')) {
    return Promise.reject(new Error(`Not an API path: ${path}`));
  }
  const query = new URLSearchParams(options.query ?? {}).toString();
  return sendWithProgress(
    method,
    `${API_BASE}${path}${query ? `?${query}` : ''}`,
    file,
    createHeaders(file.type || 'application/octet-stream'),
    { onProgress: options.onProgress },
  );
}

/** What an upload reports while it runs, and how it is stopped. */
export interface UploadProgressOptions {
  /** Bytes sent so far and in all, as the browser reports them. */
  onProgress?: (loaded: number, total: number) => void;
  /** Aborting it stops the upload; the promise rejects with an AbortError. */
  signal?: AbortSignal;
}

/**
 * Send *body* with XMLHttpRequest, which (unlike fetch) reports upload
 * progress. Resolves to the parsed answer (null when empty) and rejects with
 * the shared ApiError, so callers handle errors as for any other call.
 */
function sendWithProgress(
  method: string,
  url: string,
  body: XMLHttpRequestBodyInit,
  headers: HeadersInit,
  { onProgress, signal }: UploadProgressOptions = {},
): Promise<unknown> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException('The upload was cancelled', 'AbortError'));
      return;
    }
    const xhr = new XMLHttpRequest();
    xhr.open(method, url);
    for (const [key, value] of Object.entries(headers as Record<string, string>)) {
      xhr.setRequestHeader(key, value);
    }
    if (onProgress) {
      xhr.upload.onprogress = (event) => {
        if (event.lengthComputable) onProgress(event.loaded, event.total);
      };
    }
    const abort = () => xhr.abort();
    signal?.addEventListener('abort', abort, { once: true });
    xhr.onloadend = () => signal?.removeEventListener('abort', abort);
    xhr.onabort = () => reject(new DOMException('The upload was cancelled', 'AbortError'));
    xhr.onerror = () => reject(new Error('The upload failed: the connection was lost'));
    xhr.onload = () => {
      let payload: unknown = null;
      try {
        payload = xhr.responseText ? (JSON.parse(xhr.responseText) as unknown) : null;
      } catch {
        payload = xhr.responseText;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(payload);
        return;
      }
      if (xhr.status === 401) emitAuthUnauthorized();
      reject(
        new ApiError(
          getApiErrorMessage(xhr.status, payload, xhr.responseText || null),
          xhr.status,
          payload,
          parseRetryAfter(xhr.getResponseHeader('Retry-After')),
        ),
      );
    };
    xhr.send(body);
  });
}

export async function listInventoryObjectTypes(
  providerId?: string,
  providerType?: string,
): Promise<InventoryObjectTypeManifest[]> {
  const params = new URLSearchParams();
  if (providerId) params.set('provider_id', providerId);
  if (providerType) params.set('provider_type', providerType);
  const search = params.toString();
  const query = search ? `?${search}` : '';
  const response = await fetch(`${API_BASE}/inventory/object-types${query}`, {
    headers: createHeaders(),
  });
  const payload = await handleResponse<InventoryObjectTypesResponse>(response);
  return payload.items;
}

export async function getInventoryObjectTypeCounts(
  includeStale = false,
  providerId?: string,
): Promise<Record<string, number>> {
  const params = new URLSearchParams();
  if (includeStale) params.set('include_stale', 'true');
  if (providerId) params.set('provider_id', providerId);
  const qs = params.toString();
  const query = qs ? `?${qs}` : '';
  const response = await fetch(`${API_BASE}/inventory/object-types/counts${query}`, {
    headers: createHeaders(),
  });
  const payload = await handleResponse<InventoryObjectTypeCountsResponse>(response);
  return payload.counts ?? {};
}

export async function listInventoryObjects(
  objectType: string,
  options: InventoryObjectListParams = {},
): Promise<InventoryObjectListResponse> {
  const params = new URLSearchParams();
  if (options.page != null) params.set('page', String(options.page));
  if (options.per_page != null) params.set('per_page', String(options.per_page));
  if (options.include_stale) {
    params.set('include_stale', 'true');
  }
  if (options.q) params.set('q', options.q);
  if (options.sort_by) params.set('sort_by', options.sort_by);
  if (options.sort_dir) params.set('sort_dir', options.sort_dir);
  for (const id of options.provider_id ?? []) {
    const trimmed = id.trim();
    if (trimmed) params.append('provider_id', trimmed);
  }
  for (const [key, value] of Object.entries(options.filters ?? {})) {
    const field = key.trim();
    const trimmed = value.trim();
    if (field && trimmed) params.set(`filter_${field}`, trimmed);
  }
  const url = `${API_BASE}/inventory/objects/${encodeURIComponent(objectType)}${
    params.toString() ? `?${params}` : ''
  }`;
  const response = await fetch(url, { headers: createHeaders() });
  return handleResponse<InventoryObjectListResponse>(response);
}

export async function getInventoryObject(
  objectType: string,
  objectId: string,
): Promise<InventoryObjectRead> {
  const response = await fetch(
    `${API_BASE}/inventory/objects/${encodeURIComponent(objectType)}/${encodeURIComponent(objectId)}`,
    { headers: createHeaders() },
  );
  return handleResponse<InventoryObjectRead>(response);
}

/** What points at one inventory object, counted by source type and relationship. */
export async function getInventoryObjectReferencedBy(
  objectType: string,
  objectId: string,
): Promise<InventoryReferencedBy> {
  const response = await fetch(
    `${API_BASE}/inventory/objects/${encodeURIComponent(objectType)}/${encodeURIComponent(
      objectId,
    )}/referenced-by`,
    { headers: createHeaders() },
  );
  return handleResponse<InventoryReferencedBy>(response);
}

/** One page of the `sourceObjectType` objects pointing at one inventory object. */
export async function listInventoryObjectReferencedBy(
  objectType: string,
  objectId: string,
  sourceObjectType: string,
  options: { rel?: string; page?: number; per_page?: number } = {},
): Promise<InventoryReferencingListResponse> {
  const params = new URLSearchParams();
  if (options.rel) params.set('rel', options.rel);
  if (options.page != null) params.set('page', String(options.page));
  if (options.per_page != null) params.set('per_page', String(options.per_page));
  const response = await fetch(
    `${API_BASE}/inventory/objects/${encodeURIComponent(objectType)}/${encodeURIComponent(
      objectId,
    )}/referenced-by/${encodeURIComponent(sourceObjectType)}${
      params.toString() ? `?${params}` : ''
    }`,
    { headers: createHeaders() },
  );
  return handleResponse<InventoryReferencingListResponse>(response);
}

/**
 * The object a relationship points at, by its exact provider identity, or null
 * when the store holds no such row.
 *
 * The list route's `filter_external_id` is a substring match, so NetBox id 7 also
 * finds 17, 70 and 107 -- and whichever sorts first by name would win. A 404 here
 * is the ordinary "not synced" answer rather than a failure, hence null.
 */
export async function resolveInventoryObject(
  objectType: string,
  providerId: string,
  externalId: string,
): Promise<InventoryObjectRead | null> {
  const params = new URLSearchParams({
    provider_id: providerId,
    external_id: externalId,
  });
  const response = await fetch(
    `${API_BASE}/inventory/objects/${encodeURIComponent(objectType)}/resolve?${params.toString()}`,
    { headers: createHeaders() },
  );
  if (response.status === 404) {
    return null;
  }
  return handleResponse<InventoryObjectRead>(response);
}

export async function listInventoryProviders(
  includeDeleted: boolean = false,
): Promise<InventoryProviderConfigRead[]> {
  const params = new URLSearchParams();
  if (includeDeleted) {
    params.set('include_deleted', 'true');
  }
  const url = `${API_BASE}/inventory/providers${params.toString() ? `?${params}` : ''}`;
  const response = await fetch(url, {
    headers: createHeaders(),
  });
  const payload = await handleResponse<InventoryProviderConfigListResponse>(response);
  return payload.items;
}

export async function listInventoryProviderInventorySummaries(): Promise<
  InventoryProviderInventorySummary[]
> {
  const response = await fetch(`${API_BASE}/inventory/provider-inventory`, {
    headers: createHeaders(),
  });
  const payload = await handleResponse<InventoryProviderInventorySummaryListResponse>(response);
  return payload.items;
}

export async function getInventoryProvider(
  providerId: string,
): Promise<InventoryProviderConfigRead> {
  const response = await fetch(`${API_BASE}/inventory/providers/${providerId}`, {
    headers: createHeaders(),
  });
  return handleResponse<InventoryProviderConfigRead>(response);
}

export async function createInventoryProvider(
  payload: InventoryProviderConfigCreate,
): Promise<InventoryProviderConfigRead> {
  const response = await fetch(`${API_BASE}/inventory/providers`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<InventoryProviderConfigRead>(response);
}

export async function updateInventoryProvider(
  providerId: string,
  payload: InventoryProviderConfigUpdate,
): Promise<InventoryProviderConfigRead> {
  const response = await fetch(`${API_BASE}/inventory/providers/${providerId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<InventoryProviderConfigRead>(response);
}

export async function deleteInventoryProvider(providerId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/inventory/providers/${providerId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    handleUnauthorizedResponse(response);
    throw await buildApiError(response);
  }
}

export async function restoreInventoryProvider(
  providerId: string,
): Promise<InventoryProviderConfigRead> {
  const encodedProviderId = encodeURIComponent(providerId);
  const response = await fetch(`${API_BASE}/inventory/providers/${encodedProviderId}/restore`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<InventoryProviderConfigRead>(response);
}

export async function permanentDeleteInventoryProvider(providerId: string): Promise<void> {
  const encodedProviderId = encodeURIComponent(providerId);
  const response = await fetch(`${API_BASE}/inventory/providers/${encodedProviderId}/permanent`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    handleUnauthorizedResponse(response);
    throw await buildApiError(response);
  }
}

export async function purgeInventoryProviderInventory(
  providerId: string,
): Promise<InventoryProviderInventoryPurgeResponse> {
  const response = await fetch(
    `${API_BASE}/inventory/providers/${encodeURIComponent(providerId)}/purge-inventory`,
    {
      method: 'POST',
      headers: createHeaders(),
    },
  );
  return handleResponse<InventoryProviderInventoryPurgeResponse>(response);
}

export async function testInventoryProviderConnection(
  providerId: string,
): Promise<InventoryProviderTestResponse> {
  const response = await fetch(`${API_BASE}/inventory/providers/${providerId}/test-connection`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<InventoryProviderTestResponse>(response);
}

export async function discoverInventoryProviderObjectTypes(
  providerId: string,
): Promise<InventoryProviderDiscoveryResponse> {
  const response = await fetch(`${API_BASE}/inventory/providers/${providerId}/discover`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<InventoryProviderDiscoveryResponse>(response);
}

export async function triggerInventoryProviderSync(
  providerId: string,
): Promise<InventoryProviderSyncTriggerResponse> {
  const response = await fetch(`${API_BASE}/inventory/providers/${providerId}/sync`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<InventoryProviderSyncTriggerResponse>(response);
}

export async function listInventoryProviderSyncHistory(
  providerId: string,
  options: { limit?: number } = {},
): Promise<InventoryProviderSyncHistoryResponse> {
  const params = new URLSearchParams();
  if (typeof options.limit === 'number' && Number.isFinite(options.limit)) {
    params.set('limit', String(options.limit));
  }
  const response = await fetch(
    `${API_BASE}/inventory/providers/${providerId}/sync-history${params.toString() ? `?${params.toString()}` : ''}`,
    {
      headers: createHeaders(),
    },
  );
  return handleResponse<InventoryProviderSyncHistoryResponse>(response);
}

// ============================================================
// Git Repositories API
// ============================================================

// ---------------------------------------------------------------------------
// Registry credentials (logins for external container registries)
// ---------------------------------------------------------------------------

export async function listRegistryCredentials(): Promise<RegistryCredential[]> {
  const response = await fetch(`${API_BASE}/registry-credentials`, {
    headers: createHeaders(),
  });
  return handleResponse<RegistryCredential[]>(response);
}

export async function getRegistryCredential(credentialId: string): Promise<RegistryCredential> {
  const response = await fetch(`${API_BASE}/registry-credentials/${credentialId}`, {
    headers: createHeaders(),
  });
  return handleResponse<RegistryCredential>(response);
}

export async function createRegistryCredential(
  credential: RegistryCredentialCreate,
): Promise<RegistryCredential> {
  const response = await fetch(`${API_BASE}/registry-credentials`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(credential),
  });
  return handleResponse<RegistryCredential>(response);
}

export async function updateRegistryCredential(
  credentialId: string,
  credential: RegistryCredentialUpdate,
): Promise<RegistryCredential> {
  const response = await fetch(`${API_BASE}/registry-credentials/${credentialId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(credential),
  });
  return handleResponse<RegistryCredential>(response);
}

export async function deleteRegistryCredential(credentialId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/registry-credentials/${credentialId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    await handleResponse<void>(response);
  }
}

export async function testRegistryCredential(
  credentialId: string,
): Promise<RegistryCredentialTestResult> {
  const response = await fetch(`${API_BASE}/registry-credentials/${credentialId}/test`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<RegistryCredentialTestResult>(response);
}

// ---------------------------------------------------------------------------
// Trusted CAs (CA certificates the organization's steps trust for TLS)
// ---------------------------------------------------------------------------

export async function listTrustedCas(): Promise<TrustedCa[]> {
  const response = await fetch(`${API_BASE}/trusted-cas`, {
    headers: createHeaders(),
  });
  return handleResponse<TrustedCa[]>(response);
}

export async function createTrustedCa(ca: TrustedCaCreate): Promise<TrustedCa> {
  const response = await fetch(`${API_BASE}/trusted-cas`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(ca),
  });
  return handleResponse<TrustedCa>(response);
}

export async function updateTrustedCa(caId: string, ca: TrustedCaUpdate): Promise<TrustedCa> {
  const response = await fetch(`${API_BASE}/trusted-cas/${caId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(ca),
  });
  return handleResponse<TrustedCa>(response);
}

export async function deleteTrustedCa(caId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/trusted-cas/${caId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    await handleResponse<void>(response);
  }
}

// ---------------------------------------------------------------------------
// Audit stream sinks (platform-wide destinations the audit log is streamed to)
// ---------------------------------------------------------------------------

export async function listAuditSinkTypes(): Promise<AuditSinkTypeRead[]> {
  const response = await fetch(`${API_BASE}/settings/audit-sinks/types`, {
    headers: createHeaders(),
  });
  return handleResponse<AuditSinkTypeRead[]>(response);
}

export async function listAuditSinks(): Promise<AuditSinkRead[]> {
  const response = await fetch(`${API_BASE}/settings/audit-sinks`, {
    headers: createHeaders(),
  });
  return handleResponse<AuditSinkRead[]>(response);
}

export async function createAuditSink(sink: AuditSinkCreate): Promise<AuditSinkRead> {
  const response = await fetch(`${API_BASE}/settings/audit-sinks`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(sink),
  });
  return handleResponse<AuditSinkRead>(response);
}

export async function updateAuditSink(
  sinkId: string,
  sink: AuditSinkUpdate,
): Promise<AuditSinkRead> {
  const response = await fetch(`${API_BASE}/settings/audit-sinks/${sinkId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(sink),
  });
  return handleResponse<AuditSinkRead>(response);
}

export async function deleteAuditSink(sinkId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/settings/audit-sinks/${sinkId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    await handleResponse<void>(response);
  }
}

export async function testAuditSink(sinkId: string): Promise<AuditSinkTestResponse> {
  const response = await fetch(`${API_BASE}/settings/audit-sinks/${sinkId}/test`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<AuditSinkTestResponse>(response);
}

// ---------------------------------------------------------------------------
// SSH host keys (the keys steps check devices and jump hosts against)
// ---------------------------------------------------------------------------

/** The keys the organization trusts; with `host`, only that host's (any port). */
export async function listSshHostKeys(host?: string): Promise<SshHostKey[]> {
  const query = host ? `?${new URLSearchParams({ host }).toString()}` : '';
  const response = await fetch(`${API_BASE}/ssh-host-keys${query}`, {
    headers: createHeaders(),
  });
  return handleResponse<SshHostKey[]>(response);
}

export async function pinSshHostKey(key: SshHostKeyPin): Promise<SshHostKey> {
  const response = await fetch(`${API_BASE}/ssh-host-keys`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(key),
  });
  return handleResponse<SshHostKey>(response);
}

export async function forgetSshHostKey(keyId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/ssh-host-keys/${encodeURIComponent(keyId)}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    await handleResponse<void>(response);
  }
}

/** The last key each host was refused for; with `host`, only that host's (any port). */
export async function listRefusedSshHostKeys(host?: string): Promise<SshHostKeyRefusal[]> {
  const query = host ? `?${new URLSearchParams({ host }).toString()}` : '';
  const response = await fetch(`${API_BASE}/ssh-host-keys/refused${query}`, {
    headers: createHeaders(),
  });
  return handleResponse<SshHostKeyRefusal[]>(response);
}

/** Trust the key a host was last refused for, in place of the keys it had. */
export async function acceptSshHostKey(body: SshHostKeyAccept): Promise<SshHostKey> {
  const response = await fetch(`${API_BASE}/ssh-host-keys/accept`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(body),
  });
  return handleResponse<SshHostKey>(response);
}

/** The hosts whose key may change; with `host`, only that host's (any port). */
export async function listSshHostKeyExemptions(host?: string): Promise<SshHostKeyExemption[]> {
  const query = host ? `?${new URLSearchParams({ host }).toString()}` : '';
  const response = await fetch(`${API_BASE}/ssh-host-keys/exemptions${query}`, {
    headers: createHeaders(),
  });
  return handleResponse<SshHostKeyExemption[]>(response);
}

export async function exemptSshHost(body: SshHostKeyExemptionCreate): Promise<SshHostKeyExemption> {
  const response = await fetch(`${API_BASE}/ssh-host-keys/exemptions`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(body),
  });
  return handleResponse<SshHostKeyExemption>(response);
}

export async function unexemptSshHost(exemptionId: string): Promise<void> {
  const response = await fetch(
    `${API_BASE}/ssh-host-keys/exemptions/${encodeURIComponent(exemptionId)}`,
    { method: 'DELETE', headers: createHeaders() },
  );
  if (!response.ok) {
    await handleResponse<void>(response);
  }
}

export async function getSshHostKeyPolicy(): Promise<SshHostKeyPolicy> {
  const response = await fetch(`${API_BASE}/ssh-host-keys/policy`, {
    headers: createHeaders(),
  });
  return handleResponse<SshHostKeyPolicy>(response);
}

export async function updateSshHostKeyPolicy(mode: SshHostKeyMode): Promise<SshHostKeyPolicy> {
  const response = await fetch(`${API_BASE}/ssh-host-keys/policy`, {
    method: 'PUT',
    headers: createHeaders('application/json'),
    body: JSON.stringify({ mode }),
  });
  return handleResponse<SshHostKeyPolicy>(response);
}

export async function listGitRepositories(): Promise<GitRepositoryRead[]> {
  const response = await fetch(`${API_BASE}/git-repositories`, {
    headers: createHeaders(),
  });
  return handleResponse<GitRepositoryRead[]>(response);
}

export async function getGitRepository(repoId: string): Promise<GitRepositoryRead> {
  const response = await fetch(`${API_BASE}/git-repositories/${repoId}`, {
    headers: createHeaders(),
  });
  return handleResponse<GitRepositoryRead>(response);
}

export async function createGitRepository(repo: GitRepositoryCreate): Promise<GitRepositoryRead> {
  const response = await fetch(`${API_BASE}/git-repositories`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(repo),
  });
  return handleResponse<GitRepositoryRead>(response);
}

export async function updateGitRepository(
  repoId: string,
  repo: GitRepositoryUpdate,
): Promise<GitRepositoryRead> {
  const response = await fetch(`${API_BASE}/git-repositories/${repoId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(repo),
  });
  return handleResponse<GitRepositoryRead>(response);
}

export async function deleteGitRepository(repoId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/git-repositories/${repoId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    handleUnauthorizedResponse(response);
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function testGitRepositoryConnection(
  repoId: string,
): Promise<GitTestConnectionResult> {
  const response = await fetch(`${API_BASE}/git-repositories/${repoId}/test-connection`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<GitTestConnectionResult>(response);
}

export async function getGitRepositoryTree(
  repoId: string,
  path?: string,
  branch?: string,
  refresh?: boolean,
): Promise<GitTreeResponse> {
  const params = new URLSearchParams();
  if (path) params.append('path', path);
  if (branch) params.append('branch', branch);
  if (refresh) params.append('refresh', 'true');
  const url = `${API_BASE}/git-repositories/${repoId}/tree${params.toString() ? `?${params}` : ''}`;
  const response = await fetch(url, {
    headers: createHeaders(),
  });
  return handleResponse<GitTreeResponse>(response);
}

export async function getGitRepositoryFile(
  repoId: string,
  path: string,
  branch?: string,
): Promise<GitFileResponse> {
  const params = new URLSearchParams({ path });
  if (branch) params.append('branch', branch);
  const url = `${API_BASE}/git-repositories/${repoId}/file?${params}`;
  const response = await fetch(url, {
    headers: createHeaders(),
  });
  return handleResponse<GitFileResponse>(response);
}

// ============================================================
// Managed Terraform/OpenTofu State API
// ============================================================

export async function listTfStates(): Promise<TfStateRead[]> {
  const response = await fetch(`${API_BASE}/tf-states`, {
    headers: createHeaders(),
  });
  return handleResponse<TfStateRead[]>(response);
}

export async function getTfState(name: string): Promise<TfStateRead> {
  const response = await fetch(`${API_BASE}/tf-states/${encodeURIComponent(name)}`, {
    headers: createHeaders(),
  });
  return handleResponse<TfStateRead>(response);
}

/** The state's stored versions, newest first (metadata only). */
export async function listTfStateVersions(name: string): Promise<TfStateVersionRead[]> {
  const response = await fetch(`${API_BASE}/tf-states/${encodeURIComponent(name)}/versions`, {
    headers: createHeaders(),
  });
  return handleResponse<TfStateVersionRead[]>(response);
}

/** Where a page of lock activity ends: the last entry's `ts` and `id`; the next page is older. */
export interface TfStateEventsCursor {
  ts: string;
  id: string;
}

/**
 * The state's lock activity, newest first: locks taken, released and refused.
 * `before` pages backwards from an earlier page's last entry.
 */
export async function listTfStateEvents(
  name: string,
  page: { limit?: number; before?: TfStateEventsCursor } = {},
): Promise<TfStateEventRead[]> {
  const params = new URLSearchParams({ limit: String(page.limit ?? 100) });
  if (page.before) {
    params.set('before', page.before.ts);
    params.set('before_id', page.before.id);
  }
  const response = await fetch(
    `${API_BASE}/tf-states/${encodeURIComponent(name)}/events?${params.toString()}`,
    {
      headers: createHeaders(),
    },
  );
  return handleResponse<TfStateEventRead[]>(response);
}

/** Save one version's state document as a file. It may contain secrets. */
export async function downloadTfStateVersion(name: string, version: number): Promise<void> {
  const response = await fetch(
    `${API_BASE}/tf-states/${encodeURIComponent(name)}/versions/${version}/content`,
    { headers: createHeaders() },
  );
  await saveResponseAsFile(response, `${name}.v${version}.tfstate`);
}

/** Create a state from an existing state file, which becomes its first version. */
export async function importTfState(name: string, file: Blob): Promise<TfStateRead> {
  const response = await fetch(`${API_BASE}/tf-states/${encodeURIComponent(name)}/import`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: file,
  });
  return handleResponse<TfStateRead>(response);
}

/** Make an older version current again; the API stores it as a new version. */
export async function rollbackTfState(name: string, version: number): Promise<TfStateVersionRead> {
  const payload: TfStateRollbackRequest = { version };
  const response = await fetch(`${API_BASE}/tf-states/${encodeURIComponent(name)}/rollback`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<TfStateVersionRead>(response);
}

export async function forceUnlockTfState(name: string): Promise<TfStateRead> {
  const response = await fetch(`${API_BASE}/tf-states/${encodeURIComponent(name)}/force-unlock`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<TfStateRead>(response);
}

export async function deleteTfState(name: string): Promise<void> {
  const response = await fetch(`${API_BASE}/tf-states/${encodeURIComponent(name)}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  await ensureResponseOk(response);
}

// ============================================================
// Git Sync API (Phases 2–4)
// ============================================================

export async function updateFlowGitConfig(
  flowId: string,
  config: FlowGitConfigUpdate,
): Promise<FlowDetail> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/git`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(config),
  });
  return handleResponse<FlowDetail>(response);
}

export async function detachFlowFromGit(flowId: string): Promise<FlowDetail> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/git/detach`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<FlowDetail>(response);
}

export async function syncFlowFromGit(
  flowId: string,
  request?: FlowSyncFromGitRequest,
): Promise<FlowSyncFromGitResponse> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/sync-from-git`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request ?? {}),
  });
  return handleResponse<FlowSyncFromGitResponse>(response);
}

export async function pushFlowToGit(
  flowId: string,
  request?: FlowPushToGitRequest,
): Promise<FlowPushToGitResponse> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/push-to-git`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request ?? {}),
  });
  return handleResponse<FlowPushToGitResponse>(response);
}

export async function getFlowGitSyncHistory(
  flowId: string,
  limit?: number,
): Promise<GitSyncHistoryListResponse> {
  const params = limit ? `?limit=${limit}` : '';
  const response = await fetch(`${API_BASE}/flows/${flowId}/git-sync-history${params}`, {
    headers: createHeaders(),
  });
  return handleResponse<GitSyncHistoryListResponse>(response);
}

export async function syncGitRepository(
  repoId: string,
  request?: GitRepositorySyncRequest,
): Promise<GitRepositorySyncResponse> {
  const response = await fetch(`${API_BASE}/git-repositories/${repoId}/sync`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request ?? {}),
  });
  return handleResponse<GitRepositorySyncResponse>(response);
}

export async function getGitRepoSyncHistory(
  repoId: string,
  limit?: number,
): Promise<GitSyncHistoryListResponse> {
  const params = limit ? `?limit=${limit}` : '';
  const response = await fetch(`${API_BASE}/git-repositories/${repoId}/sync-history${params}`, {
    headers: createHeaders(),
  });
  return handleResponse<GitSyncHistoryListResponse>(response);
}

export async function duplicateDevice(deviceId: string): Promise<Device> {
  const response = await fetch(`${API_BASE}/devices/${deviceId}/duplicate`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<Device>(response);
}

// ============================================================
// Flows API (Flow Engine)
// ============================================================

export interface ListFlowsOptions {
  /** Deleted flows only (the Deleted tab). */
  deletedOnly?: boolean;
}

export async function listFlows(options?: ListFlowsOptions): Promise<Flow[]> {
  const params = new URLSearchParams();
  if (options?.deletedOnly) {
    params.set('deleted_only', 'true');
  }
  const query = params.toString();
  const response = await fetch(`${API_BASE}/flows${query ? `?${query}` : ''}`, {
    headers: createHeaders(),
  });
  return handleResponse<Flow[]>(response);
}

export async function getFlow(
  flowId: string,
  options?: { includeDeleted?: boolean },
): Promise<FlowDetail> {
  const params = new URLSearchParams();
  if (options?.includeDeleted) {
    params.set('include_deleted', 'true');
  }
  const query = params.toString();
  const response = await fetch(`${API_BASE}/flows/${flowId}${query ? `?${query}` : ''}`, {
    headers: createHeaders(),
  });
  return handleResponse<FlowDetail>(response);
}

export async function getFlowLaunchContract(
  flowId: string,
  version?: number,
): Promise<FlowLaunchContract> {
  const params = new URLSearchParams();
  if (version) params.set('version', String(version));
  const query = params.toString();
  const response = await fetch(
    `${API_BASE}/flows/${flowId}/launch-contract${query ? `?${query}` : ''}`,
    {
      headers: createHeaders(),
    },
  );
  return handleResponse<FlowLaunchContract>(response);
}

export async function createFlow(flow: FlowCreate): Promise<FlowDetail> {
  const response = await fetch(`${API_BASE}/flows`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(flow),
  });
  return handleResponse<FlowDetail>(response);
}

/**
 * Save the flow's draft. With `baseDraftRevision` (the `draft_revision` of the
 * flow the editor loaded), the server refuses the save with 409 if the draft
 * changed since, instead of replacing that newer draft.
 */
export async function updateFlow(
  flowId: string,
  flow: FlowCreate,
  baseDraftRevision?: string,
): Promise<FlowDetail> {
  const query = baseDraftRevision
    ? `?base_draft_revision=${encodeURIComponent(baseDraftRevision)}`
    : '';
  const response = await fetch(`${API_BASE}/flows/${flowId}${query}`, {
    method: 'PUT',
    headers: createHeaders('application/json'),
    body: JSON.stringify(flow),
  });
  return handleResponse<FlowDetail>(response);
}

export async function deleteFlow(flowId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/flows/${flowId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    handleUnauthorizedResponse(response);
    throw await buildApiError(response);
  }
}

export async function permanentDeleteFlow(flowId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/permanent`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    handleUnauthorizedResponse(response);
    throw await buildApiError(response);
  }
}

export async function restoreDeletedFlow(flowId: string): Promise<FlowDetail> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/restore`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<FlowDetail>(response);
}

export async function validateFlow(flowId: string): Promise<FlowValidation> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/validate`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<FlowValidation>(response);
}

/**
 * The flow's export YAML. The draft by default; with `version`, what that
 * committed version froze, so the two texts can be compared.
 */
export async function getFlowYamlPreview(flowId: string, version?: number): Promise<string> {
  const query = version != null ? `?version=${version}` : '';
  const response = await fetch(`${API_BASE}/flows/${flowId}/yaml-preview${query}`, {
    headers: createHeaders(),
  });
  if (!response.ok) {
    handleUnauthorizedResponse(response);
    const body = await response.json().catch(() => ({ detail: response.statusText }));
    throw new Error(body.detail || `HTTP ${response.status}`);
  }
  return response.text();
}

/**
 * Check edited flow YAML (the YAML preview with edits) as the new draft,
 * without saving it. Errors stop a save; warnings say what would stop a commit.
 */
export async function checkFlowYaml(flowId: string, yaml: string): Promise<FlowYamlCheck> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/yaml/check`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify({ yaml }),
  });
  return handleResponse<FlowYamlCheck>(response);
}

/**
 * Save edited flow YAML as the flow's draft. `baseYaml` is the draft text the
 * edit started from: the server refuses (409) when the draft changed since.
 */
export async function applyFlowYaml(
  flowId: string,
  yaml: string,
  baseYaml: string,
): Promise<FlowDetail> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/yaml`, {
    method: 'PUT',
    headers: createHeaders('application/json'),
    body: JSON.stringify({ yaml, base_yaml: baseYaml }),
  });
  return handleResponse<FlowDetail>(response);
}

/** The problems a refused YAML apply (422) listed, or null for any other error. */
export function getFlowYamlApplyIssues(error: unknown): FlowYamlIssue[] | null {
  if (!(error instanceof ApiError) || error.status !== 422 || !isRecord(error.payload)) {
    return null;
  }
  const detail = error.payload.detail;
  if (!isRecord(detail) || !Array.isArray(detail.errors)) return null;
  return detail.errors as FlowYamlIssue[];
}

export async function commitFlow(flowId: string, message?: string): Promise<FlowCommitResponse> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/commit`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify({ message }),
  });
  return handleResponse<FlowCommitResponse>(response);
}

// ============================================================
// Flow Versioning API
// ============================================================

export interface FlowVersionSummary {
  version: number;
  message: string | null;
  created_at: string;
  created_by: string | null;
}

export interface FlowVersionDetail {
  version: number;
  definition_json: Record<string, unknown>;
  schema_version: number;
  message: string | null;
  created_at: string;
  created_by: string | null;
}

export interface FlowVersionComparison {
  from_version: number;
  to_version: number;
  from_definition: Record<string, unknown>;
  to_definition: Record<string, unknown>;
  added_nodes: string[];
  removed_nodes: string[];
  modified_nodes: string[];
  added_edges: string[];
  removed_edges: string[];
}

export async function getFlowVersioningInfo(flowId: string): Promise<FlowVersioningInfo> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/versioning-info`, {
    headers: createHeaders(),
  });
  return handleResponse<FlowVersioningInfo>(response);
}

export async function getFlowVersions(flowId: string): Promise<FlowVersionSummary[]> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/versions`, {
    headers: createHeaders(),
  });
  return handleResponse<FlowVersionSummary[]>(response);
}

export async function getFlowVersion(flowId: string, version: number): Promise<FlowVersionDetail> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/versions/${version}`, {
    headers: createHeaders(),
  });
  return handleResponse<FlowVersionDetail>(response);
}

export async function compareFlowVersions(
  flowId: string,
  fromVersion: number,
  toVersion: number,
): Promise<FlowVersionComparison> {
  const response = await fetch(
    `${API_BASE}/flows/${flowId}/versions/compare?from_version=${fromVersion}&to_version=${toVersion}`,
    {
      headers: createHeaders(),
    },
  );
  return handleResponse<FlowVersionComparison>(response);
}

export async function restoreFlowVersion(
  flowId: string,
  version: number,
): Promise<{ restored_version: number; draft_updated_at: string }> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/restore/${version}`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse(response);
}

export async function revertFlowDraft(
  flowId: string,
): Promise<{ restored_version: number; draft_updated_at: string }> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/revert-draft`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse(response);
}

export async function setFlowPinned(flowId: string, pinned: boolean): Promise<FlowDetail> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/pin`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify({ pinned }),
  });
  return handleResponse<FlowDetail>(response);
}

/**
 * Allow or refuse runs of a flow that a person starts by hand.
 *
 * Its own call rather than part of the flow save, like the pin: the switch takes
 * effect at once, without a commit, the way pausing a schedule does.
 */
export async function setFlowManualRuns(
  flowId: string,
  manualRunsEnabled: boolean,
): Promise<FlowDetail> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/manual-runs`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify({ manual_runs_enabled: manualRunsEnabled }),
  });
  return handleResponse<FlowDetail>(response);
}

export async function duplicateFlow(flowId: string): Promise<FlowDetail> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/duplicate`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<FlowDetail>(response);
}

// ============================================================
// Flow Attachments API
// ============================================================

export async function listFlowAttachments(flowId: string): Promise<FlowAttachmentRead[]> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/attachments`, {
    headers: createHeaders(),
  });
  return handleResponse<FlowAttachmentRead[]>(response);
}

export async function deleteFlowAttachmentFolder(
  flowId: string,
  folderPath: string,
): Promise<{ folder_path: string; deleted_count: number }> {
  const params = new URLSearchParams({ folder_path: folderPath });
  const response = await fetch(`${API_BASE}/flows/${flowId}/attachments/folder?${params}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  return handleResponse<{ folder_path: string; deleted_count: number }>(response);
}

export async function createFlowAttachment(
  flowId: string,
  data: FlowAttachmentCreate,
): Promise<FlowAttachmentRead> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/attachments`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(data),
  });
  return handleResponse<FlowAttachmentRead>(response);
}

export async function deleteFlowAttachment(flowId: string, attachmentId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/attachments/${attachmentId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  handleUnauthorizedResponse(response);
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function getFlowAttachment(
  flowId: string,
  attachmentId: string,
): Promise<FlowAttachmentDetail> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/attachments/${attachmentId}`, {
    headers: createHeaders(),
  });
  return handleResponse<FlowAttachmentDetail>(response);
}

export async function downloadFlowAttachment(flowId: string, attachmentId: string): Promise<Blob> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/attachments/${attachmentId}/download`, {
    headers: createHeaders(),
  });
  handleUnauthorizedResponse(response);
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
  return response.blob();
}

export async function downloadFlowAttachmentsArchive(flowId: string): Promise<Blob> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/attachments/archive`, {
    headers: createHeaders(),
  });
  handleUnauthorizedResponse(response);
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
  return response.blob();
}

export async function updateFlowAttachment(
  flowId: string,
  attachmentId: string,
  data: FlowAttachmentUpdate,
): Promise<FlowAttachmentRead> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/attachments/${attachmentId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(data),
  });
  return handleResponse<FlowAttachmentRead>(response);
}

export async function bulkCreateFlowAttachments(
  flowId: string,
  data: BulkAttachmentCreateRequest,
): Promise<BulkAttachmentCreateResponse> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/attachments/bulk`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(data),
  });
  return handleResponse<BulkAttachmentCreateResponse>(response);
}

export interface BulkRenameItem {
  attachment_id: string;
  new_filename: string;
}

export interface BulkRenameResult {
  attachment_id: string;
  old_filename: string;
  new_filename: string;
  status: 'renamed' | 'error';
  error?: string | null;
}

export interface BulkRenameResponse {
  results: BulkRenameResult[];
  renamed: number;
  errors: number;
}

export async function bulkRenameFlowAttachments(
  flowId: string,
  items: BulkRenameItem[],
): Promise<BulkRenameResponse> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/attachments/bulk-rename`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify({ items }),
  });
  return handleResponse<BulkRenameResponse>(response);
}

// ============================================================
// Runs API (Flow Engine)
// ============================================================

export interface RunListParams {
  /** Deleted runs only (the Deleted tab). */
  deleted_only?: boolean;
  page?: number;
  per_page?: number;
  sort_by?:
    | 'created_at'
    | 'name'
    | 'status'
    | 'flow_name'
    | 'started_at'
    | 'finished_at'
    | 'duration';
  sort_dir?: 'asc' | 'desc';
  status?: string;
  name?: string;
  flow_name?: string;
  /** Exact-match status filters (matches any of the given values). */
  statuses?: string[];
  /** Exact-match flow name filters (matches any of the given values). */
  flow_names?: string[];
  /** Trigger kind filters: manual, schedule, webhook, subflow. */
  triggered_by?: string[];
  /** Exact-match actor filters: who created the run (username or subject). */
  created_by?: string[];
  /** ISO instant; only runs that finished at or after it (excludes unfinished runs). */
  finished_after?: string;
  /** Only runs no other run started; the total and pages then count those only. */
  top_level?: boolean;
  /** Add each run's summary of the runs below it (`descendants`). */
  include_descendants?: boolean;
}

export interface RunListResponse {
  items: RunListItem[];
  total: number;
  page: number;
  per_page: number;
  total_pages: number;
}

export async function listRuns(params: RunListParams = {}): Promise<RunListResponse> {
  const search = new URLSearchParams();
  if (params.deleted_only) search.append('deleted_only', 'true');
  if (params.page !== undefined) search.append('page', String(params.page));
  if (params.per_page !== undefined) search.append('per_page', String(params.per_page));
  if (params.sort_by) search.append('sort_by', params.sort_by);
  if (params.sort_dir) search.append('sort_dir', params.sort_dir);
  if (params.status) search.append('status', params.status);
  if (params.name) search.append('name', params.name);
  if (params.flow_name) search.append('flow_name', params.flow_name);
  params.statuses?.forEach((value) => search.append('statuses', value));
  params.flow_names?.forEach((value) => search.append('flow_names', value));
  params.triggered_by?.forEach((value) => search.append('triggered_by', value));
  params.created_by?.forEach((value) => search.append('created_by', value));
  if (params.finished_after) search.append('finished_after', params.finished_after);
  if (params.top_level) search.append('top_level', 'true');
  if (params.include_descendants) search.append('include_descendants', 'true');
  const url = `${API_BASE}/runs${search.toString() ? `?${search}` : ''}`;
  const response = await fetch(url, {
    headers: createHeaders(),
  });
  return handleResponse<RunListResponse>(response);
}

/**
 * Distinct values available for the run list's dropdown filters, among
 * top-level runs only when `topLevel` is set (the grouped list).
 */
export async function getRunFilterOptions(
  deletedOnly = false,
  topLevel = false,
): Promise<RunFilterOptions> {
  const search = new URLSearchParams();
  if (deletedOnly) search.append('deleted_only', 'true');
  if (topLevel) search.append('top_level', 'true');
  const url = `${API_BASE}/runs/filter-options${search.toString() ? `?${search}` : ''}`;
  const response = await fetch(url, {
    headers: createHeaders(),
  });
  return handleResponse<RunFilterOptions>(response);
}

export async function getRun(runId: string): Promise<RunDetail> {
  const response = await fetch(`${API_BASE}/runs/${runId}`, {
    headers: createHeaders(),
  });
  return handleResponse<RunDetail>(response);
}

/** Every run started below a run, depth first, as the grouped run list shows them. */
export async function getRunTree(runId: string): Promise<RunTree> {
  const response = await fetch(`${API_BASE}/runs/${encodeURIComponent(runId)}/tree`, {
    headers: createHeaders(),
  });
  return handleResponse<RunTree>(response);
}

/** The Git sources a run pinned when it started, with the commit of each. */
export async function getRunSources(runId: string): Promise<RunSourceInfo[]> {
  const response = await fetch(`${API_BASE}/runs/${encodeURIComponent(runId)}/sources`, {
    headers: createHeaders(),
  });
  return handleResponse<RunSourceInfo[]>(response);
}

/**
 * Download a binary/downloadable run artifact and trigger a browser save.
 *
 * Streams the artifact through the API (auth-aware) and saves it client-side
 * using the provided filename.
 */
export async function downloadRunArtifact(
  runId: string,
  artifactId: string,
  filename: string,
): Promise<void> {
  const response = await fetch(`${API_BASE}/runs/${runId}/artifacts/${artifactId}/download`, {
    headers: createHeaders(),
  });
  await saveResponseAsFile(response, filename || 'artifact');
}

/** Save a fetched response body as a file in the browser. */
async function saveResponseAsFile(response: Response, filename: string): Promise<void> {
  await ensureResponseOk(response);
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  try {
    const a = document.createElement('a');
    a.href = url;
    a.download = sanitizeDownloadFilename(filename);
    document.body.appendChild(a);
    a.click();
    a.remove();
  } finally {
    URL.revokeObjectURL(url);
  }
}

export async function downloadAllRunArtifacts(runId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/runs/${runId}/artifacts/download-all`, {
    headers: createHeaders(),
  });
  await saveResponseAsFile(response, `run-${runId}-artifacts.zip`);
}

// --- Binary artifact management (Settings → Binary Artifacts) ---

export type BinaryArtifactSortBy = 'name' | 'size' | 'run' | 'status' | 'created';
export type BinaryArtifactSortDirection = 'asc' | 'desc';
export type BinaryArtifactFilterKey = BinaryArtifactSortBy;

export interface ListBinaryArtifactsParams {
  page?: number;
  perPage?: number;
  sortBy?: BinaryArtifactSortBy | null;
  sortDir?: BinaryArtifactSortDirection;
  filters?: Partial<Record<BinaryArtifactFilterKey, string>>;
}

export async function listBinaryArtifacts(
  params: ListBinaryArtifactsParams = {},
): Promise<BinaryArtifactListResponse> {
  const search = new URLSearchParams();
  if (params.page != null) search.set('page', String(params.page));
  if (params.perPage != null) search.set('per_page', String(params.perPage));
  if (params.sortBy) search.set('sort_by', params.sortBy);
  if (params.sortDir) search.set('sort_dir', params.sortDir);
  for (const [key, value] of Object.entries(params.filters ?? {})) {
    const trimmed = value.trim();
    if (trimmed) search.set(`filter_${key}`, trimmed);
  }
  const qs = search.toString();
  const response = await fetch(`${API_BASE}/binary-artifacts${qs ? `?${qs}` : ''}`, {
    headers: createHeaders(),
  });
  return handleResponse<BinaryArtifactListResponse>(response);
}

export async function deleteBinaryArtifact(artifactId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/binary-artifacts/${artifactId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  await ensureResponseOk(response);
}

export async function bulkDeleteBinaryArtifacts(ids: string[]): Promise<void> {
  const response = await fetch(`${API_BASE}/binary-artifacts/bulk-delete`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify({ ids }),
  });
  await ensureResponseOk(response);
}

export async function downloadBinaryArtifactsZip(ids: string[]): Promise<void> {
  const response = await fetch(`${API_BASE}/binary-artifacts/bulk-download`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify({ ids }),
  });
  await saveResponseAsFile(response, 'binary-artifacts.zip');
}

export interface ListRunEventsParams {
  before_seq?: number;
  after_seq?: number;
  limit?: number;
  /**
   * Which half of the feed to return. Output lines dominate a noisy run's
   * event count, so a caller renders one half and should not pay for the
   * other. Omitted means the unfiltered feed.
   */
  output?: 'include' | 'exclude' | 'only';
}

export interface PaginatedEventsResponse {
  events: RunEvent[];
  next_seq: number | null;
  has_more: boolean;
}

export async function listRunEvents(
  runId: string,
  params: ListRunEventsParams = {},
): Promise<PaginatedEventsResponse> {
  const search = new URLSearchParams();
  if (params.before_seq != null) search.set('before_seq', String(params.before_seq));
  if (params.after_seq != null) search.set('after_seq', String(params.after_seq));
  if (params.limit != null) search.set('limit', String(params.limit));
  if (params.output != null) search.set('output', params.output);
  const qs = search.toString();
  const response = await fetch(`${API_BASE}/runs/${runId}/events${qs ? `?${qs}` : ''}`, {
    headers: createHeaders(),
  });
  return handleResponse<PaginatedEventsResponse>(response);
}

/**
 * Start a run. `stepMode` starts it in step mode: it pauses before each step
 * (needs `run:debug`; a query parameter, as the API keeps it off the shared
 * RunCreate payload).
 */
export async function createRun(
  request: CreateRunRequest,
  options: { stepMode?: boolean } = {},
): Promise<CreateRunResponse> {
  const query = options.stepMode ? '?step_mode=true' : '';
  const response = await fetch(`${API_BASE}/runs${query}`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request),
  });
  return handleResponse<CreateRunResponse>(response);
}

export async function updateRun(runId: string, update: { name?: string }): Promise<Run> {
  const response = await fetch(`${API_BASE}/runs/${runId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(update),
  });
  return handleResponse<Run>(response);
}

export async function cancelRun(runId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/runs/${runId}/cancel`, {
    method: 'POST',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function pauseRun(runId: string, pauseMonitors?: boolean): Promise<void> {
  const response = await fetch(`${API_BASE}/runs/${runId}/pause`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify({ pause_monitors: pauseMonitors ?? false }),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function resumeRun(runId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/runs/${runId}/resume`, {
    method: 'POST',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

/** Turn a run's step mode off: its later steps run without pausing. */
export async function turnOffRunStepMode(runId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/runs/${runId}/step-mode`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

/** Move the maintenance window of a run that is waiting for it. */
export async function moveRunWindow(
  runId: string,
  window: RunWindowUpdateRequest,
): Promise<RunWindowResponse> {
  const response = await fetch(`${API_BASE}/runs/${runId}/window`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(window),
  });
  return handleResponse<RunWindowResponse>(response);
}

/** Stop waiting for the maintenance window and carry on with the run now. */
export async function startRunWindowNow(
  runId: string,
  input: string | null = null,
): Promise<RunWindowResponse> {
  const response = await fetch(`${API_BASE}/runs/${runId}/window/start-now`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify({ input }),
  });
  return handleResponse<RunWindowResponse>(response);
}

export async function deleteRun(runId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/runs/${runId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function restoreRun(runId: string): Promise<Run> {
  const response = await fetch(`${API_BASE}/runs/${runId}/restore`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<Run>(response);
}

export async function permanentDeleteRun(runId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/runs/${runId}/permanent`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

// ============================================================
// Schedules API
// ============================================================

export async function listSchedules(deletedOnly: boolean = false): Promise<ScheduleListItem[]> {
  const params = new URLSearchParams();
  if (deletedOnly) params.append('deleted_only', 'true');
  const url = `${API_BASE}/schedules${params.toString() ? `?${params}` : ''}`;
  const response = await fetch(url, {
    headers: createHeaders(),
  });
  return handleResponse<ScheduleListItem[]>(response);
}

export async function getSchedule(scheduleId: string): Promise<Schedule> {
  const response = await fetch(`${API_BASE}/schedules/${scheduleId}`, {
    headers: createHeaders(),
  });
  return handleResponse<Schedule>(response);
}

export async function createSchedule(request: ScheduleCreate): Promise<Schedule> {
  const response = await fetch(`${API_BASE}/schedules`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request),
  });
  return handleResponse<Schedule>(response);
}

export async function updateSchedule(
  scheduleId: string,
  request: ScheduleUpdate,
): Promise<Schedule> {
  const response = await fetch(`${API_BASE}/schedules/${scheduleId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request),
  });
  return handleResponse<Schedule>(response);
}

export async function triggerSchedule(scheduleId: string): Promise<ScheduleTriggerResponse> {
  const response = await fetch(`${API_BASE}/schedules/${scheduleId}/run`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<ScheduleTriggerResponse>(response);
}

export async function deleteSchedule(scheduleId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/schedules/${scheduleId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function restoreSchedule(scheduleId: string): Promise<Schedule> {
  const response = await fetch(`${API_BASE}/schedules/${scheduleId}/restore`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<Schedule>(response);
}

export async function permanentDeleteSchedule(scheduleId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/schedules/${scheduleId}/permanent`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

// ============================================================
// Webhooks API
// ============================================================

export async function listWebhooks(
  includeDeleted: boolean = false,
): Promise<WebhookEndpointListItem[]> {
  const params = new URLSearchParams();
  if (includeDeleted) params.append('include_deleted', 'true');
  const url = `${API_BASE}/webhooks${params.toString() ? `?${params}` : ''}`;
  const response = await fetch(url, {
    headers: createHeaders(),
  });
  return handleResponse<WebhookEndpointListItem[]>(response);
}

export async function getWebhook(webhookId: string): Promise<WebhookEndpoint> {
  const response = await fetch(`${API_BASE}/webhooks/${webhookId}`, {
    headers: createHeaders(),
  });
  return handleResponse<WebhookEndpoint>(response);
}

export async function createWebhook(request: WebhookEndpointCreate): Promise<WebhookEndpoint> {
  const response = await fetch(`${API_BASE}/webhooks`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request),
  });
  return handleResponse<WebhookEndpoint>(response);
}

export async function updateWebhook(
  webhookId: string,
  request: WebhookEndpointUpdate,
): Promise<WebhookEndpoint> {
  const response = await fetch(`${API_BASE}/webhooks/${webhookId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request),
  });
  return handleResponse<WebhookEndpoint>(response);
}

export async function deleteWebhook(webhookId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/webhooks/${webhookId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  handleUnauthorizedResponse(response);
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function restoreWebhook(webhookId: string): Promise<WebhookEndpoint> {
  const response = await fetch(`${API_BASE}/webhooks/${webhookId}/restore`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<WebhookEndpoint>(response);
}

export async function permanentDeleteWebhook(webhookId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/webhooks/${webhookId}/permanent`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  handleUnauthorizedResponse(response);
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function rotateWebhookSecret(
  webhookId: string,
  request: WebhookRotateSecretRequest,
): Promise<WebhookEndpoint> {
  const response = await fetch(`${API_BASE}/webhooks/${webhookId}/rotate-secret`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request),
  });
  return handleResponse<WebhookEndpoint>(response);
}

export async function validateWebhook(webhookId: string): Promise<WebhookTestResponse> {
  const response = await fetch(`${API_BASE}/webhooks/${webhookId}/test`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<WebhookTestResponse>(response);
}

export async function listWebhookDeliveries(
  webhookId: string,
  limit: number = 50,
  offset: number = 0,
): Promise<WebhookDeliveryRead[]> {
  const params = new URLSearchParams();
  params.set('limit', String(limit));
  params.set('offset', String(offset));
  const response = await fetch(`${API_BASE}/webhooks/${webhookId}/deliveries?${params}`, {
    headers: createHeaders(),
  });
  return handleResponse<WebhookDeliveryRead[]>(response);
}

// ============================================================
// Approvals API
// ============================================================

export interface ApprovalListParams {
  status?: string;
  pending_only?: boolean;
  page?: number;
  per_page?: number;
  sort_by?: 'requested_at' | 'decided_at' | 'status' | 'title' | 'run_name' | 'flow_name';
  sort_dir?: 'asc' | 'desc';
  title?: string;
  run_name?: string;
  flow_name?: string;
  status_text?: string;
  /** Exact-match status filters (matches any of the given values). */
  statuses?: string[];
}

export interface ApprovalListResponse {
  items: ApprovalListItem[];
  total: number;
  page: number;
  per_page: number;
  total_pages: number;
}

/**
 * List all pending approvals (for the Approvals page).
 */
export async function listPendingApprovals(
  params: Omit<ApprovalListParams, 'status' | 'pending_only'> = {},
): Promise<ApprovalListResponse> {
  const search = new URLSearchParams();
  if (params.page !== undefined) search.append('page', String(params.page));
  if (params.per_page !== undefined) search.append('per_page', String(params.per_page));
  if (params.sort_by) search.append('sort_by', params.sort_by);
  if (params.sort_dir) search.append('sort_dir', params.sort_dir);
  if (params.title) search.append('title', params.title);
  if (params.run_name) search.append('run_name', params.run_name);
  if (params.flow_name) search.append('flow_name', params.flow_name);
  if (params.status_text) search.append('status_text', params.status_text);
  const query = search.toString();

  const response = await fetch(`${API_BASE}/approvals/pending${query ? `?${query}` : ''}`, {
    headers: createHeaders(),
  });
  return handleResponse<ApprovalListResponse>(response);
}

/**
 * List all approvals (optionally filter by status).
 */
export async function listApprovals(
  params: ApprovalListParams = {},
): Promise<ApprovalListResponse> {
  const search = new URLSearchParams();
  if (params.status) search.append('status', params.status);
  if (params.pending_only) search.append('pending_only', 'true');
  if (params.page !== undefined) search.append('page', String(params.page));
  if (params.per_page !== undefined) search.append('per_page', String(params.per_page));
  if (params.sort_by) search.append('sort_by', params.sort_by);
  if (params.sort_dir) search.append('sort_dir', params.sort_dir);
  if (params.title) search.append('title', params.title);
  if (params.run_name) search.append('run_name', params.run_name);
  if (params.flow_name) search.append('flow_name', params.flow_name);
  if (params.status_text) search.append('status_text', params.status_text);
  params.statuses?.forEach((value) => search.append('statuses', value));
  const query = search.toString();

  const response = await fetch(`${API_BASE}/approvals${query ? `?${query}` : ''}`, {
    headers: createHeaders(),
  });
  return handleResponse<ApprovalListResponse>(response);
}

/**
 * Get a single approval by ID.
 */
export async function getApproval(approvalId: string): Promise<ApprovalListItem> {
  const response = await fetch(`${API_BASE}/approvals/${approvalId}`, {
    headers: createHeaders(),
  });
  return handleResponse<ApprovalListItem>(response);
}

/**
 * Get editor defaults for the approval flow node (notification templates).
 *
 * The backend owns these defaults; the approval node editor fetches them to
 * prefill/reset the template fields instead of duplicating the constants.
 */
export async function getApprovalNodeDefaults(): Promise<ApprovalNodeDefaultsResponse> {
  const response = await fetch(`${API_BASE}/approvals/node-defaults`, {
    headers: createHeaders(),
  });
  return handleResponse<ApprovalNodeDefaultsResponse>(response);
}

/**
 * List the approval providers an approval node can be decided by (Jira, ...),
 * each with the JSON Schema of its settings for the flow editor.
 */
export async function listApprovalProviders(): Promise<ApprovalProviderResponse[]> {
  const response = await fetch(`${API_BASE}/approvals/providers`, {
    headers: createHeaders(),
  });
  return handleResponse<ApprovalProviderResponse[]>(response);
}

/**
 * Decide an approval an external system decides (Jira, ...) in Hegemony instead.
 *
 * Admins only by default (`approval:override`), and the route may ask the
 * caller to sign in again (step-up), which the client handles.
 */
export async function overrideExternalApproval(
  approvalId: string,
  decision: ApprovalDecisionRequest,
): Promise<ApprovalRequest> {
  const response = await fetch(`${API_BASE}/approvals/${approvalId}/override`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(decision),
  });
  return handleResponse<ApprovalRequest>(response);
}

/**
 * Get the default flow-level notification message templates.
 *
 * Flow Settings fetches these to prefill/reset the per-flow notification
 * template override (stored in the flow definition settings).
 */
export async function getFlowNotificationDefaults(): Promise<FlowNotificationDefaultsResponse> {
  const response = await fetch(`${API_BASE}/notifications/flow-defaults`, {
    headers: createHeaders(),
  });
  return handleResponse<FlowNotificationDefaultsResponse>(response);
}

/**
 * Submit approval decision (via standalone approvals endpoint).
 */
export async function submitApprovalDecisionById(
  approvalId: string,
  decision: ApprovalDecisionRequest,
): Promise<ApprovalRequest> {
  const response = await fetch(`${API_BASE}/approvals/${approvalId}/decision`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(decision),
  });
  return handleResponse<ApprovalRequest>(response);
}

/**
 * List approvals for a specific run.
 */
export async function listRunApprovals(runId: string): Promise<ApprovalRequest[]> {
  const response = await fetch(`${API_BASE}/runs/${runId}/approvals`, {
    headers: createHeaders(),
  });
  return handleResponse<ApprovalRequest[]>(response);
}

/**
 * Submit approval decision (via run-scoped endpoint).
 */
export async function submitApprovalDecision(
  runId: string,
  approvalId: string,
  decision: ApprovalDecisionRequest,
): Promise<ApprovalRequest> {
  const response = await fetch(`${API_BASE}/runs/${runId}/approvals/${approvalId}/decision`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(decision),
  });
  return handleResponse<ApprovalRequest>(response);
}

// ============================================================
// Monitors API (Connectivity Monitoring)
// ============================================================

export async function listRunMonitors(runId: string): Promise<MonitorListResponse> {
  const response = await fetch(`${API_BASE}/runs/${runId}/monitors`, {
    headers: createHeaders(),
  });
  return handleResponse<MonitorListResponse>(response);
}

export async function getMonitor(runId: string, monitorId: string): Promise<Monitor> {
  const response = await fetch(`${API_BASE}/runs/${runId}/monitors/${monitorId}`, {
    headers: createHeaders(),
  });
  return handleResponse<Monitor>(response);
}

export async function getMonitorSamples(
  runId: string,
  monitorId: string,
  options?: {
    limit?: number;
    offset?: number;
    targetInstanceId?: string;
    since?: string;
  },
): Promise<MonitorSamplesResponse> {
  const params = new URLSearchParams();
  if (options?.limit) params.set('limit', options.limit.toString());
  if (options?.offset) params.set('offset', options.offset.toString());
  if (options?.targetInstanceId) params.set('target_instance_id', options.targetInstanceId);
  if (options?.since) params.set('since', options.since);
  const query = params.toString();
  const response = await fetch(
    `${API_BASE}/runs/${runId}/monitors/${monitorId}/samples${query ? `?${query}` : ''}`,
    { headers: createHeaders() },
  );
  return handleResponse<MonitorSamplesResponse>(response);
}

// ============================================================
// BFF Session Ticket API (for SSE authentication)
// ============================================================

interface TicketResponse {
  ticket: string;
  expires_at: string;
  ttl_seconds: number;
}

/**
 * Request a short-lived session ticket for SSE authentication.
 * The ticket can be used as a query parameter for endpoints that don't support
 * Authorization headers (e.g., EventSource/SSE).
 *
 * @returns TicketResponse with ticket string and expiration info
 * @throws Error if auth is disabled or request fails
 */
export async function createSessionTicket(): Promise<TicketResponse> {
  const response = await fetch(`${API_BASE}/auth/bff/ticket`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<TicketResponse>(response);
}

/**
 * Create an EventSource for streaming monitor samples via SSE.
 * Returns an EventSource that emits 'sample', 'monitor_status', and 'heartbeat' events.
 *
 * This function first requests a BFF session ticket for authentication,
 * then creates the EventSource with the ticket as a query parameter.
 * If ticket creation fails (e.g., auth disabled), falls back to unauthenticated stream.
 *
 * @param runId - The run ID to stream monitors for
 * @param monitorId - Optional specific monitor ID to filter
 * @param pollInterval - Optional poll interval in seconds
 * @returns Promise<EventSource> - Resolves to configured EventSource
 */
export async function createMonitorStreamWithAuth(
  runId: string,
  monitorId?: string,
  pollInterval?: number,
): Promise<EventSource> {
  const params = new URLSearchParams();
  if (monitorId) params.set('monitor_id', monitorId);
  if (pollInterval) params.set('poll_interval', pollInterval.toString());

  try {
    // Request a session ticket for SSE authentication
    const ticketResponse = await createSessionTicket();
    params.set('ticket', ticketResponse.ticket);
  } catch (err) {
    // If ticket creation fails (e.g., auth disabled), continue without ticket
    console.warn('Failed to create session ticket for SSE, continuing without auth:', err);
  }

  const query = params.toString();
  return new EventSource(`${API_BASE}/runs/${runId}/monitors/stream${query ? `?${query}` : ''}`);
}

/**
 * Create an EventSource for streaming run events via SSE.
 * Uses ticket-based auth for EventSource compatibility.
 *
 * @param runId - The run ID to stream events for
 * @param stepRunId - Optional specific step_run_id to filter
 * @param afterSeq - Optional cursor to resume from
 * @param pollInterval - Optional poll interval in seconds
 * @returns Promise<EventSource> - Resolves to configured EventSource
 */
export async function createRunEventStreamWithAuth(
  runId: string,
  stepRunId?: string,
  afterSeq?: number,
  pollInterval?: number,
): Promise<EventSource> {
  const params = new URLSearchParams();
  if (stepRunId) params.set('step_run_id', stepRunId);
  if (afterSeq !== undefined) params.set('after_seq', afterSeq.toString());
  if (pollInterval) params.set('poll_interval', pollInterval.toString());

  try {
    const ticketResponse = await createSessionTicket();
    params.set('ticket', ticketResponse.ticket);
  } catch (err) {
    // Only fall back silently when auth is disabled (400).
    // Re-throw other errors so the UI can surface them.
    const message = err instanceof Error ? err.message : String(err);
    if (!message.includes('400')) {
      throw err;
    }
  }

  const query = params.toString();
  return new EventSource(`${API_BASE}/bff/runs/${runId}/events/stream${query ? `?${query}` : ''}`);
}

// ============================================================
// File Repository API (Files)
// ============================================================

import type {
  FileRepository,
  FileRepositoryCreate,
  FileRepositoryKindsResponse,
  FileRepositoryTestConnectionResult,
  FileRepositoryUpdate,
  FileRepositoryFolder,
  FileRepositoryFolderSummary,
  FileRepositoryFolderRenameRequest,
  FileUsageResponse,
  FileUploadStatus,
  StoredFile,
  StoredFileSummary,
  StoredFileUpdate,
  FileImportRequest,
  FileDownloadUrlResponse,
  FileMoveRequest,
} from './contract';

export async function listFileRepositories(): Promise<FileRepository[]> {
  const response = await fetch(`${API_BASE}/file-repositories`, {
    headers: createHeaders(),
  });
  return handleResponse<FileRepository[]>(response);
}

export async function createFileRepository(payload: FileRepositoryCreate): Promise<FileRepository> {
  const response = await fetch(`${API_BASE}/file-repositories`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<FileRepository>(response);
}

export async function updateFileRepository(
  fileRepositoryId: string,
  payload: FileRepositoryUpdate,
): Promise<FileRepository> {
  const response = await fetch(`${API_BASE}/file-repositories/${fileRepositoryId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<FileRepository>(response);
}

export async function setDefaultFileRepository(fileRepositoryId: string): Promise<FileRepository> {
  const response = await fetch(`${API_BASE}/file-repositories/${fileRepositoryId}/set-default`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<FileRepository>(response);
}

export async function deleteFileRepository(fileRepositoryId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/file-repositories/${fileRepositoryId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  await ensureResponseOk(response);
}

export async function getFileRepository(fileRepositoryId: string): Promise<FileRepository> {
  const response = await fetch(`${API_BASE}/file-repositories/${fileRepositoryId}`, {
    headers: createHeaders(),
  });
  return handleResponse<FileRepository>(response);
}

export async function ensureDefaultFileRepository(): Promise<FileRepository> {
  const response = await fetch(`${API_BASE}/file-repositories/ensure-default`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<FileRepository>(response);
}

export async function listFileRepositoryKinds(): Promise<FileRepositoryKindsResponse> {
  const response = await fetch(`${API_BASE}/file-repositories/kinds`, {
    headers: createHeaders(),
  });
  return handleResponse<FileRepositoryKindsResponse>(response);
}

export async function testFileRepositoryConnection(
  fileRepositoryId: string,
): Promise<FileRepositoryTestConnectionResult> {
  const response = await fetch(
    `${API_BASE}/file-repositories/${fileRepositoryId}/test-connection`,
    {
      method: 'POST',
      headers: createHeaders(),
    },
  );
  return handleResponse<FileRepositoryTestConnectionResult>(response);
}

export async function getFileUsage(fileId: string): Promise<FileUsageResponse> {
  const response = await fetch(`${API_BASE}/files/${fileId}/usage`, {
    headers: createHeaders(),
  });
  return handleResponse<FileUsageResponse>(response);
}

export async function listFiles(
  type?: string,
  fileRepositoryId?: string,
): Promise<StoredFileSummary[]> {
  const params = new URLSearchParams();
  if (type) params.append('file_type', type);
  if (fileRepositoryId) params.append('file_repository_id', fileRepositoryId);
  const queryString = params.toString();
  const response = await fetch(`${API_BASE}/files${queryString ? `?${queryString}` : ''}`, {
    headers: createHeaders(),
  });
  return handleResponse<StoredFileSummary[]>(response);
}

export interface ListFilesQuery {
  type?: string;
  fileRepositoryId?: string;
  search?: string;
  folderPath?: string;
  /** Only files carrying every one of these tags (key = exact value). */
  tags?: Record<string, string>;
  limit?: number;
  offset?: number;
}

export async function listFilesQuery(query: ListFilesQuery = {}): Promise<StoredFileSummary[]> {
  const params = new URLSearchParams();
  if (query.type) params.append('file_type', query.type);
  if (query.fileRepositoryId) params.append('file_repository_id', query.fileRepositoryId);
  if (query.search) params.append('search', query.search);
  if (query.folderPath !== undefined) params.append('folder_path', query.folderPath);
  for (const [key, value] of Object.entries(query.tags ?? {})) {
    params.append(`tags[${key}]`, value);
  }
  if (query.limit !== undefined) params.append('limit', String(query.limit));
  if (query.offset !== undefined) params.append('offset', String(query.offset));

  const queryString = params.toString();
  const response = await fetch(`${API_BASE}/files${queryString ? `?${queryString}` : ''}`, {
    headers: createHeaders(),
  });
  return handleResponse<StoredFileSummary[]>(response);
}

export async function getFile(fileId: string): Promise<StoredFile> {
  const response = await fetch(`${API_BASE}/files/${fileId}`, {
    headers: createHeaders(),
  });
  return handleResponse<StoredFile>(response);
}

/** The tags and attributes a new file is uploaded with. */
export interface UploadFileFields {
  tags?: Record<string, string>;
  attributes?: Record<string, unknown>;
}

export async function uploadFile(
  fileRepositoryId: string,
  file: File,
  fileType?: string,
  expectedSha256?: string,
  fields?: UploadFileFields,
  folderPath?: string,
  progress?: UploadProgressOptions,
): Promise<StoredFile> {
  const formData = new FormData();
  formData.append('file', file);
  if (fileType) formData.append('file_type', fileType);
  if (expectedSha256) formData.append('expected_sha256', expectedSha256);
  if (fields?.tags) formData.append('tags', JSON.stringify(fields.tags));
  if (fields?.attributes) formData.append('attributes', JSON.stringify(fields.attributes));
  if (folderPath !== undefined) formData.append('folder_path', folderPath);

  return (await sendWithProgress(
    'POST',
    `${API_BASE}/file-repositories/${fileRepositoryId}/files/upload`,
    formData,
    createHeaders(),
    progress,
  )) as StoredFile;
}

/** Each chunk of a resumable upload: one part of the store's multipart upload. */
export const RESUMABLE_CHUNK_BYTES = 16 * 1024 * 1024;
/** Tries per chunk after a lost connection or an unavailable server. */
const RESUMABLE_TRIES = 6;
const RESUMABLE_KEY_PREFIX = 'hegemony.fileUpload:';
const TUS_HEADER = { 'Tus-Resumable': '1.0.0' };

function encodeTusValue(value: string): string {
  const bytes = new TextEncoder().encode(value);
  let binary = '';
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary);
}

/**
 * Where unfinished uploads are remembered across a reload. Storage that is
 * blocked or full only costs that: the upload itself goes on.
 */
const rememberedUploads = {
  get(key: string): string | null {
    try {
      return window.localStorage.getItem(key);
    } catch {
      return null;
    }
  },
  set(key: string, value: string): void {
    try {
      window.localStorage.setItem(key, value);
    } catch {
      // Full or blocked: no resume after a reload, nothing else lost.
    }
  },
  forget(key: string): void {
    try {
      window.localStorage.removeItem(key);
    } catch {
      // Nothing to forget.
    }
  },
};

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException('The upload was cancelled', 'AbortError'));
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', stop);
      resolve();
    }, ms);
    const stop = () => {
      clearTimeout(timer);
      reject(new DOMException('The upload was cancelled', 'AbortError'));
    };
    signal?.addEventListener('abort', stop, { once: true });
  });
}

/** The longest Retry-After an upload waits out by itself; a longer one ends it, resumable. */
const MAX_UPLOAD_RETRY_AFTER_MS = 30_000;

/** A lost connection or a server that may answer later: worth another try. */
/**
 * Refusals that say nothing against the upload itself: the session ended
 * (401), the request took too long (408), the upload is busy (409), or the
 * caller is rate limited (429). What arrived is kept for the next try.
 */
const KEEP_UPLOAD_STATUSES = new Set([401, 408, 409, 429]);

function isRetryableUploadError(error: unknown): boolean {
  if (error instanceof DOMException && error.name === 'AbortError') return false;
  if (!(error instanceof ApiError)) return true;
  if (error.status === 429) return apiRateLimitWaitMs(error) <= MAX_UPLOAD_RETRY_AFTER_MS;
  return error.status === 409 || error.status === 423 || error.status >= 500;
}

/** The wait before try *failures* + 1: the usual back-off, or longer if a 429 asked for it. */
function uploadRetryWaitMs(error: unknown, failures: number): number {
  return Math.max(Math.min(1000 * 2 ** (failures - 1), 16000), apiRateLimitWaitMs(error));
}

async function getFileUploadStatus(
  fileRepositoryId: string,
  uploadId: string,
): Promise<FileUploadStatus | null> {
  const response = await fetch(
    `${API_BASE}/file-repositories/${fileRepositoryId}/uploads/${uploadId}`,
    { headers: { ...createHeaders(), ...TUS_HEADER } },
  );
  if (response.status === 404) return null;
  return handleResponse<FileUploadStatus>(response);
}

/** Where an upload is, asked again after a rate limit that is short enough to wait out. */
async function getFileUploadStatusWhenAllowed(
  fileRepositoryId: string,
  uploadId: string,
  signal?: AbortSignal,
): Promise<FileUploadStatus | null> {
  for (let tries = 1; ; tries += 1) {
    try {
      return await getFileUploadStatus(fileRepositoryId, uploadId);
    } catch (error) {
      const limited = apiErrorStatus(error) === 429 && isRetryableUploadError(error);
      if (!limited || tries >= RESUMABLE_TRIES) throw error;
      await sleep(uploadRetryWaitMs(error, tries), signal);
    }
  }
}

async function deleteFileUpload(fileRepositoryId: string, uploadId: string): Promise<void> {
  try {
    await fetch(`${API_BASE}/file-repositories/${fileRepositoryId}/uploads/${uploadId}`, {
      method: 'DELETE',
      headers: { ...createHeaders(), ...TUS_HEADER },
    });
  } catch {
    // The upload expires on its own; the maintenance job discards it.
  }
}

/**
 * Upload a file in chunks that survive a dropped connection (the tus
 * protocol, through the API). A chunk that fails is sent again after a short
 * wait, from the offset the API reports; a page reloaded part-way resumes the
 * same file (same repository, folder, name, size and modification time) from
 * where it stopped. Cancelling discards what arrived. An empty file goes up in
 * one request, as there is nothing to resume.
 */
export async function resumableUploadFile(
  fileRepositoryId: string,
  file: File,
  fileType?: string,
  fields?: UploadFileFields,
  folderPath?: string,
  { onProgress, signal }: UploadProgressOptions = {},
): Promise<StoredFile> {
  if (file.size === 0) {
    return uploadFile(fileRepositoryId, file, fileType, undefined, fields, folderPath, {
      onProgress,
      signal,
    });
  }
  const folder = folderPath ?? '';
  // The same file into the same place with the same attributes resumes; other
  // attributes start afresh (tags are reconciled after the upload). The key
  // holds the attributes whole: a digest of them can collide.
  const memoryKey = `${RESUMABLE_KEY_PREFIX}${JSON.stringify([
    fileRepositoryId,
    folder,
    file.name,
    file.size,
    file.lastModified,
    fields?.attributes ?? {},
  ])}`;
  const base = `${API_BASE}/file-repositories/${fileRepositoryId}/uploads`;

  let uploadId = rememberedUploads.get(memoryKey);
  let offset = 0;
  if (uploadId) {
    // A failed lookup is reported as it is (the upload can be retried and
    // resumed then); only an upload the API no longer has is forgotten.
    const status = await getFileUploadStatusWhenAllowed(fileRepositoryId, uploadId, signal);
    if (status?.stored_file) {
      rememberedUploads.forget(memoryKey);
      onProgress?.(file.size, file.size);
      return status.stored_file;
    }
    if (status && status.completed_at == null) {
      offset = status.received;
    } else {
      uploadId = null;
      rememberedUploads.forget(memoryKey);
    }
  }
  if (!uploadId) {
    const metadata: Record<string, string> = { filename: file.name, folder_path: folder };
    if (fileType) metadata.file_type = fileType;
    if (file.type) metadata.content_type = file.type;
    // Tags and attributes go in the body: they may be too large for a header.
    const response = await fetch(base, {
      method: 'POST',
      body: JSON.stringify({ tags: fields?.tags ?? null, attributes: fields?.attributes ?? null }),
      headers: {
        ...createHeaders('application/json'),
        ...TUS_HEADER,
        'Upload-Length': String(file.size),
        'Upload-Metadata': Object.entries(metadata)
          .map(([key, value]) => `${key} ${encodeTusValue(value)}`)
          .join(','),
      },
      signal,
    });
    const created = await handleResponse<FileUploadStatus>(response);
    uploadId = created.id;
    rememberedUploads.set(memoryKey, uploadId);
  }

  const forget = () => rememberedUploads.forget(memoryKey);
  let failures = 0;
  try {
    onProgress?.(offset, file.size);
    while (offset < file.size) {
      const chunk = file.slice(offset, offset + RESUMABLE_CHUNK_BYTES);
      const from = offset;
      try {
        await sendWithProgress(
          'PATCH',
          `${base}/${uploadId}`,
          chunk,
          {
            ...createHeaders('application/offset+octet-stream'),
            ...TUS_HEADER,
            'Upload-Offset': String(from),
          },
          { signal, onProgress: (loaded) => onProgress?.(from + loaded, file.size) },
        );
        offset = from + chunk.size;
        failures = 0;
      } catch (error) {
        failures += 1;
        if (!isRetryableUploadError(error) || failures >= RESUMABLE_TRIES) throw error;
        await sleep(uploadRetryWaitMs(error, failures), signal);
        // Ask where the upload is: the chunk may have arrived before the
        // connection dropped, or not at all.
        const status = await getFileUploadStatusWhenAllowed(
          fileRepositoryId,
          uploadId,
          signal,
        ).catch((statusError: unknown) => {
          // Still rate limited, or cancelled: no chunk may follow.
          if (signal?.aborted || apiErrorStatus(statusError) === 429) throw statusError;
          return undefined;
        });
        if (status === null) throw error; // discarded (its name was taken, say)
        if (status?.stored_file) {
          forget();
          return status.stored_file;
        }
        if (status) offset = status.received;
      }
    }
    // Every byte arrived. The file is normally stored by now; when the API
    // could not store it (it stopped, or the store was unreachable), an empty
    // chunk at the end asks it to try again.
    for (let tries = 1; ; tries += 1) {
      const status = await getFileUploadStatusWhenAllowed(fileRepositoryId, uploadId, signal);
      if (status === null) throw new Error('The upload was discarded before its file was stored');
      if (status.stored_file) {
        forget();
        onProgress?.(file.size, file.size);
        return status.stored_file;
      }
      try {
        await sendWithProgress(
          'PATCH',
          `${base}/${uploadId}`,
          new Blob([]),
          {
            ...createHeaders('application/offset+octet-stream'),
            ...TUS_HEADER,
            'Upload-Offset': String(file.size),
          },
          { signal },
        );
      } catch (error) {
        if (!isRetryableUploadError(error) || tries >= RESUMABLE_TRIES) throw error;
        await sleep(uploadRetryWaitMs(error, tries), signal);
      }
    }
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') {
      forget();
      void deleteFileUpload(fileRepositoryId, uploadId);
    } else if (
      error instanceof ApiError &&
      !KEEP_UPLOAD_STATUSES.has(error.status) &&
      error.status < 500
    ) {
      // Refused for good (too large, not allowed): nothing to resume.
      forget();
      if (error.status !== 404) void deleteFileUpload(fileRepositoryId, uploadId);
    }
    throw error;
  }
}

export async function importFile(
  fileRepositoryId: string,
  request: FileImportRequest,
): Promise<StoredFile> {
  const response = await fetch(`${API_BASE}/file-repositories/${fileRepositoryId}/files/import`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request),
  });
  return handleResponse<StoredFile>(response);
}

/** Edit a file's tags and attributes: only the keys named change. */
export async function updateFile(fileId: string, update: StoredFileUpdate): Promise<StoredFile> {
  const response = await fetch(`${API_BASE}/files/${fileId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(update),
  });
  return handleResponse<StoredFile>(response);
}

export async function getFileDownloadUrl(fileId: string): Promise<FileDownloadUrlResponse> {
  const response = await fetch(`${API_BASE}/files/${fileId}/download-url`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<FileDownloadUrlResponse>(response);
}

export async function deleteFile(fileId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/files/${fileId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  await ensureResponseOk(response);
}

export async function listFileRepositoryFolders(
  fileRepositoryId: string,
): Promise<FileRepositoryFolder[]> {
  const response = await fetch(`${API_BASE}/file-repositories/${fileRepositoryId}/folders`, {
    headers: createHeaders(),
  });
  return handleResponse<FileRepositoryFolder[]>(response);
}

/** Every folder of a repository once, implied ones included, with its direct file count. */
export async function listFileRepositoryFolderSummary(
  fileRepositoryId: string,
): Promise<FileRepositoryFolderSummary[]> {
  const response = await fetch(
    `${API_BASE}/file-repositories/${fileRepositoryId}/folders/summary`,
    { headers: createHeaders() },
  );
  return handleResponse<FileRepositoryFolderSummary[]>(response);
}

export async function createFileRepositoryFolder(
  fileRepositoryId: string,
  path: string,
): Promise<FileRepositoryFolder> {
  const response = await fetch(`${API_BASE}/file-repositories/${fileRepositoryId}/folders`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify({ path }),
  });
  return handleResponse<FileRepositoryFolder>(response);
}

export async function renameFileRepositoryFolder(
  fileRepositoryId: string,
  payload: FileRepositoryFolderRenameRequest,
): Promise<{
  status: string;
  from_path: string;
  to_path: string;
  files_updated: number;
}> {
  const response = await fetch(`${API_BASE}/file-repositories/${fileRepositoryId}/folders/rename`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<{
    status: string;
    from_path: string;
    to_path: string;
    files_updated: number;
  }>(response);
}

export async function deleteFileRepositoryFolder(
  fileRepositoryId: string,
  path: string,
): Promise<void> {
  const params = new URLSearchParams({ path });
  const response = await fetch(
    `${API_BASE}/file-repositories/${fileRepositoryId}/folders?${params}`,
    {
      method: 'DELETE',
      headers: createHeaders(),
    },
  );
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function moveFile(fileId: string, request: FileMoveRequest): Promise<StoredFile> {
  const response = await fetch(`${API_BASE}/files/${fileId}/move`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request),
  });
  return handleResponse<StoredFile>(response);
}

// ============================================================
// Notifications API
// ============================================================

import type {
  NotificationDestination,
  NotificationDestinationCreate,
  NotificationDestinationListItem,
  NotificationDestinationTypeInfo,
  NotificationDestinationTypesResponse,
  NotificationDestinationUpdate,
  NotificationTestResult,
} from './contract';

// Re-export types for convenience
export type {
  NotificationDestination,
  NotificationDestinationCreate,
  NotificationDestinationListItem,
  NotificationDestinationTypeInfo,
  NotificationDestinationUpdate,
  NotificationTestResult,
};

export async function listNotificationDestinationTypes(): Promise<
  NotificationDestinationTypeInfo[]
> {
  const response = await fetch(`${API_BASE}/notifications/destination-types`, {
    headers: createHeaders(),
  });
  const payload = await handleResponse<NotificationDestinationTypesResponse>(response);
  return payload.types;
}

export async function listNotificationDestinations(
  includeDeleted = false,
): Promise<NotificationDestinationListItem[]> {
  const params = new URLSearchParams();
  if (includeDeleted) params.append('include_deleted', 'true');
  const queryString = params.toString();
  const response = await fetch(
    `${API_BASE}/notifications/destinations${queryString ? `?${queryString}` : ''}`,
    {
      headers: createHeaders(),
    },
  );
  return handleResponse<NotificationDestinationListItem[]>(response);
}

export async function getNotificationDestination(
  destinationId: string,
): Promise<NotificationDestination> {
  const response = await fetch(`${API_BASE}/notifications/destinations/${destinationId}`, {
    headers: createHeaders(),
  });
  return handleResponse<NotificationDestination>(response);
}

export async function createNotificationDestination(
  destination: NotificationDestinationCreate,
): Promise<NotificationDestination> {
  const response = await fetch(`${API_BASE}/notifications/destinations`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(destination),
  });
  return handleResponse<NotificationDestination>(response);
}

export async function updateNotificationDestination(
  destinationId: string,
  destination: NotificationDestinationUpdate,
): Promise<NotificationDestination> {
  const response = await fetch(`${API_BASE}/notifications/destinations/${destinationId}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(destination),
  });
  return handleResponse<NotificationDestination>(response);
}

export async function deleteNotificationDestination(destinationId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/notifications/destinations/${destinationId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function restoreNotificationDestination(
  destinationId: string,
): Promise<NotificationDestination> {
  const response = await fetch(`${API_BASE}/notifications/destinations/${destinationId}/restore`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<NotificationDestination>(response);
}

export async function permanentDeleteNotificationDestination(destinationId: string): Promise<void> {
  const response = await fetch(
    `${API_BASE}/notifications/destinations/${destinationId}/permanent`,
    {
      method: 'DELETE',
      headers: createHeaders(),
    },
  );
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

export async function duplicateNotificationDestination(
  destinationId: string,
): Promise<NotificationDestination> {
  const response = await fetch(
    `${API_BASE}/notifications/destinations/${destinationId}/duplicate`,
    {
      method: 'POST',
      headers: createHeaders(),
    },
  );
  return handleResponse<NotificationDestination>(response);
}

export async function testNotificationDestination(
  destinationId: string,
): Promise<NotificationTestResult> {
  const response = await fetch(`${API_BASE}/notifications/destinations/${destinationId}/test`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<NotificationTestResult>(response);
}

export async function testNotificationDestinationConfig(
  config: NotificationDestinationCreate,
): Promise<NotificationTestResult> {
  const response = await fetch(`${API_BASE}/notifications/destinations/test-config`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(config),
  });
  return handleResponse<NotificationTestResult>(response);
}

// ============================================================
// Flow Notification Subscriptions API
// ============================================================

import type {
  FlowNotificationSubscription,
  FlowNotificationSubscriptionCreate,
  FlowNotificationSubscriptionUpdate,
} from './contract';

// Re-export types for convenience
export type {
  FlowNotificationSubscription,
  FlowNotificationSubscriptionCreate,
  FlowNotificationSubscriptionUpdate,
};

export async function listFlowSubscriptions(
  flowId: string,
): Promise<FlowNotificationSubscription[]> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/notifications/subscriptions`, {
    headers: createHeaders(),
  });
  return handleResponse<FlowNotificationSubscription[]>(response);
}

export async function createFlowSubscription(
  flowId: string,
  subscription: FlowNotificationSubscriptionCreate,
): Promise<FlowNotificationSubscription> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/notifications/subscriptions`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(subscription),
  });
  return handleResponse<FlowNotificationSubscription>(response);
}

export async function updateFlowSubscription(
  flowId: string,
  subscriptionId: string,
  subscription: FlowNotificationSubscriptionUpdate,
): Promise<FlowNotificationSubscription> {
  const response = await fetch(
    `${API_BASE}/flows/${flowId}/notifications/subscriptions/${subscriptionId}`,
    {
      method: 'PATCH',
      headers: createHeaders('application/json'),
      body: JSON.stringify(subscription),
    },
  );
  return handleResponse<FlowNotificationSubscription>(response);
}

export async function deleteFlowSubscription(
  flowId: string,
  subscriptionId: string,
): Promise<void> {
  const response = await fetch(
    `${API_BASE}/flows/${flowId}/notifications/subscriptions/${subscriptionId}`,
    {
      method: 'DELETE',
      headers: createHeaders(),
    },
  );
  if (!response.ok) {
    const error = await response.text();
    throw new Error(`API Error: ${response.status} - ${error}`);
  }
}

// ============================================================
// Audit Log API (Admin)
// ============================================================

export interface AuditLogEntry {
  id: string;
  ts: string;
  org_id: string | null;
  event_type: string;
  actor_sub: string | null;
  actor_username: string | null;
  /** How the actor authenticated: jwt, pat, internal, system, dev_bypass, public. */
  actor_auth_method: string | null;
  resource_type: string | null;
  resource_id: string | null;
  /** Display name of the object at the time of the event. */
  resource_name: string | null;
  action: string;
  outcome: string;
  details_json: Record<string, unknown> | null;
  client_ip: string | null;
  user_agent: string | null;
}

export interface AuditLogListParams {
  resource_type?: string;
  resource_id?: string;
  action?: string;
  actor_sub?: string;
  org_id?: string;
  start_date?: string;
  end_date?: string;
  page?: number;
  per_page?: number;
  /** Exact-match action filters (matches any of the given values). */
  actions?: string[];
  /** Exact-match outcome filters (matches any of the given values). */
  outcomes?: string[];
  /** Exact-match resource type filters (matches any of the given values). */
  resource_types?: string[];
  /** Exact-match event type filters (matches any of the given values). */
  event_types?: string[];
  /** Org id filters; the literal 'platform' matches entries without an organization. */
  org_ids?: string[];
  /** Contains match on actor username or subject. */
  actor?: string;
  /** Contains match on resource type, id, or display name. */
  resource?: string;
  sort_by?: 'ts' | 'action' | 'resource_type' | 'actor' | 'outcome';
  sort_dir?: 'asc' | 'desc';
}

export interface AuditLogListResponse {
  items: AuditLogEntry[];
  total: number;
  page: number;
  per_page: number;
  total_pages: number;
}

export async function listAuditLogs(params?: AuditLogListParams): Promise<AuditLogListResponse> {
  const searchParams = new URLSearchParams();
  if (params?.resource_type) searchParams.append('resource_type', params.resource_type);
  if (params?.resource_id) searchParams.append('resource_id', params.resource_id);
  if (params?.action) searchParams.append('action', params.action);
  if (params?.actor_sub) searchParams.append('actor_sub', params.actor_sub);
  if (params?.org_id) searchParams.append('org_id', params.org_id);
  if (params?.start_date) searchParams.append('start_date', params.start_date);
  if (params?.end_date) searchParams.append('end_date', params.end_date);
  if (params?.page) searchParams.append('page', params.page.toString());
  if (params?.per_page) searchParams.append('per_page', params.per_page.toString());
  params?.actions?.forEach((value) => searchParams.append('actions', value));
  params?.outcomes?.forEach((value) => searchParams.append('outcomes', value));
  params?.resource_types?.forEach((value) => searchParams.append('resource_types', value));
  params?.event_types?.forEach((value) => searchParams.append('event_types', value));
  params?.org_ids?.forEach((value) => searchParams.append('org_ids', value));
  if (params?.actor) searchParams.append('actor', params.actor);
  if (params?.resource) searchParams.append('resource', params.resource);
  if (params?.sort_by) searchParams.append('sort_by', params.sort_by);
  if (params?.sort_dir) searchParams.append('sort_dir', params.sort_dir);
  const query = searchParams.toString();
  const response = await fetch(`${API_BASE}/audit-logs${query ? `?${query}` : ''}`, {
    headers: createHeaders(),
  });
  return handleResponse<AuditLogListResponse>(response);
}

/**
 * Distinct values available for the audit log's dropdown filters.
 */
export async function getAuditLogFilterOptions(): Promise<AuditLogFilterOptions> {
  const response = await fetch(`${API_BASE}/audit-logs/filter-options`, {
    headers: createHeaders(),
  });
  return handleResponse<AuditLogFilterOptions>(response);
}

export async function getAuditLogEntry(entryId: string): Promise<AuditLogEntry> {
  const response = await fetch(`${API_BASE}/audit-logs/${entryId}`, {
    headers: createHeaders(),
  });
  return handleResponse<AuditLogEntry>(response);
}

export async function getResourceAuditHistory(
  resourceType: string,
  resourceId: string,
  limit?: number,
): Promise<AuditLogEntry[]> {
  const query = limit ? `?limit=${limit}` : '';
  const response = await fetch(
    `${API_BASE}/audit-logs/resource/${encodeURIComponent(resourceType)}/${encodeURIComponent(resourceId)}${query}`,
    {
      headers: createHeaders(),
    },
  );
  return handleResponse<AuditLogEntry[]>(response);
}

export interface AuditLogStats {
  total_entries: number;
  oldest_entry: string | null;
  newest_entry: string | null;
  retention_days: number | null;
  entries_eligible_for_cleanup: number;
}

export interface CleanupResult {
  deleted_count: number;
  retention_days: number | null;
  message: string;
}

export async function getAuditLogStats(): Promise<AuditLogStats> {
  const response = await fetch(`${API_BASE}/audit-logs/stats`, {
    headers: createHeaders(),
  });
  return handleResponse<AuditLogStats>(response);
}

export async function runAuditLogCleanup(): Promise<CleanupResult> {
  const response = await fetch(`${API_BASE}/audit-logs/cleanup`, {
    method: 'POST',
    headers: createHeaders(),
  });
  return handleResponse<CleanupResult>(response);
}

// ============================================================
// Permissions API (Admin Authz Editor)
// ============================================================

export async function listPermissions(params?: {
  search?: string;
  source?: 'all' | 'override' | 'default';
}): Promise<PermissionsListResponse> {
  const queryParams = new URLSearchParams();
  if (params?.search) queryParams.set('search', params.search);
  if (params?.source && params.source !== 'all') queryParams.set('source', params.source);
  const qs = queryParams.toString();
  const url = `${API_BASE}/settings/permissions${qs ? `?${qs}` : ''}`;
  const response = await fetch(url, { headers: createHeaders() });
  return handleResponse<PermissionsListResponse>(response);
}

export async function upsertPermissionOverride(
  request: PermissionOverrideUpsertRequest,
): Promise<PermissionOverrideUpsertResponse> {
  const response = await fetch(`${API_BASE}/settings/permissions/override`, {
    method: 'PUT',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request),
  });
  return handleResponse<PermissionOverrideUpsertResponse>(response);
}

export async function deletePermissionOverride(
  request: PermissionOverrideDeleteRequest,
): Promise<PermissionOverrideDeleteResponse> {
  const params = new URLSearchParams({
    method: request.method,
    path: request.path,
  });
  const response = await fetch(`${API_BASE}/settings/permissions/override?${params}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  return handleResponse<PermissionOverrideDeleteResponse>(response);
}

export async function listActions(params?: {
  search?: string;
  source?: 'all' | 'override' | 'default';
}): Promise<ActionsListResponse> {
  const queryParams = new URLSearchParams();
  if (params?.search) queryParams.set('search', params.search);
  if (params?.source && params.source !== 'all') queryParams.set('source', params.source);
  const qs = queryParams.toString();
  const url = `${API_BASE}/settings/permissions/actions${qs ? `?${qs}` : ''}`;
  const response = await fetch(url, { headers: createHeaders() });
  return handleResponse<ActionsListResponse>(response);
}

export async function upsertActionOverride(
  request: ActionOverrideUpsertRequest,
): Promise<ActionOverrideUpsertResponse> {
  const response = await fetch(`${API_BASE}/settings/permissions/actions/override`, {
    method: 'PUT',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request),
  });
  return handleResponse<ActionOverrideUpsertResponse>(response);
}

export async function deleteActionOverride(
  request: ActionOverrideDeleteRequest,
): Promise<ActionOverrideDeleteResponse> {
  const params = new URLSearchParams({ action: request.action });
  const response = await fetch(`${API_BASE}/settings/permissions/actions/override?${params}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  return handleResponse<ActionOverrideDeleteResponse>(response);
}

/**
 * Switch step-up authentication for an action: `required: true` asks for a
 * recent sign-in on every route of the action that changes something,
 * `false` asks on none.
 */
export async function setActionStepUp(
  request: ActionStepUpUpsertRequest,
): Promise<ActionStepUpResponse> {
  const response = await fetch(`${API_BASE}/settings/permissions/actions/step-up`, {
    method: 'PUT',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request),
  });
  return handleResponse<ActionStepUpResponse>(response);
}

/** Clear an action's step-up override: the registry's marks apply again. */
export async function clearActionStepUp(action: string): Promise<ActionStepUpResponse> {
  const params = new URLSearchParams({ action });
  const response = await fetch(`${API_BASE}/settings/permissions/actions/step-up?${params}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  return handleResponse<ActionStepUpResponse>(response);
}

// ============================================================
// Personal Access Tokens (PATs)
// ============================================================

export async function listPersonalAccessTokens(params?: {
  includeRevoked?: boolean;
  userUsername?: string;
}): Promise<PersonalAccessTokenListResponse> {
  const qs = new URLSearchParams();
  if (params?.includeRevoked) qs.set('include_revoked', 'true');
  if (params?.userUsername) qs.set('user_username', params.userUsername);
  const suffix = qs.toString() ? `?${qs}` : '';
  const response = await fetch(`${API_BASE}/api-tokens${suffix}`, {
    headers: createHeaders(),
  });
  return handleResponse<PersonalAccessTokenListResponse>(response);
}

export async function createPersonalAccessToken(
  request: PersonalAccessTokenCreateRequest,
): Promise<PersonalAccessTokenCreateResponse> {
  const response = await fetch(`${API_BASE}/api-tokens`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(request),
  });
  return handleResponse<PersonalAccessTokenCreateResponse>(response);
}

export async function revokePersonalAccessToken(
  tokenId: string,
): Promise<PersonalAccessTokenRevokeResponse> {
  const response = await fetch(`${API_BASE}/api-tokens/${tokenId}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  return handleResponse<PersonalAccessTokenRevokeResponse>(response);
}

export async function revokePersonalAccessTokensByUser(
  username: string,
): Promise<PersonalAccessTokenRevokeResponse> {
  const response = await fetch(`${API_BASE}/api-tokens/by-user/${encodeURIComponent(username)}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  return handleResponse<PersonalAccessTokenRevokeResponse>(response);
}

// ── Flow Interface Builder ────────────────────────────────────────────────────

import type {
  FieldTypeManifest,
  InterfaceGraph,
  InterfaceGraphResponse,
  InterfaceOptionsRequest,
  InterfaceOptionsResponse,
  InterfacePreviewResolveRequest,
  InterfacePreviewResolveResponse,
  InterfaceValidateResponse,
  OptionSourceManifest,
} from './contract';

export async function listFieldTypes(): Promise<FieldTypeManifest[]> {
  const response = await fetch(`${API_BASE}/flow-interface/field-types`, {
    headers: createHeaders(),
  });
  return handleResponse<FieldTypeManifest[]>(response);
}

export async function listOptionSources(): Promise<OptionSourceManifest[]> {
  const response = await fetch(`${API_BASE}/flow-interface/option-sources`, {
    headers: createHeaders(),
  });
  return handleResponse<OptionSourceManifest[]>(response);
}

export async function getInterfaceGraph(
  flowId: string,
  version?: number | null,
): Promise<InterfaceGraphResponse> {
  const params = new URLSearchParams();
  if (version != null) {
    params.set('version', String(version));
  }
  const query = params.size > 0 ? `?${params.toString()}` : '';

  const response = await fetch(`${API_BASE}/flows/${flowId}/interface${query}`, {
    headers: createHeaders(),
  });
  return handleResponse<InterfaceGraphResponse>(response);
}

export async function validateInterfaceGraph(
  flowId: string,
  graph?: InterfaceGraph,
): Promise<InterfaceValidateResponse> {
  const response = await fetch(`${API_BASE}/flows/${flowId}/interface/validate`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(graph ? { graph } : {}),
  });
  return handleResponse<InterfaceValidateResponse>(response);
}

export async function getInterfaceOptions(
  flowId: string,
  body: InterfaceOptionsRequest,
  version?: number | null,
): Promise<InterfaceOptionsResponse> {
  const params = new URLSearchParams();
  if (version != null) {
    params.set('version', String(version));
  }
  const query = params.size > 0 ? `?${params.toString()}` : '';

  const response = await fetch(`${API_BASE}/flows/${flowId}/interface/options${query}`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(body),
  });
  return handleResponse<InterfaceOptionsResponse>(response);
}

export async function previewResolveInterface(
  flowId: string,
  body: InterfacePreviewResolveRequest,
  version?: number | null,
): Promise<InterfacePreviewResolveResponse> {
  const params = new URLSearchParams();
  if (version != null) {
    params.set('version', String(version));
  }
  const query = params.size > 0 ? `?${params.toString()}` : '';

  const response = await fetch(`${API_BASE}/flows/${flowId}/interface/preview-resolve${query}`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(body),
  });
  return handleResponse<InterfacePreviewResolveResponse>(response);
}

// ============================================================
// Organizations & multi-tenancy admin API
// ============================================================
// `orgRef` is the organization id (also accepts the immutable slug). Managing
// members and IdP mappings requires org-admin or platform-admin; creating,
// updating, or deleting an organization is platform-admin only (enforced by
// the API — the UI mirrors the gate but the server is authoritative).

export async function listOrganizations(includeInactive = false): Promise<OrganizationItem[]> {
  const params = new URLSearchParams();
  if (includeInactive) {
    params.set('include_inactive', 'true');
  }
  const query = params.size > 0 ? `?${params}` : '';
  const response = await fetch(`${API_BASE}/orgs${query}`, {
    headers: createHeaders(),
  });
  const payload = await handleResponse<OrganizationListResponse>(response);
  return payload.items;
}

export async function getOrganization(orgRef: string): Promise<OrganizationItem> {
  const response = await fetch(`${API_BASE}/orgs/${encodeURIComponent(orgRef)}`, {
    headers: createHeaders(),
  });
  return handleResponse<OrganizationItem>(response);
}

export async function createOrganization(
  payload: OrganizationCreateRequest,
): Promise<OrganizationItem> {
  const response = await fetch(`${API_BASE}/orgs`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<OrganizationItem>(response);
}

export async function updateOrganization(
  orgRef: string,
  payload: OrganizationUpdateRequest,
): Promise<OrganizationItem> {
  const response = await fetch(`${API_BASE}/orgs/${encodeURIComponent(orgRef)}`, {
    method: 'PATCH',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<OrganizationItem>(response);
}

export async function deleteOrganization(orgRef: string): Promise<void> {
  const response = await fetch(`${API_BASE}/orgs/${encodeURIComponent(orgRef)}`, {
    method: 'DELETE',
    headers: createHeaders(),
  });
  if (!response.ok) {
    handleUnauthorizedResponse(response);
    throw await buildApiError(response);
  }
}

export async function listOrgMembers(orgRef: string): Promise<OrgMemberItem[]> {
  const response = await fetch(`${API_BASE}/orgs/${encodeURIComponent(orgRef)}/members`, {
    headers: createHeaders(),
  });
  const payload = await handleResponse<OrgMemberListResponse>(response);
  return payload.items;
}

/**
 * The current caller's per-route access in their active org, for RBAC-driven
 * UI gating (see PermissionButton / usePermissions). Computed server-side from
 * the real policy map, so the UI never hardcodes role names.
 */
export async function getCapabilities(): Promise<CapabilityItem[]> {
  const response = await fetch(`${API_BASE}/auth/capabilities`, {
    headers: createHeaders(),
  });
  const payload = await handleResponse<CapabilitiesResponse>(response);
  return payload.items;
}

/** The Hegemony release the API runs, with the commit and date of its build. */
export async function getSystemVersion(): Promise<VersionInfo> {
  const response = await fetch(`${API_BASE}/system/version`, {
    headers: createHeaders(),
  });
  return handleResponse<VersionInfo>(response);
}

export async function listAddableOrgUsers(
  orgRef: string,
  q?: string,
): Promise<OrgAddableUserItem[]> {
  const params = new URLSearchParams();
  if (q && q.trim()) {
    params.set('q', q.trim());
  }
  const query = params.size > 0 ? `?${params}` : '';
  const response = await fetch(
    `${API_BASE}/orgs/${encodeURIComponent(orgRef)}/addable-users${query}`,
    { headers: createHeaders() },
  );
  const payload = await handleResponse<OrgAddableUsersResponse>(response);
  return payload.items;
}

export async function addOrgMember(
  orgRef: string,
  payload: OrgMemberAddRequest,
): Promise<OrgMemberItem> {
  const response = await fetch(`${API_BASE}/orgs/${encodeURIComponent(orgRef)}/members`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<OrgMemberItem>(response);
}

export async function updateOrgMember(
  orgRef: string,
  userId: string,
  payload: OrgMemberUpdateRequest,
): Promise<OrgMemberItem> {
  const response = await fetch(
    `${API_BASE}/orgs/${encodeURIComponent(orgRef)}/members/${encodeURIComponent(userId)}`,
    {
      method: 'PATCH',
      headers: createHeaders('application/json'),
      body: JSON.stringify(payload),
    },
  );
  return handleResponse<OrgMemberItem>(response);
}

export async function removeOrgMember(orgRef: string, userId: string): Promise<void> {
  const response = await fetch(
    `${API_BASE}/orgs/${encodeURIComponent(orgRef)}/members/${encodeURIComponent(userId)}`,
    {
      method: 'DELETE',
      headers: createHeaders(),
    },
  );
  if (!response.ok) {
    handleUnauthorizedResponse(response);
    throw await buildApiError(response);
  }
}

export async function listOrgIdpMappings(orgRef: string): Promise<OrgIdpMappingItem[]> {
  const response = await fetch(`${API_BASE}/orgs/${encodeURIComponent(orgRef)}/idp-mappings`, {
    headers: createHeaders(),
  });
  const payload = await handleResponse<OrgIdpMappingListResponse>(response);
  return payload.items;
}

export async function createOrgIdpMapping(
  orgRef: string,
  payload: OrgIdpMappingCreateRequest,
): Promise<OrgIdpMappingItem> {
  const response = await fetch(`${API_BASE}/orgs/${encodeURIComponent(orgRef)}/idp-mappings`, {
    method: 'POST',
    headers: createHeaders('application/json'),
    body: JSON.stringify(payload),
  });
  return handleResponse<OrgIdpMappingItem>(response);
}

export async function updateOrgIdpMapping(
  orgRef: string,
  mappingId: string,
  payload: OrgIdpMappingUpdateRequest,
): Promise<OrgIdpMappingItem> {
  const response = await fetch(
    `${API_BASE}/orgs/${encodeURIComponent(orgRef)}/idp-mappings/${encodeURIComponent(mappingId)}`,
    {
      method: 'PATCH',
      headers: createHeaders('application/json'),
      body: JSON.stringify(payload),
    },
  );
  return handleResponse<OrgIdpMappingItem>(response);
}

export async function deleteOrgIdpMapping(orgRef: string, mappingId: string): Promise<void> {
  const response = await fetch(
    `${API_BASE}/orgs/${encodeURIComponent(orgRef)}/idp-mappings/${encodeURIComponent(mappingId)}`,
    {
      method: 'DELETE',
      headers: createHeaders(),
    },
  );
  if (!response.ok) {
    handleUnauthorizedResponse(response);
    throw await buildApiError(response);
  }
}

// ============================================================
// Dashboard (Home page)
// ============================================================

export async function getDashboardStats(windowDays?: number): Promise<DashboardStats> {
  const search = windowDays === undefined ? '' : `?window_days=${windowDays}`;
  const response = await fetch(`${API_BASE}/dashboard/stats${search}`, {
    headers: createHeaders(),
  });
  return handleResponse<DashboardStats>(response);
}

export async function getOrgHealth(windowDays?: number): Promise<OrgHealth> {
  const search = windowDays === undefined ? '' : `?window_days=${windowDays}`;
  const response = await fetch(`${API_BASE}/dashboard/org-health${search}`, {
    headers: createHeaders(),
  });
  return handleResponse<OrgHealth>(response);
}

export async function getPlatformHealth(): Promise<PlatformHealth> {
  const response = await fetch(`${API_BASE}/platform/health`, {
    headers: createHeaders(),
  });
  return handleResponse<PlatformHealth>(response);
}
