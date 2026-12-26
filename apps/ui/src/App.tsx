// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { lazy, Suspense } from 'react';
import { Navigate, Outlet, type RouteObject } from 'react-router-dom';
import { Toaster } from 'sonner';

import { RequireAuth, RequirePermission } from './auth';
import { AppShell } from './layout/AppShell';
import { OrgLinkNotice } from './components/OrgLinkNotice';
import { NotFound } from './pages/NotFound';

// Lazy load page components for code-splitting
const Home = lazy(() => import('./pages/Home'));
const Approvals = lazy(() => import('./pages/Approvals'));
const AuditLog = lazy(() => import('./pages/AuditLog'));
const Devices = lazy(() => import('./pages/Devices'));
const InventoryObjectList = lazy(() => import('./pages/InventoryObjectList'));
const InventoryObjectDetail = lazy(() => import('./pages/InventoryObjectDetail'));
const Flows = lazy(() => import('./pages/Flows'));
const FlowDetail = lazy(() => import('./pages/FlowDetail'));
const FlowGraphPage = lazy(() => import('./pages/FlowGraphPage'));
const Notifications = lazy(() => import('./pages/Notifications'));
const FileRepositories = lazy(() => import('./pages/Repository'));
const RunDetail = lazy(() => import('./pages/RunDetail'));
const RunFlowForm = lazy(() => import('./pages/RunFlowForm'));
const Runs = lazy(() => import('./pages/Runs'));
const Triggers = lazy(() => import('./pages/Triggers'));
const ScheduleDetail = lazy(() => import('./pages/ScheduleDetail'));
const ScheduleForm = lazy(() => import('./pages/ScheduleForm'));
const Secrets = lazy(() => import('./pages/Secrets'));
const SecretDetail = lazy(() => import('./pages/SecretDetail'));
const SecretForm = lazy(() => import('./pages/SecretForm'));
const Sites = lazy(() => import('./pages/Sites'));
const SiteDetail = lazy(() => import('./pages/SiteDetail'));
const SiteForm = lazy(() => import('./pages/SiteForm'));
const NotificationDetail = lazy(() => import('./pages/NotificationDetail'));
const NotificationForm = lazy(() => import('./pages/NotificationForm'));
const DeviceDetail = lazy(() => import('./pages/DeviceDetail'));
const DeviceForm = lazy(() => import('./pages/DeviceForm'));
const FileDetail = lazy(() => import('./pages/FileDetail'));
const SettingsBackends = lazy(() => import('./pages/SettingsBackends'));
const SettingsEnvironmentVariables = lazy(() => import('./pages/SettingsEnvironmentVariables'));
const SettingsMaintenance = lazy(() => import('./pages/SettingsMaintenance'));
const SettingsPlatformConfiguration = lazy(() => import('./pages/SettingsPlatformConfiguration'));
const SettingsConfigurationExchange = lazy(() => import('./pages/SettingsConfigurationExchange'));
const SettingsInventoryProviders = lazy(() => import('./pages/SettingsInventoryProviders'));
const SettingsPlugins = lazy(() => import('./pages/SettingsPlugins'));
const InventoryProviderDetail = lazy(() => import('./pages/InventoryProviderDetail'));
const InventoryProviderForm = lazy(() => import('./pages/InventoryProviderForm'));
const Settings = lazy(() => import('./pages/Settings'));
const SettingsOrganizations = lazy(() => import('./pages/SettingsOrganizations'));
const SettingsOrganizationDetail = lazy(() => import('./pages/SettingsOrganizationDetail'));
const SettingsOrganizationForm = lazy(() => import('./pages/SettingsOrganizationForm'));
const SettingsOrgMembers = lazy(() => import('./pages/SettingsOrgMembers'));
const SettingsIdpMappings = lazy(() => import('./pages/SettingsIdpMappings'));
const SettingsFileRepositories = lazy(() => import('./pages/SettingsFileRepositories'));
const FileRepositoryForm = lazy(() => import('./pages/FileRepositoryForm'));
const FileRepositoryDetail = lazy(() => import('./pages/FileRepositoryDetail'));
const Permissions = lazy(() => import('./pages/Permissions'));
const SettingsApiTokens = lazy(() => import('./pages/SettingsApiTokens'));
const ApiTokenCreate = lazy(() => import('./pages/ApiTokenCreate'));
const ApiTokenDetail = lazy(() => import('./pages/ApiTokenDetail'));
const SettingsBinaryArtifacts = lazy(() => import('./pages/SettingsBinaryArtifacts'));
const SecretBackendDetail = lazy(() => import('./pages/SecretBackendDetail'));
const SecretBackendForm = lazy(() => import('./pages/SecretBackendForm'));
const Variables = lazy(() => import('./pages/Variables'));
const VariableDetail = lazy(() => import('./pages/VariableDetail'));
const VariableForm = lazy(() => import('./pages/VariableForm'));
const WebhookDetail = lazy(() => import('./pages/WebhookDetail'));
const WebhookForm = lazy(() => import('./pages/WebhookForm'));
const GitRepositories = lazy(() => import('./pages/GitRepositories'));
const GitRepositoryDetail = lazy(() => import('./pages/GitRepositoryDetail'));
const GitRepositoryForm = lazy(() => import('./pages/GitRepositoryForm'));
const GitRepositoryBrowse = lazy(() => import('./pages/GitRepositoryBrowse'));
const RegistryCredentials = lazy(() => import('./pages/RegistryCredentials'));
const RegistryCredentialDetail = lazy(() => import('./pages/RegistryCredentialDetail'));
const RegistryCredentialForm = lazy(() => import('./pages/RegistryCredentialForm'));
const SettingsSshHostKeys = lazy(() => import('./pages/SettingsSshHostKeys'));
const SettingsTrustedCas = lazy(() => import('./pages/SettingsTrustedCas'));
const SettingsAuditStreaming = lazy(() => import('./pages/SettingsAuditStreaming'));
const TfStates = lazy(() => import('./pages/TfStates'));
const TfStateDetail = lazy(() => import('./pages/TfStateDetail'));
const ExtensionPage = lazy(() => import('./pages/ExtensionPage'));
const SettingsExtensions = lazy(() => import('./pages/SettingsExtensions'));
const PlatformGitProfileFormPage = lazy(
  () => import('./pages/SettingsConfigurationExchange/PlatformGitProfileFormPage'),
);
const PlatformGitProfileDetailPage = lazy(
  () => import('./pages/SettingsConfigurationExchange/PlatformGitProfileDetailPage'),
);

// Loading fallback component
function PageLoader() {
  return (
    <div className="flex items-center justify-center h-64">
      <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
    </div>
  );
}

/**
 * Root layout rendered by the data router. Wraps all routes with auth,
 * shell chrome, suspense boundary, and global overlays.
 */
export function RootLayout() {
  return (
    <RequireAuth>
      <AppShell>
        <OrgLinkNotice />
        <Suspense fallback={<PageLoader />}>
          <Outlet />
        </Suspense>

        {/* Toast notifications */}
        <Toaster position="bottom-right" richColors closeButton />
      </AppShell>
    </RequireAuth>
  );
}

/** Route definitions consumed by createBrowserRouter in main.tsx */
export const routeChildren: RouteObject[] = [
  { index: true, element: <Navigate to="/home" replace /> },
  { path: 'home', element: <Home /> },
  { path: 'flows', element: <Flows /> },
  {
    path: 'flows/new',
    element: (
      <RequirePermission method="POST" path="/flows">
        <FlowGraphPage />
      </RequirePermission>
    ),
  },
  { path: 'flows/:flowId', element: <FlowDetail /> },
  {
    path: 'flows/:flowId/edit',
    element: (
      <RequirePermission method="PUT" path="/flows/{flow_id}">
        <FlowGraphPage />
      </RequirePermission>
    ),
  },
  { path: 'runs', element: <Runs /> },
  {
    path: 'runs/new',
    element: (
      <RequirePermission method="POST" path="/runs">
        <RunFlowForm />
      </RequirePermission>
    ),
  },
  { path: 'runs/:runId', element: <RunDetail /> },
  { path: 'triggers', element: <Navigate to="/triggers/schedules" replace /> },
  { path: 'triggers/schedules', element: <Triggers /> },
  { path: 'triggers/webhooks', element: <Triggers /> },
  { path: 'schedules', element: <Navigate to="/triggers/schedules" replace /> },
  {
    path: 'schedules/new',
    element: (
      <RequirePermission method="POST" path="/schedules">
        <ScheduleForm />
      </RequirePermission>
    ),
  },
  { path: 'schedules/:scheduleId', element: <ScheduleDetail /> },
  {
    path: 'schedules/:scheduleId/edit',
    element: (
      <RequirePermission method="PATCH" path="/schedules/{schedule_id}">
        <ScheduleForm />
      </RequirePermission>
    ),
  },
  {
    path: 'schedules/:scheduleId/duplicate',
    element: (
      <RequirePermission method="POST" path="/schedules">
        <ScheduleForm />
      </RequirePermission>
    ),
  },
  { path: 'approvals', element: <Approvals /> },
  { path: 'notifications', element: <Notifications /> },
  {
    path: 'notifications/new',
    element: (
      <RequirePermission method="POST" path="/notifications/destinations">
        <NotificationForm />
      </RequirePermission>
    ),
  },
  { path: 'notifications/:notificationId', element: <NotificationDetail /> },
  {
    path: 'notifications/:notificationId/edit',
    element: (
      <RequirePermission method="PATCH" path="/notifications/destinations/{destination_id}">
        <NotificationForm />
      </RequirePermission>
    ),
  },
  {
    path: 'notifications/:notificationId/duplicate',
    element: (
      <RequirePermission method="POST" path="/notifications/destinations">
        <NotificationForm />
      </RequirePermission>
    ),
  },
  { path: 'webhooks', element: <Navigate to="/triggers/webhooks" replace /> },
  {
    path: 'webhooks/new',
    element: (
      <RequirePermission method="POST" path="/webhooks">
        <WebhookForm />
      </RequirePermission>
    ),
  },
  { path: 'webhooks/:webhookId', element: <WebhookDetail /> },
  {
    path: 'webhooks/:webhookId/edit',
    element: (
      <RequirePermission method="PATCH" path="/webhooks/{webhook_id}">
        <WebhookForm />
      </RequirePermission>
    ),
  },
  {
    path: 'webhooks/:webhookId/duplicate',
    element: (
      <RequirePermission method="POST" path="/webhooks">
        <WebhookForm />
      </RequirePermission>
    ),
  },
  { path: 'git-repositories', element: <GitRepositories /> },
  {
    path: 'git-repositories/new',
    element: (
      <RequirePermission method="POST" path="/git-repositories">
        <GitRepositoryForm />
      </RequirePermission>
    ),
  },
  { path: 'git-repositories/:repoId', element: <GitRepositoryDetail /> },
  {
    path: 'git-repositories/:repoId/edit',
    element: (
      <RequirePermission method="PATCH" path="/git-repositories/{repo_id}">
        <GitRepositoryForm />
      </RequirePermission>
    ),
  },
  { path: 'git-repositories/:repoId/browse', element: <GitRepositoryBrowse /> },
  { path: 'tf-states', element: <TfStates /> },
  { path: 'tf-states/:name', element: <TfStateDetail /> },
  { path: 'binary-artifacts', element: <SettingsBinaryArtifacts /> },
  { path: 'sites', element: <Sites /> },
  {
    path: 'sites/new',
    element: (
      <RequirePermission method="POST" path="/sites">
        <SiteForm />
      </RequirePermission>
    ),
  },
  { path: 'sites/:siteId', element: <SiteDetail /> },
  {
    path: 'sites/:siteId/edit',
    element: (
      <RequirePermission method="PATCH" path="/sites/{site_id}">
        <SiteForm />
      </RequirePermission>
    ),
  },
  {
    path: 'sites/:siteId/duplicate',
    element: (
      <RequirePermission method="POST" path="/sites">
        <SiteForm />
      </RequirePermission>
    ),
  },
  { path: 'devices', element: <Devices /> },
  {
    path: 'devices/new',
    element: (
      <RequirePermission method="POST" path="/devices">
        <DeviceForm />
      </RequirePermission>
    ),
  },
  { path: 'devices/:deviceId', element: <DeviceDetail /> },
  {
    path: 'devices/:deviceId/edit',
    element: (
      <RequirePermission method="PUT" path="/devices/{device_id}">
        <DeviceForm />
      </RequirePermission>
    ),
  },
  {
    path: 'devices/:deviceId/duplicate',
    element: (
      <RequirePermission method="POST" path="/devices">
        <DeviceForm />
      </RequirePermission>
    ),
  },
  // Bare /inventory is the menu's Objects entry; it redirects to the first synced
  // type. Every /inventory/<type> deep link a provider page or a bookmark holds keeps
  // working, which is why the type stays in the path rather than moving to a query.
  { path: 'inventory', element: <InventoryObjectList /> },
  { path: 'inventory/:objectType', element: <InventoryObjectList /> },
  {
    path: 'inventory/:objectType/:objectId',
    element: <InventoryObjectDetail />,
  },
  { path: 'secrets', element: <Secrets /> },
  {
    path: 'secrets/new',
    element: (
      <RequirePermission method="POST" path="/secrets">
        <SecretForm />
      </RequirePermission>
    ),
  },
  { path: 'secrets/:secretId', element: <SecretDetail /> },
  {
    path: 'secrets/:secretId/edit',
    element: (
      <RequirePermission method="PATCH" path="/secrets/{secret_id}">
        <SecretForm />
      </RequirePermission>
    ),
  },
  { path: 'file-repositories', element: <FileRepositories /> },
  { path: 'file-repositories/files/:fileId', element: <FileDetail /> },
  { path: 'settings', element: <Settings /> },
  { path: 'settings/organizations', element: <SettingsOrganizations /> },
  {
    path: 'settings/organizations/new',
    element: (
      <RequirePermission method="POST" path="/orgs">
        <SettingsOrganizationForm />
      </RequirePermission>
    ),
  },
  {
    path: 'settings/organizations/:orgRef',
    element: <SettingsOrganizationDetail />,
  },
  {
    path: 'settings/organizations/:orgRef/edit',
    element: (
      <RequirePermission method="PATCH" path="/orgs/{org_ref}">
        <SettingsOrganizationForm />
      </RequirePermission>
    ),
  },
  {
    path: 'settings/organizations/:orgRef/members',
    element: <SettingsOrgMembers />,
  },
  {
    path: 'settings/organizations/:orgRef/idp-mappings',
    element: <SettingsIdpMappings />,
  },
  { path: 'settings/backends', element: <SettingsBackends /> },
  { path: 'settings/file-repositories', element: <SettingsFileRepositories /> },
  {
    path: 'settings/file-repositories/new',
    element: (
      <RequirePermission method="POST" path="/file-repositories">
        <FileRepositoryForm />
      </RequirePermission>
    ),
  },
  {
    path: 'settings/file-repositories/:repoId',
    element: <FileRepositoryDetail />,
  },
  {
    path: 'settings/file-repositories/:repoId/edit',
    element: (
      <RequirePermission method="PATCH" path="/file-repositories/{file_repository_id}">
        <FileRepositoryForm />
      </RequirePermission>
    ),
  },
  { path: 'settings/audit-log', element: <AuditLog /> },
  {
    path: 'settings/configuration-exchange/platform-git/new',
    element: <PlatformGitProfileFormPage />,
  },
  {
    path: 'settings/configuration-exchange/platform-git/:profileId',
    element: <PlatformGitProfileDetailPage />,
  },
  {
    path: 'settings/configuration-exchange/platform-git/:profileId/edit',
    element: <PlatformGitProfileFormPage />,
  },
  {
    path: 'settings/configuration-exchange',
    element: <SettingsConfigurationExchange />,
  },
  {
    path: 'settings/inventory-providers',
    element: <SettingsInventoryProviders />,
  },
  { path: 'settings/plugins', element: <SettingsPlugins /> },
  { path: 'settings/extensions', element: <SettingsExtensions /> },
  {
    path: 'settings/inventory-providers/new',
    element: (
      <RequirePermission method="POST" path="/inventory/providers">
        <InventoryProviderForm />
      </RequirePermission>
    ),
  },
  {
    path: 'settings/inventory-providers/:providerId',
    element: <InventoryProviderDetail />,
  },
  {
    path: 'settings/inventory-providers/:providerId/edit',
    element: (
      <RequirePermission method="PATCH" path="/inventory/providers/{provider_id}">
        <InventoryProviderForm />
      </RequirePermission>
    ),
  },
  { path: 'settings/permissions', element: <Permissions /> },
  { path: 'settings/api-tokens', element: <SettingsApiTokens /> },
  { path: 'settings/api-tokens/new', element: <ApiTokenCreate /> },
  { path: 'settings/api-tokens/:tokenId', element: <ApiTokenDetail /> },
  { path: 'settings/registry-credentials', element: <RegistryCredentials /> },
  {
    path: 'settings/registry-credentials/new',
    element: (
      <RequirePermission method="POST" path="/registry-credentials">
        <RegistryCredentialForm />
      </RequirePermission>
    ),
  },
  {
    path: 'settings/registry-credentials/:credentialId',
    element: <RegistryCredentialDetail />,
  },
  {
    path: 'settings/registry-credentials/:credentialId/edit',
    element: (
      <RequirePermission method="PATCH" path="/registry-credentials/{credential_id}">
        <RegistryCredentialForm />
      </RequirePermission>
    ),
  },
  { path: 'settings/ssh-host-keys', element: <SettingsSshHostKeys /> },
  { path: 'settings/trusted-cas', element: <SettingsTrustedCas /> },
  { path: 'settings/audit-streaming', element: <SettingsAuditStreaming /> },
  // Binary Artifacts moved from Settings to the Artifacts group; the old address still works.
  {
    path: 'settings/binary-artifacts',
    element: <Navigate to="/binary-artifacts" replace />,
  },
  {
    path: 'settings/environment-variables',
    element: <SettingsEnvironmentVariables />,
  },
  { path: 'settings/maintenance', element: <SettingsMaintenance /> },
  {
    path: 'settings/platform-configuration',
    element: <SettingsPlatformConfiguration />,
  },
  {
    path: 'settings/backends/new',
    element: (
      <RequirePermission method="POST" path="/settings/secrets-backends">
        <SecretBackendForm />
      </RequirePermission>
    ),
  },
  { path: 'settings/backends/:backendId', element: <SecretBackendDetail /> },
  {
    path: 'settings/backends/:backendId/edit',
    element: (
      <RequirePermission method="PATCH" path="/settings/secrets-backends/{backend_id}">
        <SecretBackendForm />
      </RequirePermission>
    ),
  },
  { path: 'variables', element: <Variables /> },
  {
    path: 'variables/new',
    element: (
      <RequirePermission method="POST" path="/variables">
        <VariableForm />
      </RequirePermission>
    ),
  },
  { path: 'variables/:variableId', element: <VariableDetail /> },
  {
    path: 'variables/:variableId/edit',
    element: (
      <RequirePermission method="PATCH" path="/variables/{variable_id}">
        <VariableForm />
      </RequirePermission>
    ),
  },
  {
    path: 'variables/:variableId/duplicate',
    element: (
      <RequirePermission method="POST" path="/variables">
        <VariableForm />
      </RequirePermission>
    ),
  },
  { path: 'audit-log', element: <Navigate to="/settings/audit-log" replace /> },
  // An enabled extension's pages, described as data and drawn by one page.
  { path: 'x/:extensionId/:pageId', element: <ExtensionPage /> },
  { path: '*', element: <NotFound /> },
];
