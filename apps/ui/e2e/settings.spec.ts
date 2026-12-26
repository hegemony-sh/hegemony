// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import type {
  ActionOverrideDeleteResponse,
  ActionOverrideUpsertRequest,
  ActionOverrideUpsertResponse,
  ActionRow,
  PermissionRow,
  PlatformSyncProfileRead,
  PlatformSyncResourceFamily,
} from '../src/api/contract';
import { ROUTE_POLICIES, setupApiMocks } from './mocks/api';
import {
  AUDIT_DEVICE_ID,
  AUDIT_ENTRY_DEVICE_UPDATE,
  AUDIT_ENTRY_FLOW_UPDATE,
  AUDIT_ENTRY_SCHEDULED_RUN,
  getAllAuditLogEntries,
  platformSyncMockData,
  toPlatformSyncProfileListItem,
} from './mocks/factories';

async function waitForSettingsPage(page: Page) {
  await page.waitForURL('**/settings');
  const settingsMain = page.getByRole('main');

  await expect(settingsMain.getByRole('heading', { name: 'Settings', exact: true })).toBeVisible({
    timeout: 15000,
  });
  await expect(settingsMain.getByRole('link', { name: /^Secret Backends\b/ })).toBeVisible({
    timeout: 15000,
  });
  await expect(settingsMain.getByRole('link', { name: /^File Repositories\b/ })).toBeVisible({
    timeout: 15000,
  });
  await expect(settingsMain.getByRole('link', { name: /^Environment Variables\b/ })).toBeVisible({
    timeout: 15000,
  });
  await expect(settingsMain.getByRole('link', { name: /^Audit Log\b/ })).toBeVisible({
    timeout: 15000,
  });
  await expect(settingsMain.getByRole('link', { name: /^Maintenance Jobs\b/ })).toBeVisible({
    timeout: 15000,
  });
  await expect(settingsMain.getByRole('link', { name: /^Configuration Exchange\b/ })).toBeVisible({
    timeout: 15000,
  });
}

/**
 * Close the open tooltip and wait until it has left the page.
 *
 * Hovering straight from one trigger to the next leaves the first tooltip open
 * until the second opens, and Radix keeps it mounted while it fades out, so for
 * a moment `getByRole('tooltip')` matches both and the strict lookup fails.
 */
async function closeTooltip(page: Page) {
  await page.keyboard.press('Escape');
  await expect(page.getByRole('tooltip')).toHaveCount(0);
}

interface ActionOverrideMocks {
  /** JSON bodies of PUT /api/settings/permissions/actions/override, in order. */
  upsertBodies: ActionOverrideUpsertRequest[];
  /** Request URLs of DELETE /api/settings/permissions/actions/override, in order. */
  deleteUrls: string[];
}

/**
 * Stateful mock of the action-override endpoints on top of setupApiMocks.
 *
 * Keeps one override slot for `device:view`: PUT stores it, DELETE clears it,
 * and the action/route list endpoints reflect it (source `override` on the
 * action row, `action_override` on its route row) so the page's reload after
 * a save or reset shows the new state.
 */
async function mockActionOverrideState(
  page: Page,
  options: { overridden?: boolean; routeOverrideCount?: number } = {},
): Promise<ActionOverrideMocks> {
  const OVERRIDE_ID = '0d3a2f4e-1c4b-4c8e-9f3a-5b6c7d8e9f01';
  const UPDATED_AT = '2026-03-01T12:00:00Z';
  const UPDATED_BY = 'admin@example.com';
  let overridePolicy: string | null = options.overridden ? 'operator' : null;
  const mocks: ActionOverrideMocks = { upsertBodies: [], deleteUrls: [] };

  const overrideMeta = () =>
    overridePolicy
      ? {
          source: 'override' as const,
          is_overridden: true,
          override_id: OVERRIDE_ID,
          updated_at: UPDATED_AT,
          updated_by: UPDATED_BY,
        }
      : {
          source: 'default' as const,
          is_overridden: false,
          override_id: null,
          updated_at: null,
          updated_by: null,
        };

  const actionRows = (): ActionRow[] => [
    {
      action: 'device:view',
      resource: 'device',
      verb: 'view',
      description: 'Read devices and their details.',
      default_policy: 'viewer',
      policy: overridePolicy ?? 'viewer',
      editable: true,
      assignable_policies: ROUTE_POLICIES,
      routes: ['GET /api/v1/devices'],
      route_override_count: options.routeOverrideCount ?? 0,
      step_up_editable: false,
      ...overrideMeta(),
    },
    {
      action: 'device:manage',
      resource: 'device',
      verb: 'manage',
      description: 'Create, update and delete devices.',
      default_policy: 'operator',
      policy: 'operator',
      source: 'default',
      is_overridden: false,
      editable: true,
      assignable_policies: ROUTE_POLICIES,
      routes: ['POST /api/v1/devices'],
      route_override_count: 0,
      step_up_editable: false,
      override_id: null,
      updated_at: null,
      updated_by: null,
    },
  ];

  const routeRows = (): PermissionRow[] => [
    {
      method: 'GET',
      path: '/api/v1/devices',
      action: 'device:view',
      policy: overridePolicy ?? 'viewer',
      yaml_default_policy: 'viewer',
      inherited_policy: overridePolicy ?? 'viewer',
      assignable_policies: ROUTE_POLICIES,
      // A route inherits the action override: it is not itself overridden, so
      // it cannot be reset on the Routes tab.
      source: overridePolicy ? 'action_override' : 'default',
      is_overridden: false,
      editable: true,
      override_id: null,
      updated_at: overridePolicy ? UPDATED_AT : null,
      updated_by: overridePolicy ? UPDATED_BY : null,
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
  ];

  // Registered after setupApiMocks, so these take precedence over its GET
  // handlers for the same URLs.
  await page.route('**/api/settings/permissions/actions', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fulfill({ status: 405, json: { detail: 'Method Not Allowed' } });
      return;
    }
    const items = actionRows();
    await route.fulfill({
      status: 200,
      json: { items, total: items.length, override_count: overridePolicy ? 1 : 0 },
    });
  });
  await page.route('**/api/settings/permissions', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fulfill({ status: 405, json: { detail: 'Method Not Allowed' } });
      return;
    }
    const items = routeRows();
    await route.fulfill({ status: 200, json: { items, total: items.length, override_count: 0 } });
  });
  await page.route('**/api/settings/permissions/actions/override**', async (route) => {
    const request = route.request();
    if (request.method() === 'PUT') {
      const body = request.postDataJSON() as ActionOverrideUpsertRequest;
      mocks.upsertBodies.push(body);
      const previous = overridePolicy ?? 'viewer';
      overridePolicy = body.policy;
      const json: ActionOverrideUpsertResponse = {
        action: body.action,
        policy: body.policy,
        previous_policy: previous,
        override_id: OVERRIDE_ID,
        updated_at: UPDATED_AT,
      };
      await route.fulfill({ status: 200, json });
      return;
    }
    if (request.method() === 'DELETE') {
      mocks.deleteUrls.push(request.url());
      overridePolicy = null;
      const json: ActionOverrideDeleteResponse = {
        action: 'device:view',
        reverted_to_policy: 'viewer',
      };
      await route.fulfill({ status: 200, json });
      return;
    }
    await route.fulfill({ status: 405, json: { detail: 'Method Not Allowed' } });
  });

  return mocks;
}

test.describe('Settings and Secrets Smoke @smoke', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('keeps Settings highlighted for settings child routes', async ({ page }) => {
    await page.goto('/settings/backends/new');
    await page.waitForURL('**/settings/backends/new');

    await expect(page.getByRole('link', { name: /^Settings\b/ })).toHaveAttribute(
      'aria-current',
      'page',
    );
    await expect(page.getByRole('link', { name: /^Git Repositories\b/ })).not.toHaveAttribute(
      'aria-current',
      'page',
    );
  });

  test('the hub shows a restricted caller only the pages they may open', async ({ page }) => {
    // The default capabilities mock is empty (every route allowed). Register a
    // denying one after it so it wins: a viewer-like caller who may read file
    // repositories and registry credentials but no platform settings.
    const allowed = new Set([
      'GET /orgs',
      'GET /file-repositories',
      'GET /registry-credentials',
      'GET /settings/secrets-backends',
    ]);
    const settingsRoutes = [
      'GET /orgs',
      'GET /settings/secrets-backends',
      'GET /settings/permissions',
      'GET /api-tokens',
      'GET /registry-credentials',
      'GET /settings/environment-variables',
      'GET /settings/platform-configuration',
      'GET /settings/maintenance/jobs',
      'GET /audit-logs',
      'GET /inventory/providers',
      'GET /settings/plugins',
      'GET /config-exchange/schema',
      'GET /file-repositories',
      // The mutations behind the pages' controls, all refused to this caller.
      'POST /settings/secrets-backends',
      'PATCH /settings/secrets-backends/{backend_id}',
      'DELETE /settings/secrets-backends/{backend_id}',
      'POST /file-repositories',
      'PATCH /file-repositories/{file_repository_id}',
      'DELETE /file-repositories/{file_repository_id}',
    ];
    await page.route('**/api/auth/capabilities', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        json: {
          items: settingsRoutes.map((key) => {
            const [method, path] = key.split(' ');
            const scope = /^\/(file-repositories|registry-credentials)\b/.test(path)
              ? 'org'
              : 'platform';
            return { method, path, policy: 'admin', allowed: allowed.has(key), scope };
          }),
        },
      });
    });

    await page.goto('/settings');
    await page.waitForURL('**/settings');
    const settingsMain = page.getByRole('main');
    await expect(settingsMain.getByRole('heading', { name: 'Settings', exact: true })).toBeVisible({
      timeout: 15000,
    });

    await expect(settingsMain.getByRole('link', { name: /^Organizations\b/ })).toBeVisible();
    await expect(settingsMain.getByRole('link', { name: /^Secret Backends\b/ })).toBeVisible();
    await expect(settingsMain.getByRole('link', { name: /^File Repositories\b/ })).toBeVisible();
    await expect(settingsMain.getByRole('link', { name: /^Registry Credentials\b/ })).toBeVisible();
    await expect(settingsMain.getByRole('link', { name: /^Audit Log\b/ })).toHaveCount(0);
    await expect(settingsMain.getByRole('link', { name: /^Permissions\b/ })).toHaveCount(0);
    await expect(settingsMain.getByRole('link', { name: /^API Tokens\b/ })).toHaveCount(0);
    await expect(settingsMain.getByRole('link', { name: /^Maintenance Jobs\b/ })).toHaveCount(0);
    await expect(settingsMain.getByRole('link', { name: /^Platform Configuration\b/ })).toHaveCount(
      0,
    );

    // The pages the hub links to apply the same capabilities: the read-only
    // list opens, and the mutations are locked rather than failing with 403.
    await settingsMain.getByRole('link', { name: /^Secret Backends\b/ }).click();
    await page.waitForURL('**/settings/backends');
    await expect(page.getByRole('heading', { name: 'Secret Backends', exact: true })).toBeVisible();
    const addBackend = page.getByRole('button', { name: /Add Backend/ });
    await expect(addBackend).toBeDisabled();
    // Secret backends are platform-scoped: the lock must ask for the
    // platform-wide role, not for an organization role the caller may hold.
    // (A disabled button takes no pointer events; its wrapper drives the tooltip.)
    await addBackend.locator('..').hover();
    await expect(page.getByRole('tooltip')).toHaveText(
      'Requires the platform-wide “admin” role; organization roles do not apply here.',
    );

    await page.goto('/settings/file-repositories');
    await page.waitForURL('**/settings/file-repositories');
    await expect(
      page.getByRole('heading', { name: 'File Repositories', exact: true }),
    ).toBeVisible();
    const addRepository = page.getByRole('button', { name: /Add Repository/ });
    await expect(addRepository).toBeDisabled();
    // File repositories are org-scoped, so here the organization role is the one to ask for.
    await addRepository.locator('..').hover();
    await expect(page.getByRole('tooltip')).toHaveText(
      'Requires the “admin” role in this organization.',
    );
  });

  test('the hub groups pages into sections and badges only the Platform section', async ({
    page,
  }) => {
    await page.goto('/settings');
    await waitForSettingsPage(page);
    const main = page.getByRole('main');

    const sections: Record<string, string[]> = {
      'Organization & access': [
        'Organizations',
        'API Tokens',
        'Audit Log',
        'Configuration Exchange',
      ],
      'Connections & trust': [
        'Registry Credentials',
        'SSH Host Keys',
        'Trusted CAs',
        'Inventory Providers',
        'File Repositories',
      ],
      Platform: [
        'Secret Backends',
        'Permissions',
        'Platform Configuration',
        'Environment Variables',
        'Maintenance Jobs',
        'Installed Plugins',
        'Extensions',
      ],
      Tools: ['API Docs'],
    };
    await expect(main.getByRole('heading', { level: 2 })).toHaveText(Object.keys(sections));

    for (const [title, tiles] of Object.entries(sections)) {
      const section = main.getByRole('region', { name: title, exact: true });
      for (const tile of tiles) {
        const name = new RegExp(`^${tile}\\b`);
        await expect(section.getByRole('link', { name })).toBeVisible();
      }
      // Org-scoped and mixed pages carry no Global badge; the Platform section
      // carries exactly one, on its heading rather than on every tile.
      await expect(section.getByText('Global', { exact: true })).toHaveCount(
        title === 'Platform' ? 1 : 0,
      );
    }
  });

  test('the hub hides the Platform section from a caller with no platform pages', async ({
    page,
  }) => {
    const denied = [
      'GET /settings/secrets-backends',
      'GET /settings/permissions',
      'GET /settings/platform-configuration',
      'GET /settings/environment-variables',
      'GET /settings/maintenance/jobs',
      'GET /settings/plugins',
      'GET /settings/extensions',
      'GET /settings/audit-sinks',
    ];
    await page.route('**/api/auth/capabilities', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        json: {
          items: denied.map((key) => {
            const [method, path] = key.split(' ');
            return { method, path, policy: 'admin', allowed: false, scope: 'platform' };
          }),
        },
      });
    });

    await page.goto('/settings');
    await page.waitForURL('**/settings');
    const main = page.getByRole('main');
    await expect(main.getByRole('heading', { name: 'Connections & trust' })).toBeVisible({
      timeout: 15000,
    });
    await expect(main.getByRole('heading', { name: 'Organization & access' })).toBeVisible();
    await expect(main.getByRole('heading', { name: 'Platform', exact: true })).toHaveCount(0);
    await expect(main.getByText('Global', { exact: true })).toHaveCount(0);
  });

  test('settings list and backend detail route load', async ({ page }) => {
    await page.goto('/settings');
    await waitForSettingsPage(page);

    // Navigate to backends via the Settings hub tile
    await page
      .getByRole('main')
      .getByRole('link', { name: /^Secret Backends\b/ })
      .click();
    await page.waitForURL('**/settings/backends');

    await expect(page.getByText('Internal OpenBao')).toBeVisible();

    const row = page.locator('tr').filter({ hasText: 'Internal OpenBao' }).first();
    await row.click();

    await page.waitForURL('**/settings/backends/*');
    await expect(page.getByRole('heading', { name: 'Secret Backend' })).toBeVisible();
    await expect(page.getByText('Internal OpenBao').first()).toBeVisible();
    await expect(page.getByText('Reference Prefix')).toBeVisible();

    // Backend contents browser: root entries load, folders drill down.
    await expect(page.getByText('Browse Items', { exact: true })).toBeVisible();
    await expect(page.getByText('shared-token', { exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'orgs' }).click();
    await expect(page.getByText('db-password', { exact: true })).toBeVisible();
  });

  test('settings shows Keycloak management login link when issuer is configured @smoke', async ({
    page,
  }) => {
    await page.route('**/api/auth/config', async (route) => {
      if (route.request().method() === 'GET') {
        await route.fulfill({
          status: 200,
          json: {
            auth_enabled: false,
            issuer: 'http://localhost:8081/realms/hegemony',
            client_id: 'hegemony-ui',
            audience: 'hegemony-api',
          },
        });
      } else {
        await route.fallback();
      }
    });

    await page.goto('/settings');
    await waitForSettingsPage(page);

    const keycloakManagementLink = page
      .getByRole('main')
      .getByRole('link', { name: /^Keycloak Management\b/ });

    await expect(keycloakManagementLink).toBeVisible();
    await expect(keycloakManagementLink).toHaveAttribute('href', 'http://localhost:8081/admin/');
    await expect(keycloakManagementLink).toHaveAttribute('target', '_blank');
    await expect(keycloakManagementLink).toHaveAttribute('rel', /noopener/);
    await expect(keycloakManagementLink).toHaveAttribute('rel', /noreferrer/);
  });

  test('settings hides Keycloak management link when issuer is unavailable', async ({ page }) => {
    await page.route('**/api/auth/config', async (route) => {
      if (route.request().method() === 'GET') {
        await route.fulfill({
          status: 200,
          json: {
            auth_enabled: false,
            client_id: 'hegemony-ui',
            audience: 'hegemony-api',
          },
        });
      } else {
        await route.fallback();
      }
    });

    await page.goto('/settings');
    await waitForSettingsPage(page);

    await expect(
      page.getByRole('main').getByRole('link', { name: /^Keycloak Management\b/ }),
    ).toHaveCount(0);
  });

  test('settings file repositories tile opens management page', async ({ page }) => {
    await page.goto('/settings');
    await waitForSettingsPage(page);

    await page.locator('a[href="/settings/file-repositories"]').click();
    await page.waitForURL('**/settings/file-repositories');

    await expect(page.getByRole('heading', { name: 'File Repositories', exact: true })).toBeVisible(
      { timeout: 15000 },
    );
    await expect(page.getByRole('button', { name: 'Open Files' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Add Repository' })).toBeVisible();
    await expect(page.getByText(/its own repositories and its own default/)).toBeVisible();
    const table = page.getByRole('table');
    await expect(table.getByText('Internal object storage')).toBeVisible();
    // The managed platform row and the shared-org row are badged.
    await expect(table.getByText('Managed', { exact: true })).toBeVisible();
    await expect(table.getByText('Golden Artifacts')).toBeVisible();
    await expect(table.getByText('Shared', { exact: true })).toBeVisible();
    await expect(table.getByText('Read-only')).toBeVisible();
  });

  test('file repository management: create, set default, delete', async ({ page }) => {
    await page.goto('/settings/file-repositories');
    await page.waitForURL('**/settings/file-repositories');
    await expect(page.getByRole('heading', { name: 'File Repositories', exact: true })).toBeVisible(
      { timeout: 15000 },
    );

    // Create a repository via the routed form (the endpoint prefills with the
    // platform endpoint from the existing rows).
    await page.getByRole('button', { name: 'Add Repository' }).click();
    await page.waitForURL('**/settings/file-repositories/new');
    await page.getByLabel(/^Name/).fill('Team Scratch');
    await page.getByLabel(/^Bucket/).fill('hegemony');
    await page.getByLabel('Prefix').fill('scratch');
    await expect(page.getByLabel(/Endpoint URL/)).toHaveValue('http://objectstore:9000');
    await page.getByRole('button', { name: 'Create Repository' }).click();

    // Creation lands on the detail page; go back to the list for row actions.
    await page.waitForURL(/\/settings\/file-repositories\/repo-\d+/);
    await page.goto('/settings/file-repositories');
    await page.waitForURL('**/settings/file-repositories');
    await expect(page.getByRole('table').getByText('Team Scratch')).toBeVisible();

    // Make it the default, then the managed row loses its Default chip.
    const scratchRow = page.getByRole('row', { name: /Team Scratch/ });
    await scratchRow.getByTitle(/default repository/).click();
    await expect(scratchRow.getByText('Default', { exact: true })).toBeVisible();

    // The managed row offers Set-default but no Edit/Delete.
    const managedRow = page.getByRole('row', { name: /Internal object storage/ });
    await expect(managedRow.getByTitle('Edit repository')).toHaveCount(0);
    await expect(managedRow.getByTitle('Delete repository')).toHaveCount(0);

    // The shared row has no actions at all.
    const sharedRow = page.getByRole('row', { name: /Golden Artifacts/ });
    await expect(sharedRow.getByText('Read-only')).toBeVisible();

    // Restore the managed repository as default, then delete the scratch one.
    await managedRow.getByTitle(/default repository/).click();
    await expect(managedRow.getByText('Default', { exact: true })).toBeVisible();
    await scratchRow.getByTitle('Delete repository').click();
    await page.getByRole('dialog').getByRole('button', { name: 'Delete', exact: true }).click();
    await expect(page.getByRole('table').getByText('Team Scratch')).toHaveCount(0);
  });

  test('binary artifacts page lists artifacts with their usage @smoke', async ({ page }) => {
    await page.route(/\/api\/binary-artifacts(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }

      await route.fulfill({
        status: 200,
        json: {
          items: [
            {
              id: '11111111-1111-4111-8111-111111111111',
              name: 'reports/output.bin',
              content_type: 'application/octet-stream',
              size_bytes: 2048,
              sha256: 'a'.repeat(64),
              created_at: '2026-06-04T10:00:00Z',
              run_id: '22222222-2222-4222-8222-222222222222',
              run_name: 'nightly-run',
              run_deleted: false,
              content_deleted: false,
              content_deleted_at: null,
            },
          ],
          total: 1,
          page: 1,
          per_page: 50,
          total_pages: 1,
          total_size_bytes: 2048,
        },
      });
    });

    // The page moved from the Settings hub to the Artifacts group; the old
    // address redirects there.
    await page.goto('/settings/binary-artifacts');
    // '**/binary-artifacts' would match the old address too; wait for the redirect itself.
    await page.waitForURL((url) => url.pathname === '/binary-artifacts');

    await expect(page.getByRole('heading', { name: 'Binary Artifacts', exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByText('Total usage:')).toBeVisible();
    await expect(page.getByText('reports/output.bin')).toBeVisible();
    await expect(page.getByRole('link', { name: 'nightly-run' })).toHaveAttribute(
      'href',
      '/runs/22222222-2222-4222-8222-222222222222',
    );
    await expect(page.getByText('available', { exact: true })).toBeVisible();
  });

  test('binary artifacts table supports filtering and sorting', async ({ page }) => {
    const artifacts = [
      {
        id: '11111111-1111-4111-8111-111111111111',
        name: 'zeta-report.bin',
        content_type: 'application/octet-stream',
        size_bytes: 2048,
        sha256: 'a'.repeat(64),
        created_at: '2026-06-04T10:00:00Z',
        run_id: '22222222-2222-4222-8222-222222222222',
        run_name: 'nightly-run',
        run_deleted: false,
        content_deleted: false,
        content_deleted_at: null,
      },
      {
        id: '33333333-3333-4333-8333-333333333333',
        name: 'alpha-report.bin',
        content_type: 'application/octet-stream',
        size_bytes: 1024,
        sha256: 'b'.repeat(64),
        created_at: '2026-06-03T10:00:00Z',
        run_id: '44444444-4444-4444-8444-444444444444',
        run_name: 'daily-run',
        run_deleted: false,
        content_deleted: false,
        content_deleted_at: null,
      },
    ];

    await page.route(/\/api\/binary-artifacts(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }

      const url = new URL(route.request().url());
      const sortBy = url.searchParams.get('sort_by') ?? 'created';
      const sortDir = url.searchParams.get('sort_dir') ?? 'desc';
      const nameFilter = url.searchParams.get('filter_name')?.toLowerCase() ?? '';
      const rows = artifacts
        .filter((artifact) => artifact.name.toLowerCase().includes(nameFilter))
        .sort((left, right) => {
          const result =
            sortBy === 'size'
              ? left.size_bytes - right.size_bytes
              : sortBy === 'name'
                ? left.name.localeCompare(right.name)
                : left.created_at.localeCompare(right.created_at);
          return sortDir === 'asc' ? result : -result;
        });

      await route.fulfill({
        status: 200,
        json: {
          items: rows,
          total: rows.length,
          page: 1,
          per_page: 50,
          total_pages: rows.length > 0 ? 1 : 0,
          total_size_bytes: 3072,
        },
      });
    });

    await page.goto('/binary-artifacts');
    await page.waitForURL('**/binary-artifacts');

    await expect(page.getByRole('heading', { name: 'Binary Artifacts', exact: true })).toBeVisible({
      timeout: 15000,
    });

    await expect(page.getByPlaceholder('Filter').first()).toBeVisible();

    const nameHeader = page.getByRole('button', { name: /^Name$/ }).first();
    await nameHeader.click();
    await expect(page.locator('tbody tr').first()).toContainText('alpha-report.bin');

    await page.getByPlaceholder('Filter').first().fill('zeta');
    await expect(page.locator('tbody tr')).toHaveCount(1);
    await expect(page.locator('tbody tr').first()).toContainText('zeta-report.bin');

    await page.getByPlaceholder('Filter').first().fill('');
    await nameHeader.click();
    await expect(page.locator('tbody tr').first()).toContainText('zeta-report.bin');

    const sizeHeader = page.getByRole('button', { name: /^Size$/ }).first();
    await sizeHeader.click();
    await expect(page.locator('tbody tr').first()).toContainText('alpha-report.bin');
  });

  test('API token create/detail flow uses routed pages and one-time reveal @smoke', async ({
    page,
  }) => {
    await page.addInitScript(() => {
      Object.defineProperty(window, '__copiedToken', {
        value: '',
        writable: true,
        configurable: true,
      });
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: {
          writeText: async (text: string) => {
            (window as typeof window & { __copiedToken: string }).__copiedToken = text;
          },
        },
      });
    });

    const tokens: Array<{
      id: string;
      name: string;
      user_username: string;
      scopes: string[];
      display_prefix: string;
      expires_at: string | null;
      last_used_at: string | null;
      revoked_at: string | null;
      created_at: string;
    }> = [];

    await page.route(/\/api\/api-tokens(\?.*)?$/, async (route) => {
      const method = route.request().method();
      if (method === 'GET') {
        await route.fulfill({
          status: 200,
          json: {
            items: tokens,
            total: tokens.length,
            page: 1,
            per_page: 50,
            total_pages: 1,
          },
        });
        return;
      }

      if (method === 'POST') {
        const createdItem = {
          id: 'pat-1',
          name: 'Postman dev',
          user_username: 'dev',
          scopes: ['admin'],
          display_prefix: 'hegemony_pat_test',
          expires_at: null,
          last_used_at: null,
          revoked_at: null,
          created_at: '2026-06-05T10:00:00Z',
        };
        tokens.splice(0, tokens.length, createdItem);
        await route.fulfill({
          status: 201,
          json: {
            id: 'pat-1',
            issued_by_username: 'dev',
            name: 'Postman dev',
            user_username: 'dev',
            scopes: ['admin'],
            display_prefix: 'hegemony_pat_test',
            expires_at: null,
            last_used_at: null,
            revoked_at: null,
            created_at: '2026-06-05T10:00:00Z',
            token: 'e2e-copy-token-not-real',
          },
        });
        return;
      }

      await route.fallback();
    });

    await page.route(/\/api\/api-tokens\/pat-1$/, async (route) => {
      if (route.request().method() !== 'DELETE') {
        await route.fallback();
        return;
      }

      if (tokens[0]) {
        tokens[0] = {
          ...tokens[0],
          revoked_at: '2026-06-05T10:15:00Z',
        };
      }

      await route.fulfill({
        status: 200,
        json: { revoked: 1 },
      });
    });

    await page.goto('/settings/api-tokens');
    await page.waitForURL('**/settings/api-tokens');

    await expect(page.getByRole('heading', { name: 'API Tokens', exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('link', { name: /^Back to Settings$/ })).toHaveAttribute(
      'href',
      '/settings',
    );

    await page.getByRole('button', { name: 'New token' }).click();
    await page.waitForURL('**/settings/api-tokens/new');
    await expect(page.getByRole('heading', { name: /New API Token/ })).toBeVisible();

    const createButton = page.getByRole('button', { name: 'Create token' });
    await expect(createButton).toBeDisabled();

    await page.getByLabel('Name *').fill('Postman dev');
    await expect(createButton).toBeDisabled();

    await page.getByRole('combobox', { name: 'Scopes' }).click();
    await page.getByText('admin', { exact: true }).click();
    await page.keyboard.press('Escape');
    await expect(createButton).toBeEnabled();

    await createButton.click();

    await page.waitForURL('**/settings/api-tokens/pat-1');
    await expect(page.getByText('Postman dev')).toBeVisible();

    const revealDialog = page.getByRole('dialog', {
      name: 'Token created — copy it now',
    });
    await expect(revealDialog).toBeVisible({ timeout: 15000 });

    const doneButton = revealDialog.getByRole('button', { name: 'Done' });
    await expect(doneButton).toBeDisabled();

    await revealDialog.getByRole('button', { name: 'Copy to clipboard' }).click();
    await expect(
      revealDialog.getByText('Token copied to clipboard. You can close this dialog now.'),
    ).toBeVisible();
    await expect(doneButton).toBeEnabled();

    const copiedToken = await page.evaluate(
      () => (window as typeof window & { __copiedToken: string }).__copiedToken,
    );
    expect(copiedToken).toBe('e2e-copy-token-not-real');

    await doneButton.click();
    await expect(revealDialog).not.toBeVisible();
    await expect(page.getByText(/created and revoked, but not edited in place/i)).toBeVisible();
  });

  test('settings environment variables tile opens admin page', async ({ page }) => {
    await page.goto('/settings');
    await waitForSettingsPage(page);

    await page.locator('a[href="/settings/environment-variables"]').click();
    await page.waitForURL('**/settings/environment-variables');

    await expect(
      page.getByRole('heading', { name: 'Environment Variables', exact: true }),
    ).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole('link', { name: /^Back to Settings$/ })).toHaveAttribute(
      'href',
      '/settings',
    );
    await expect(page.getByText(/Names of environment variables/i)).toBeVisible();
  });

  test('platform configuration lists every setting and never reveals a secret', async ({
    page,
  }) => {
    await page.goto('/settings');
    await waitForSettingsPage(page);

    await page
      .getByRole('main')
      .getByRole('link', { name: /^Platform Configuration\b/ })
      .click();
    await page.waitForURL('**/settings/platform-configuration');

    const main = page.getByRole('main');
    await expect(
      main.getByRole('heading', { name: 'Platform Configuration', exact: true }),
    ).toBeVisible({ timeout: 15000 });
    await expect(main.getByText('4 of 4')).toBeVisible();

    // An editable value from the environment, with its default.
    const logLevel = main.getByRole('row').filter({ hasText: 'HEGEMONY_LOG_LEVEL' });
    await expect(logLevel.getByText('DEBUG', { exact: true })).toBeVisible();
    await expect(logLevel.getByText('Environment', { exact: true })).toBeVisible();
    await expect(logLevel.getByText('Editable', { exact: true })).toBeVisible();

    // Environment-only, with the reason, and the URL password as the API masked it.
    const databaseUrl = main.getByRole('row').filter({ hasText: 'HEGEMONY_DATABASE_URL' });
    await expect(databaseUrl.getByText('Environment only', { exact: true })).toBeVisible();
    await expect(databaseUrl.getByText(/before the platform can read its database/)).toBeVisible();
    await expect(databaseUrl.getByText(/hegemony:\*\*\*@db/)).toBeVisible();

    // A secret says only that it is set, with nothing to reveal it.
    const pepper = main.getByRole('row').filter({ hasText: 'HEGEMONY_PAT_PEPPER' });
    await expect(pepper.getByText('Set (hidden)', { exact: true })).toBeVisible();
    await expect(pepper.getByText('Secret', { exact: true })).toBeVisible();
    await expect(pepper.getByRole('button')).toHaveCount(0);

    await expect(
      main.getByRole('row').filter({ hasText: 'HEGEMONY_CORS_ORIGINS' }).getByText('Security'),
    ).toBeVisible();

    // Search and the not-at-default filter narrow the list.
    await main.getByRole('searchbox', { name: 'Search settings' }).fill('pepper');
    await expect(main.getByText('1 of 4')).toBeVisible();
    await main.getByRole('searchbox', { name: 'Search settings' }).fill('');
    await main.getByLabel('Only values not at their default').check();
    await expect(main.getByText('3 of 4')).toBeVisible();
    await expect(main.getByRole('row').filter({ hasText: 'HEGEMONY_CORS_ORIGINS' })).toHaveCount(0);
  });

  test('an editable setting is changed in a dialog, a security one only after confirming', async ({
    page,
  }) => {
    const puts: Array<{ url: string; body: unknown }> = [];
    page.on('request', (request) => {
      if (
        request.method() === 'PUT' &&
        request.url().includes('/settings/platform-configuration/')
      ) {
        puts.push({ url: request.url(), body: request.postDataJSON() });
      }
    });
    await page.goto('/settings/platform-configuration');
    const main = page.getByRole('main');
    await expect(main.getByText('4 of 4')).toBeVisible({ timeout: 15000 });

    // Environment-only settings offer no change.
    await expect(main.getByRole('button', { name: 'Change HEGEMONY_DATABASE_URL' })).toHaveCount(0);
    await expect(main.getByRole('button', { name: 'Change HEGEMONY_PAT_PEPPER' })).toHaveCount(0);

    await main.getByRole('button', { name: 'Change HEGEMONY_LOG_LEVEL' }).click();
    const dialog = page.getByRole('dialog');
    await dialog.getByLabel('New value').fill('WARNING');
    await dialog.getByRole('button', { name: 'Save' }).click();
    await expect(dialog).toBeHidden();
    expect(puts).toHaveLength(1);
    expect(puts[0].url).toContain('/settings/platform-configuration/log_level');
    expect(puts[0].body).toEqual({ value: 'WARNING' });

    await main.getByRole('button', { name: 'Change HEGEMONY_CORS_ORIGINS' }).click();
    await expect(dialog.getByText(/moves a security boundary/)).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Save' })).toBeDisabled();
    await dialog.getByLabel('I understand the risk').check();
    await expect(dialog.getByRole('button', { name: 'Save' })).toBeEnabled();
  });

  for (const [label, waiting, expected] of [
    [
      'a stored value',
      { environment_value: 300, stored_value: 600, updated_at: '2026-11-13T08:00:00Z' },
      '600',
    ],
    [
      'a reset',
      { source: 'environment', environment_value: 120, stored_value: null, updated_at: null },
      '120',
    ],
  ] as const) {
    test(`after ${label} waiting for a restart, the dialog starts from what the restart brings`, async ({
      page,
    }) => {
      await page.route('**/api/settings/platform-configuration', async (route) => {
        if (route.request().method() !== 'GET') return route.fallback();
        await route.fulfill({
          status: 200,
          json: {
            groups: [
              {
                id: 'workers',
                title: 'Workers',
                settings: [
                  {
                    key: 'container_sweep_interval_seconds',
                    env_var: 'HEGEMONY_CONTAINER_SWEEP_INTERVAL_SECONDS',
                    env_var_aliases: [],
                    type: 'int',
                    description: 'How often leftover containers are swept',
                    value: 300,
                    default: 300,
                    is_set: true,
                    differs_from_default: false,
                    source: 'database',
                    source_env_var: null,
                    secret: false,
                    editable: true,
                    env_only_reason: null,
                    security_sensitive: false,
                    restart_required: true,
                    pending_restart: true,
                    updated_by: null,
                    ...waiting,
                  },
                ],
              },
            ],
            overrides_fingerprint: '',
          },
        });
      });
      await page.goto('/settings/platform-configuration');
      const main = page.getByRole('main');
      await main
        .getByRole('button', { name: 'Change HEGEMONY_CONTAINER_SWEEP_INTERVAL_SECONDS' })
        .click({ timeout: 15000 });

      await expect(page.getByRole('dialog').getByLabel('New value')).toHaveValue(expected);
      await expect(page.getByRole('dialog').getByText(expected, { exact: true })).toBeVisible();
      await expect(page.getByRole('main').getByText(`after restart: ${expected}`)).toBeVisible();
    });
  }

  test('platform configuration waits for permissions and offers a retry when they fail', async ({
    page,
  }) => {
    let configRequests = 0;
    page.on('request', (request) => {
      if (request.url().includes('/api/settings/platform-configuration')) configRequests += 1;
    });
    await page.route('**/api/auth/capabilities', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({ status: 500, json: { detail: 'boom' } });
    });

    await page.goto('/settings/platform-configuration');

    const main = page.getByRole('main');
    await expect(main.getByText('Could not check your permissions.')).toBeVisible({
      timeout: 15000,
    });
    await expect(main.getByRole('button', { name: 'Retry' })).toBeVisible();
    expect(configRequests).toBe(0);
  });

  test('settings maintenance jobs tile opens read-only health page', async ({ page }) => {
    await page.goto('/settings');
    await waitForSettingsPage(page);

    await page
      .getByRole('main')
      .getByRole('link', { name: /^Maintenance Jobs\b/ })
      .click();
    await page.waitForURL('**/settings/maintenance');

    await expect(page.getByRole('heading', { name: 'Maintenance Jobs', exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('button', { name: /^Refresh$/ })).toBeVisible();
    await expect(
      page.getByText(/scheduler continues to call the internal tick endpoint/i),
    ).toBeVisible();
    await expect(page.getByText('Job health', { exact: true })).toBeVisible();
    await expect(page.getByText('Run Status Sync')).toBeVisible();
    await expect(page.getByText('Healthy', { exact: true })).toBeVisible();
    await expect(page.getByText('Failed', { exact: true })).toBeVisible();
    await expect(page.getByText('Stale running', { exact: true })).toBeVisible();
    await expect(page.locator('tr').filter({ hasText: 'run_event_pruning' })).toContainText(
      'Disabled',
    );
    await expect(page.getByText('notification backend unavailable')).toBeVisible();
    await expect(page.getByText('missing_workflows: 1')).toBeVisible();
    await expect(page.getByRole('link', { name: /^Settings\b/ })).toHaveAttribute(
      'aria-current',
      'page',
    );
  });

  test('settings audit log tile opens routed subpage', async ({ page }) => {
    await page.goto('/settings');
    await waitForSettingsPage(page);

    await page
      .getByRole('main')
      .getByRole('link', { name: /^Audit Log\b/ })
      .click();
    await page.waitForURL('**/settings/audit-log');

    await expect(page.getByRole('heading', { name: 'Audit Log', exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('link', { name: /^Back to Settings$/ })).toHaveAttribute(
      'href',
      '/settings',
    );
    await expect(page.getByRole('link', { name: /^Settings\b/ })).toHaveAttribute(
      'aria-current',
      'page',
    );
  });

  test('an auditor reads the audit log without the retention cleanup', async ({ page }) => {
    // An organization auditor's capabilities: the audit log's read routes are
    // open in the active organization; its platform-wide cleanup is not.
    const auditReads = [
      '/audit-logs',
      '/audit-logs/filter-options',
      '/audit-logs/stats',
      '/audit-logs/{audit_id}',
      '/audit-logs/resource/{resource_type}/{resource_id}',
    ];
    await page.route('**/api/auth/capabilities', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        json: {
          items: [
            ...auditReads.map((path) => ({
              method: 'GET',
              path,
              policy: 'auditor',
              allowed: true,
              scope: 'org',
            })),
            {
              method: 'POST',
              path: '/audit-logs/cleanup',
              policy: 'admin',
              allowed: false,
              scope: 'platform',
            },
          ],
        },
      });
    });

    await page.goto('/settings');
    await page.waitForURL('**/settings');
    const tile = page.getByRole('main').getByRole('link', { name: /^Audit Log\b/ });
    await expect(tile).toBeVisible({ timeout: 15000 });
    await tile.click();
    await page.waitForURL('**/settings/audit-log');
    await expect(page.getByRole('heading', { name: 'Audit Log', exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByTestId('audit-time').first()).toBeVisible();

    await page.getByRole('button', { name: 'Stats', exact: true }).click();
    await expect(page.getByText('Total Entries')).toBeVisible();
    await expect(page.getByRole('button', { name: /Run Cleanup/ })).toHaveCount(0);
  });

  test('audit log answers who, what, when in every row @smoke', async ({ page }) => {
    await page.goto('/settings/audit-log');
    await expect(page.getByRole('heading', { name: 'Audit Log', exact: true })).toBeVisible({
      timeout: 15000,
    });

    // Time carries seconds; the object is named and linked; the change is summarised.
    const firstTime = page.getByTestId('audit-time').first();
    await expect(firstTime).toHaveText(/\d{2}:\d{2}:\d{2} UTC/);
    const objectLink = page.getByTestId('audit-object-link').first();
    await expect(objectLink).toHaveText('core-router-01');
    await expect(objectLink).toHaveAttribute('href', `/devices/${AUDIT_DEVICE_ID}`);
    await expect(page.getByTestId('audit-changes').first()).toHaveText('2 fields: hostname, tags');
    await expect(page.getByTestId('audit-auth-badge').first()).toHaveText('Access token');
    await expect(page.getByText('System (scheduler)')).toBeVisible();
    await expect(page.getByText('Platform', { exact: true }).first()).toBeVisible();
  });

  test('audit log links each object to its own page', async ({ page }) => {
    // Object types whose detail pages do not sit at /<type>s/<id>.
    const objects = [
      {
        type: 'stored_file',
        id: 'file-1',
        name: 'audit-file',
        href: '/file-repositories/files/file-1',
      },
      {
        type: 'file_repository',
        id: 'repo-external',
        name: 'audit-repo',
        href: '/settings/file-repositories/repo-external',
      },
      {
        type: 'secret_backend',
        id: 'backend-internal',
        name: 'audit-backend',
        href: '/settings/backends/backend-internal',
      },
      {
        type: 'inventory_provider_config',
        id: 'netbox:prod',
        name: 'audit-provider',
        href: '/settings/inventory-providers/netbox:prod',
      },
    ];
    const items = objects.map((object, index) => ({
      ...getAllAuditLogEntries()[0],
      id: `bbbbbbbb-0000-4000-8000-00000000000${index}`,
      resource_type: object.type,
      resource_id: object.id,
      resource_name: object.name,
      action: 'access',
    }));
    await page.route(/\/api\/audit-logs(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        json: { items, total: items.length, page: 1, per_page: 10, total_pages: 1 },
      });
    });

    for (const object of objects) {
      await page.goto('/settings/audit-log');
      const link = page.getByTestId('audit-object-link').filter({ hasText: object.name });
      await expect(link).toHaveAttribute('href', object.href, { timeout: 15000 });
      await link.click();
      await expect(page).toHaveURL(object.href);
      await expect(page.getByText('Page not found')).toHaveCount(0);
    }
  });

  test('audit log presets and filters live in the URL', async ({ page }) => {
    await page.goto('/settings/audit-log');
    await expect(page.getByRole('heading', { name: 'Audit Log', exact: true })).toBeVisible({
      timeout: 15000,
    });

    await page.getByTestId('audit-since-24h').click();
    await page.waitForURL(/since=24h/);

    // Every fixture entry is younger than a day, so the window keeps them all.
    await expect(page.getByTestId('audit-time')).toHaveCount(getAllAuditLogEntries().length);

    // A reload keeps the filter and the preset stays selected.
    await page.reload();
    await expect(page.getByRole('heading', { name: 'Audit Log', exact: true })).toBeVisible({
      timeout: 15000,
    });
    expect(page.url()).toContain('since=24h');
    await page.getByTestId('audit-clear-filters').click();
    await expect(page).not.toHaveURL(/since=/);
  });

  test('audit entry dialog shows the diff, the request and the user agent', async ({ page }) => {
    await page.goto(`/settings/audit-log?entry=${AUDIT_ENTRY_DEVICE_UPDATE}`);
    const dialog = page.getByTestId('audit-entry-dialog');
    await expect(dialog).toBeVisible({ timeout: 15000 });

    await expect(dialog.getByTestId('audit-user-agent')).toHaveText('hegemony-cli/2.3.0');
    await expect(dialog.getByTestId('audit-request')).toHaveText(
      `PATCH /devices/${AUDIT_DEVICE_ID}`,
    );
    await expect(dialog.getByTestId('audit-auth-method')).toHaveText('Access token');
    const diff = dialog.getByTestId('audit-field-diff');
    await expect(diff).toContainText('hostname');
    await expect(diff).toContainText('core-router-01.old');
    await expect(diff).toContainText('core-router-01.lab');

    // Closing the dialog drops the entry from the URL.
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await expect(page).not.toHaveURL(/entry=/);
  });

  test('audit entry for a flow edit shows the diff of its definition', async ({ page }) => {
    await page.goto(`/settings/audit-log?entry=${AUDIT_ENTRY_FLOW_UPDATE}`);
    const dialog = page.getByTestId('audit-entry-dialog');
    await expect(dialog).toBeVisible({ timeout: 15000 });

    // The definition is stored as a digest, so the field diff can only say it
    // changed; the patch is what answers "changed how".
    const diff = dialog.getByTestId('audit-definition-diff');
    await expect(diff).toBeVisible();
    await expect(diff).toContainText('-      name: Deploy to staging');
    await expect(diff).toContainText('+      name: Deploy to production');
    await expect(diff).toContainText('+      id: notify_ops');

    await expect(dialog.getByTestId('audit-field-diff')).toContainText('definition_json');
  });

  test('audit entry without a snapshot says so, and an unknown entry shows a banner', async ({
    page,
  }) => {
    await page.goto(`/settings/audit-log?entry=${AUDIT_ENTRY_SCHEDULED_RUN}`);
    const dialog = page.getByTestId('audit-entry-dialog');
    await expect(dialog).toBeVisible({ timeout: 15000 });
    await expect(dialog.getByTestId('audit-no-snapshot')).toBeVisible();
    await expect(dialog.getByTestId('audit-details')).toContainText('trigger_source');
    await page.keyboard.press('Escape');

    await page.goto('/settings/audit-log?entry=00000000-0000-4000-8000-00000000dead');
    await expect(page.getByTestId('audit-entry-missing')).toBeVisible({ timeout: 15000 });
    await expect(page.getByTestId('audit-entry-dialog')).toBeHidden();
  });

  test('inventory providers use routed create/edit/detail pages @smoke', async ({ page }) => {
    const providers: any[] = [
      {
        id: 'netbox:primary',
        provider_type: 'netbox',
        name: 'primary',
        enabled: true,
        config_version: 3,
        config_redacted: {
          url: 'https://netbox.example.test',
          token_ref: "{{ secret('vault://inventory/netbox/primary-token') }}",
        },
        sync_interval_seconds: 30 * 60,
        last_sync_status: 'ok',
        last_sync_at: '2026-05-20T11:00:00Z',
        last_sync_error: null,
        last_tested_at: '2026-05-20T10:00:00Z',
        last_test_ok: true,
        last_test_error: null,
        created_at: '2026-05-20T09:00:00Z',
        updated_at: '2026-05-20T09:30:00Z',
        created_by: 'admin',
        updated_by: 'admin',
        deleted_at: null,
        deleted_by: null,
      },
    ];
    const providerInventoryCounts = new Map([
      ['netbox:primary', { device_count: 1, site_count: 1, object_count: 0 }],
    ]);
    const buildProviderInventorySummaries = () => {
      const providerIds = new Set([
        ...providers.map((provider) => provider.id),
        ...providerInventoryCounts.keys(),
      ]);
      return Array.from(providerIds).map((providerId) => {
        const provider = providers.find((item) => item.id === providerId);
        const counts = providerInventoryCounts.get(providerId) ?? {
          device_count: 0,
          site_count: 0,
          object_count: 0,
        };
        const total_count = counts.device_count + counts.site_count + counts.object_count;
        return {
          provider_id: providerId,
          provider_exists: Boolean(provider),
          provider_deleted: Boolean(provider?.deleted_at),
          provider_type: provider?.provider_type ?? null,
          provider_name: provider?.name ?? null,
          ...counts,
          sync_history_count: provider?.last_sync_at ? 1 : 0,
          total_count,
        };
      });
    };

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
              capabilities: ['read', 'query'],
              supported_resources: ['device', 'site'],
              config_schema: {
                type: 'object',
                properties: {
                  url: {
                    type: 'string',
                    title: 'URL',
                    description: 'NetBox base URL',
                  },
                  token_ref: {
                    type: 'string',
                    title: 'Token Ref',
                    description: 'Secret reference for the NetBox API token',
                    x_secret_ref: true,
                  },
                  auth_scheme: {
                    type: 'string',
                    title: 'Auth Scheme',
                    default: 'Bearer',
                  },
                  verify_tls: {
                    type: 'boolean',
                    title: 'Verify TLS',
                    default: true,
                  },
                  field_map: {
                    type: 'object',
                    title: 'Field Map',
                    description: 'Optional field path overrides',
                  },
                },
                required: ['url', 'token_ref'],
              },
              default_config: {
                verify_tls: true,
                field_map: { platform: 'platform.node.name.value' },
              },
              description: 'NetBox provider',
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
          plugins: [
            {
              name: 'netbox',
              distribution: 'hegemony-inventory-netbox',
              version: '0.1.0',
            },
          ],
          provider_types: ['netbox'],
          object_types: [],
        },
      });
    });

    await page.route(/\/api\/inventory\/object-types(?:\?.*)?$/, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }

      await route.fulfill({ status: 200, json: { items: [] } });
    });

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
        const provider = providers.find((item) => item.id === providerId);
        if (provider) {
          provider.last_tested_at = '2026-05-20T12:00:00Z';
          provider.last_test_ok = true;
          provider.last_test_error = null;
        }

        await route.fulfill({
          status: 200,
          json: { ok: true, message: 'Connection successful', error: null },
        });
      },
    );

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
      const provider = providers.find((item) => item.id === providerId);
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
                  started_at: provider.last_sync_at,
                  finished_at: provider.last_sync_at,
                  duration_ms: 5000,
                  items_added: 1,
                  items_updated: 1,
                  items_stale: 0,
                  items_restored: 0,
                  error_message: provider.last_sync_error,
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
      const provider = providers.find((item) => item.id === providerId);
      if (provider) {
        provider.last_sync_status = 'ok';
        provider.last_sync_at = '2026-05-20T12:30:00Z';
        provider.last_sync_error = null;
      }

      await route.fulfill({
        status: 200,
        json: {
          provider_id: providerId,
          history_id: '44444444-4444-4444-8444-444444444444',
          status: 'ok',
          trigger_source: 'manual',
          started_at: '2026-05-20T12:30:00Z',
          finished_at: '2026-05-20T12:30:05Z',
          duration_ms: 5000,
          items_added: 1,
          items_updated: 1,
          items_unchanged: 0,
          items_stale: 0,
          items_restored: 0,
          sites_added: 1,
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
      const providerIndex = providers.findIndex((item) => item.id === providerId);
      if (providerIndex < 0) {
        await route.fulfill({
          status: 404,
          json: { detail: 'Provider not found' },
        });
        return;
      }

      providers[providerIndex] = {
        ...providers[providerIndex],
        deleted_at: null,
        deleted_by: null,
        updated_at: '2026-05-20T13:00:00Z',
      };
      await route.fulfill({ status: 200, json: providers[providerIndex] });
    });

    await page.route(
      /\/api\/inventory\/providers\/[^/?]+\/purge-inventory(\?.*)?$/,
      async (route) => {
        if (route.request().method() !== 'POST') {
          await route.fallback();
          return;
        }

        const providerId = decodeURIComponent(
          route.request().url().split('/inventory/providers/')[1]?.split('/purge-inventory')[0] ??
            '',
        );
        const summary = buildProviderInventorySummaries().find(
          (item) => item.provider_id === providerId,
        );
        if (!summary) {
          await route.fulfill({
            status: 404,
            json: { detail: 'Provider inventory not found' },
          });
          return;
        }
        if (summary.provider_exists && !summary.provider_deleted) {
          await route.fulfill({
            status: 400,
            json: { detail: 'Provider config must be soft-deleted first.' },
          });
          return;
        }

        providerInventoryCounts.set(providerId, {
          device_count: 0,
          site_count: 0,
          object_count: 0,
        });
        await route.fulfill({
          status: 200,
          json: { ...summary, purged_at: '2026-05-20T13:10:00Z' },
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
      const providerIndex = providers.findIndex((item) => item.id === providerId);
      if (providerIndex < 0) {
        await route.fulfill({
          status: 404,
          json: { detail: 'Provider not found' },
        });
        return;
      }

      providers.splice(providerIndex, 1);
      await route.fulfill({ status: 204 });
    });

    await page.route(/\/api\/inventory\/providers\/[^/?]+(\?.*)?$/, async (route) => {
      const method = route.request().method();
      const providerId = route.request().url().split('/inventory/providers/')[1]?.split('?')[0];
      const providerIndex = providers.findIndex((item) => item.id === providerId);

      if (providerIndex < 0) {
        await route.fulfill({
          status: 404,
          json: { detail: 'Provider not found' },
        });
        return;
      }

      if (method === 'GET') {
        await route.fulfill({ status: 200, json: providers[providerIndex] });
        return;
      }

      if (method === 'PATCH') {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        const nextConfig =
          typeof body.config === 'object' && body.config !== null
            ? {
                ...providers[providerIndex].config_redacted,
                ...(body.config as Record<string, unknown>),
              }
            : providers[providerIndex].config_redacted;
        providers[providerIndex] = {
          ...providers[providerIndex],
          enabled:
            typeof body.enabled === 'boolean' ? body.enabled : providers[providerIndex].enabled,
          sync_interval_seconds:
            typeof body.sync_interval_seconds === 'number'
              ? body.sync_interval_seconds
              : providers[providerIndex].sync_interval_seconds,
          config_redacted: nextConfig,
          updated_at: '2026-05-20T12:45:00Z',
        };
        await route.fulfill({ status: 200, json: providers[providerIndex] });
        return;
      }

      if (method === 'DELETE') {
        providers[providerIndex] = {
          ...providers[providerIndex],
          enabled: false,
          deleted_at: '2026-05-20T13:00:00Z',
          deleted_by: 'admin',
          updated_at: '2026-05-20T13:00:00Z',
        };
        await route.fulfill({ status: 204 });
        return;
      }

      await route.fallback();
    });

    await page.route(/\/api\/inventory\/providers(\?.*)?$/, async (route) => {
      const method = route.request().method();

      if (method === 'GET') {
        await route.fulfill({
          status: 200,
          json: { items: providers },
        });
        return;
      }

      if (method === 'POST') {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        const config =
          typeof body.config === 'object' && body.config !== null
            ? (body.config as Record<string, unknown>)
            : { url: 'https://netbox.example.test' };
        const created = {
          id: 'netbox:secondary',
          provider_type: String(body.provider_type || 'netbox'),
          name: String(body.name || 'secondary'),
          enabled: Boolean(body.enabled ?? true),
          config_version: 1,
          config_redacted: config,
          sync_interval_seconds: Number(body.sync_interval_seconds ?? 1800),
          last_sync_status: null,
          last_sync_at: null,
          last_sync_error: null,
          last_tested_at: null,
          last_test_ok: null,
          last_test_error: null,
          created_at: '2026-05-20T12:00:00Z',
          updated_at: '2026-05-20T12:00:00Z',
          created_by: 'admin',
          updated_by: 'admin',
          deleted_at: null,
          deleted_by: null,
        };
        providers.push(created);
        await route.fulfill({ status: 201, json: created });
        return;
      }

      await route.fallback();
    });

    await page.goto('/settings/inventory-providers');
    await page.waitForURL('**/settings/inventory-providers');

    await expect(
      page.getByRole('heading', {
        name: 'Inventory Providers',
        exact: true,
      }),
    ).toBeVisible({ timeout: 15000 });
    // The plugins card moved to /settings/plugins; the page keeps a type summary + a link.
    await expect(page.getByText('What installed providers can sync')).toBeVisible();
    await expect(page.getByRole('link', { name: /Installed Plugins/ })).toBeVisible();
    await expect(page.getByText('primary', { exact: true }).first()).toBeVisible();

    await page.getByRole('button', { name: '+ New Provider' }).click();
    await page.waitForURL('**/settings/inventory-providers/new');
    await expect(page.getByRole('heading', { name: /New Inventory Provider/ })).toBeVisible();
    await page.getByRole('button', { name: /Advanced options/ }).click();
    await expect(page.getByLabel('Auth Scheme')).toHaveValue('Bearer');
    await expect(page.getByRole('checkbox', { name: 'Verify TLS' })).toBeChecked();
    await expect(page.getByLabel('Field Map')).toHaveValue(/platform\.node\.name\.value/);

    await page.getByLabel('Name *').fill('secondary');
    await page.getByLabel(/^URL/).fill('https://secondary-netbox.example.test');
    await page
      .getByLabel(/Token Ref/)
      .fill("{{ secret('vault://inventory/netbox/secondary-token') }}");
    await page.getByRole('button', { name: 'Create Provider' }).click();

    await page.waitForURL('**/settings/inventory-providers/netbox:secondary');
    await expect(page.getByText('secondary', { exact: true }).first()).toBeVisible();
    await expect(page.getByRole('tab', { name: /Sync history/ })).toBeVisible();

    await page.getByRole('button', { name: 'Test' }).click();
    await expect(page.getByText('Connection successful')).toBeVisible();

    await page.getByRole('button', { name: 'Sync Now' }).click();
    await expect(
      page.getByText(/Sync completed: added 1, updated 1, stale 0, restored 0\./),
    ).toBeVisible();

    await page.getByRole('button', { name: 'Edit' }).click();
    await page.waitForURL('**/settings/inventory-providers/netbox:secondary/edit');
    await expect(page.getByLabel(/^URL/)).toHaveValue('https://secondary-netbox.example.test');
    await expect(page.getByLabel(/Token Ref/)).toHaveValue(
      "{{ secret('vault://inventory/netbox/secondary-token') }}",
    );
    await page.getByRole('button', { name: /Advanced options/ }).click();
    await expect(page.getByLabel('Auth Scheme')).toHaveValue('Bearer');
    await expect(page.getByRole('checkbox', { name: 'Verify TLS' })).toBeChecked();
    await page.getByLabel('Auto sync interval (minutes)').fill('45');
    await page.getByRole('button', { name: 'Save Changes' }).click();

    await page.waitForURL('**/settings/inventory-providers/netbox:secondary');
    await expect(page.getByText('Every 45 min').first()).toBeVisible();
  });

  test('git repositories use routed create/edit/detail pages', async ({ page }) => {
    await page.goto('/git-repositories');
    await page.waitForURL('**/git-repositories');

    await expect(page.getByRole('heading', { name: 'Git Repositories', exact: true })).toBeVisible({
      timeout: 15000,
    });

    await page.getByRole('button', { name: '+ Add Repository' }).click();
    await page.waitForURL('**/git-repositories/new');

    await page.getByLabel('Name *').fill('Automation Repo');
    await page.getByLabel('Repository URL *').fill('https://github.com/org/automation-repo.git');
    await page.getByRole('button', { name: 'Create Repository' }).click();

    await page.waitForURL('**/git-repositories/*');
    await expect(page.getByText('Automation Repo')).toBeVisible();
    await expect(page.getByText('Sync History')).toBeVisible();

    await page.getByRole('button', { name: 'Edit' }).first().click();
    await page.waitForURL('**/git-repositories/*/edit');
    await page.getByLabel('Branch').fill('develop');
    await page.getByRole('button', { name: 'Save Changes' }).click();

    await page.waitForURL('**/git-repositories/*');
    await expect(page.getByText('develop', { exact: true }).first()).toBeVisible();
  });

  test('settings tile opens Configuration Exchange page with profile data @smoke', async ({
    page,
  }) => {
    await page.goto('/settings');
    await waitForSettingsPage(page);

    await page
      .getByRole('main')
      .getByRole('link', { name: /^Configuration Exchange\b/ })
      .click();
    await page.waitForURL('**/settings/configuration-exchange');

    await expect(
      page.getByRole('heading', {
        name: 'Configuration Exchange',
        exact: true,
      }),
    ).toBeVisible({ timeout: 15000 });

    await page.getByRole('tab', { name: 'Platform→Git' }).click();
    await expect(page.getByRole('button', { name: /^New Profile$/ })).toBeVisible();
    await expect(page.getByRole('table').getByText('Primary Platform Backup')).toBeVisible();
    await page.getByRole('table').getByText('Primary Platform Backup').click();
    await page.waitForURL('**/settings/configuration-exchange/platform-git/*');
    await expect(page.getByText('Run history', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Export' })).toBeVisible();
    // A profile only exports: nothing on the page plans or applies Git to the platform.
    await expect(page.getByRole('button', { name: 'Plan' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Apply' })).toHaveCount(0);
  });

  test('configuration exchange Git profile export adds a run to the history @smoke', async ({
    page,
  }) => {
    await page.goto('/settings/configuration-exchange/platform-git/ps-profile-1');
    await expect(page.getByText('Run history', { exact: true })).toBeVisible({ timeout: 15000 });
    const exportRows = page.getByRole('table').getByText('export', { exact: true });
    await expect(exportRows).toHaveCount(1);

    await page.getByRole('button', { name: 'Export' }).click();

    await expect(page.getByText('Export completed')).toBeVisible();
    await expect(exportRows).toHaveCount(2);
  });

  test('configuration exchange Git profiles show empty state when no profiles are available @smoke', async ({
    page,
  }) => {
    await page.route(/\/api\/platform-sync\/profiles(\?.*)?$/, async (route) => {
      if (route.request().method() === 'GET') {
        await route.fulfill({ status: 200, json: [] });
      } else {
        await route.fallback();
      }
    });

    await page.goto('/settings/configuration-exchange');
    await page.waitForURL('**/settings/configuration-exchange');

    await page.getByRole('tab', { name: 'Platform→Git' }).click();

    await expect(page.getByText('No platform sync profiles')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Create Profile' })).toBeVisible();
  });

  test('configuration exchange Git profile create happy path updates table @smoke', async ({
    page,
  }) => {
    await page.goto('/settings/configuration-exchange?tab=git-profiles');
    await page.waitForURL('**/settings/configuration-exchange?tab=git-profiles');

    await page.getByRole('button', { name: /^New Profile$/ }).click();
    await page.waitForURL('**/settings/configuration-exchange/platform-git/new');

    const createButton = page.getByRole('button', { name: /Create Profile/ });
    await expect(createButton).toBeDisabled();

    await page.getByLabel('Name *').fill('Disaster Recovery Backup');
    await expect(createButton).toBeDisabled();

    await page.getByLabel('Base path *').fill('platform/dr');
    await expect(page.getByRole('combobox', { name: 'Mode' })).toHaveCount(0);
    await page.getByRole('combobox', { name: 'Git repository *' }).click();
    await page.getByRole('option', { name: /Infra Configs/ }).click();

    await expect(createButton).toBeEnabled();

    await createButton.click();

    await page.waitForURL('**/settings/configuration-exchange/platform-git/*');
    await expect(page.getByText('Disaster Recovery Backup', { exact: true }).first()).toBeVisible();
    await expect(page.getByText('Run history', { exact: true })).toBeVisible();

    await page.getByRole('button', { name: 'Edit' }).click();
    await page.waitForURL('**/settings/configuration-exchange/platform-git/*/edit');
    await page.getByLabel('Name *').fill('Disaster Recovery Backup Updated');
    await page.getByRole('button', { name: 'Save Changes' }).click();

    await page.waitForURL('**/settings/configuration-exchange/platform-git/*');
    await expect(
      page.getByText('Disaster Recovery Backup Updated', { exact: true }).first(),
    ).toBeVisible();
  });

  test('configuration exchange Git profile edit cancel is guarded when form is dirty @smoke', async ({
    page,
  }) => {
    await page.goto('/settings/configuration-exchange?tab=git-profiles');
    await page.waitForURL('**/settings/configuration-exchange?tab=git-profiles');

    const profileRow = page.locator('tr').filter({ hasText: 'Primary Platform Backup' }).first();
    await expect(profileRow).toBeVisible({ timeout: 15000 });

    await profileRow.getByRole('button', { name: 'Edit' }).click();
    await page.waitForURL('**/settings/configuration-exchange/platform-git/*/edit');

    const saveButton = page.getByRole('button', { name: 'Save Changes' });
    await expect(saveButton).toBeDisabled();

    await page.getByRole('button', { name: 'Cancel' }).click();
    await expect(page.getByText('Discard unsaved changes?')).toHaveCount(0);
    await expect(page).toHaveURL(/\/settings\/configuration-exchange\/platform-git\/[^/]+$/);

    await page.getByRole('button', { name: 'Edit' }).click();
    await page.waitForURL('**/settings/configuration-exchange/platform-git/*/edit');
    await expect(saveButton).toBeDisabled();

    await page.getByLabel('Description').fill('Updated profile description');

    await expect(saveButton).toBeEnabled();

    await page.getByRole('button', { name: 'Cancel' }).click();
    await expect(page.getByText('Discard unsaved changes?')).toBeVisible({
      timeout: 10000,
    });
  });

  test('configuration exchange Git profile defaults included families to all resource families @smoke', async ({
    page,
  }) => {
    let capturedIncludedFamilies: PlatformSyncResourceFamily[] | null = null;
    let createdProfile: PlatformSyncProfileRead | null = null;

    await page.route(/\/api\/platform-sync\/profiles(\?.*)?$/, async (route) => {
      if (route.request().method() === 'GET') {
        await route.fulfill({
          status: 200,
          json: [
            toPlatformSyncProfileListItem(platformSyncMockData.profiles.primary),
            ...(createdProfile ? [toPlatformSyncProfileListItem(createdProfile)] : []),
          ],
        });
        return;
      }

      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }

      const body = route.request().postDataJSON() as {
        name: string;
        description?: string | null;
        git_repo_id: string;
        branch?: string;
        base_path?: string;
        enabled?: boolean;
        schedule_enabled?: boolean;
        schedule_interval_seconds?: number | null;
        included_families?: PlatformSyncResourceFamily[];
        excluded_families?: PlatformSyncResourceFamily[];
      };

      capturedIncludedFamilies = [...(body.included_families ?? [])];
      createdProfile = {
        id: 'ps-profile-e2e-default-families',
        name: body.name,
        description: body.description ?? null,
        git_repo_id: body.git_repo_id,
        branch: body.branch ?? 'main',
        base_path: body.base_path ?? 'platform/default',
        enabled: body.enabled ?? true,
        schedule_enabled: body.schedule_enabled ?? false,
        schedule_interval_seconds: body.schedule_interval_seconds ?? null,
        included_families: body.included_families ?? [],
        excluded_families: body.excluded_families ?? [],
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

      await route.fulfill({
        status: 201,
        json: createdProfile,
      });
    });

    await page.route(
      /\/api\/platform-sync\/profiles\/ps-profile-e2e-default-families(\?.*)?$/,
      async (route) => {
        if (route.request().method() === 'GET' && createdProfile) {
          await route.fulfill({ status: 200, json: createdProfile });
          return;
        }

        await route.fallback();
      },
    );

    await page.goto('/settings/configuration-exchange?tab=git-profiles');
    await page.waitForURL('**/settings/configuration-exchange?tab=git-profiles');

    await page.getByRole('button', { name: /^New Profile$/ }).click();
    await page.waitForURL('**/settings/configuration-exchange/platform-git/new');

    await page.getByLabel('Name *').fill('All Families Default Profile');
    await page.getByLabel('Base path *').fill('platform/defaults');
    await page.getByRole('combobox', { name: 'Git repository *' }).click();
    await page.getByRole('option', { name: /Infra Configs/ }).click();

    await page.getByRole('button', { name: /Create Profile/ }).click();

    await page.waitForURL(
      '**/settings/configuration-exchange/platform-git/ps-profile-e2e-default-families',
    );
    await expect(
      page.getByText('All Families Default Profile', { exact: true }).first(),
    ).toBeVisible();
    expect(capturedIncludedFamilies).not.toBeNull();
    // Empty included_families means "all resource types" and auto-includes future
    // families (single source of truth lives in the backend adapter registry).
    expect(capturedIncludedFamilies).toEqual([]);
  });

  test('configuration exchange Git profile failure path shows visible error with retry', async ({
    page,
  }) => {
    await page.route(/\/api\/platform-sync\/profiles(\?.*)?$/, async (route) => {
      if (route.request().method() === 'GET') {
        await route.fulfill({
          status: 500,
          json: { detail: 'platform sync unavailable' },
        });
      } else {
        await route.fallback();
      }
    });

    await page.goto('/settings/configuration-exchange');
    await page.waitForURL('**/settings/configuration-exchange');

    await page.getByRole('tab', { name: 'Platform→Git' }).click();

    await expect(page.getByText(/platform sync unavailable/i)).toBeVisible();
    await expect(page.getByRole('button', { name: /^Retry$/ })).toBeVisible();
  });

  test('create and edit backend forms load', async ({ page }) => {
    await page.goto('/settings/backends/new');
    await page.waitForURL('**/settings/backends/new');

    await expect(page.getByLabel(/^Tag/)).toBeVisible();
    await expect(page.getByLabel(/^Reference Prefix/)).toBeVisible();
    await expect(page.getByLabel(/^Name/)).toBeVisible();
    await expect(page.getByRole('button', { name: 'Create Backend' })).toBeVisible();

    await page.goto('/settings/backends/backend-internal/edit');
    await page.waitForURL('**/settings/backends/*/edit');

    await expect(page.getByRole('button', { name: 'Save Changes' })).toBeVisible();
    await expect(page.getByLabel(/^Tag/)).toBeDisabled();
    await expect(page.getByLabel(/^Reference Prefix/)).toBeVisible();
  });

  test('backend form cancel and save return to secret backend detail without unsaved prompt on successful save', async ({
    page,
  }) => {
    await page.goto('/settings/backends/backend-internal/edit');
    await page.waitForURL('**/settings/backends/*/edit');

    await page.getByRole('button', { name: 'Cancel' }).click();
    await expect(page).toHaveURL(/\/settings\/backends\/backend-internal$/);
    await expect(page.getByText('Discard unsaved changes?')).toHaveCount(0);

    await page.goto('/settings/backends/backend-internal/edit');
    await page.waitForURL('**/settings/backends/*/edit');

    await page.getByLabel('Description').fill('Updated backend description');
    await page.getByRole('button', { name: 'Save Changes' }).click();

    await expect(page).toHaveURL(/\/settings\/backends\/backend-internal$/);
    await expect(page.getByText('Discard unsaved changes?')).toHaveCount(0);

    await page.goto('/settings/backends/new');
    await page.waitForURL('**/settings/backends/new');

    // Hidden legacy types are returned by the API but must not be offered when creating.
    await page.getByRole('combobox', { name: /^Type/ }).click();
    await expect(page.getByRole('option', { name: 'HashiCorp Vault (KV v2)' })).toBeVisible();
    await expect(page.getByRole('option', { name: /Vault Legacy Hidden/ })).toHaveCount(0);
    await page.keyboard.press('Escape');

    // x_fallback_of: the override field's hint tracks whether the base field is set,
    // but never echoes its value (fallback bases are secret fields).
    await expect(page.getByText('Inherits AppRole role ID (not set)')).toBeVisible();
    await page
      .getByTestId('schema-secret-field-role_id')
      .getByRole('textbox')
      .fill("{{ file('base_role') }}");
    await expect(
      page.getByText('Inherits AppRole role ID — set a value to override for this component'),
    ).toBeVisible();
    await expect(
      page.getByTestId('schema-secret-field-api_role_id').getByText(/base_role/),
    ).toHaveCount(0);

    await page.getByLabel(/^Tag/).fill('qa_vault');
    await page.getByLabel(/^Reference Prefix/).fill('qa_vault');
    await page.getByLabel(/^Name/).fill('QA Vault');
    await page.getByRole('button', { name: 'Create Backend' }).click();

    await expect(page).toHaveURL(/\/settings\/backends\/[^/]+$/);
    await expect(page.getByText('Discard unsaved changes?')).toHaveCount(0);
  });

  test('secret detail shows its audit history and links into the log', async ({ page }) => {
    await page.goto('/secrets/secret-1');
    const card = page.getByTestId('resource-audit-history');
    await expect(card).toBeVisible({ timeout: 15000 });
    await expect(card.getByTestId('resource-audit-history-row')).toHaveCount(2);
    await expect(card.getByTestId('resource-audit-history-row').first()).toContainText(
      '1 field: description',
    );
    await expect(card.getByTestId('resource-audit-history-link')).toHaveAttribute(
      'href',
      '/settings/audit-log?resource_type=secret&resource=secret-1',
    );

    await card.getByTestId('resource-audit-history-row').first().click();
    const dialog = page.getByTestId('audit-entry-dialog');
    await expect(dialog).toBeVisible();
    await expect(dialog.getByTestId('audit-request')).toHaveText('PATCH /secrets/secret-1');
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
  });

  test('the history card asks for its object by its whole id', async ({ page }) => {
    // Ids are UUIDs today, but every History card shares this request: an id
    // with a "?" must stay one path segment instead of ending the path.
    const id = 'secret-1?v=2';
    const requested: string[] = [];
    page.on('request', (request) => {
      const { pathname } = new URL(request.url());
      if (pathname.startsWith('/api/audit-logs/resource/')) requested.push(pathname);
    });
    await page.route(/\/api\/secrets\/secret-1$/, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        json: {
          id,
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
        },
      });
    });
    await page.goto('/secrets/secret-1');
    await expect(page.getByTestId('resource-audit-history')).toBeVisible({ timeout: 15000 });
    await expect
      .poll(() => requested)
      .toContain(`/api/audit-logs/resource/secret/${encodeURIComponent(id)}`);
    expect(requested).not.toContain('/api/audit-logs/resource/secret/secret-1');
  });

  test('secret detail hides the history card from a caller who may not read the log', async ({
    page,
  }) => {
    await page.route('**/api/auth/capabilities', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          items: [
            {
              method: 'GET',
              path: '/audit-logs/resource/{resource_type}/{resource_id}',
              policy: 'admin',
              allowed: false,
            },
          ],
        },
      });
    });
    await page.goto('/secrets/secret-1');
    await expect(
      page.getByText('orgs/default/secrets/discord-webhook', { exact: true }),
    ).toBeVisible({ timeout: 15000 });
    await expect(page.getByTestId('resource-audit-history')).toHaveCount(0);
  });

  test('secret detail route loads with usage references', async ({ page }) => {
    await page.goto('/secrets/secret-1');

    await page.waitForURL('**/secrets/secret-1');
    await expect(
      page.getByText('orgs/default/secrets/discord-webhook', { exact: true }),
    ).toBeVisible();
    await expect(page.getByText('Usage in Flows', { exact: true })).toBeVisible();
    await expect(page.getByText('vault://orgs/default/secrets/discord-webhook/url')).toBeVisible();
  });

  test('secrets list shows backend-discovered unmanaged secrets', async ({ page }) => {
    await page.goto('/secrets');
    await page.waitForURL('**/secrets');

    await expect(page.getByText('In backends, not managed by Hegemony')).toBeVisible();
    await expect(
      page.getByText('orgs/default/secrets/legacy-external', { exact: true }),
    ).toBeVisible();
    await expect(
      page.getByText("{{ secret('vault://orgs/default/secrets/legacy-external/<key>') }}"),
    ).toBeVisible();
  });

  test('an admin lets steps write secrets under chosen prefixes', async ({ page }) => {
    await page.goto('/secrets');
    await page.waitForURL('**/secrets');

    await expect(page.getByText('Secret writes by steps')).toBeVisible();
    const prefixes = page.getByLabel('Prefixes steps may use');
    await expect(prefixes).toBeDisabled();
    await page.getByRole('radio', { name: 'Allowed' }).click();
    await prefixes.fill('/tls/certs/');
    await prefixes.press('Enter');

    const saved = page.waitForRequest(
      (request) => request.method() === 'PUT' && request.url().endsWith('/api/secrets/step-writes'),
    );
    await page.getByRole('button', { name: 'Save' }).click();
    expect((await saved).postDataJSON()).toEqual({ enabled: true, prefixes: ['tls/certs'] });
    await expect(
      page.getByText("{{ secret('vault://orgs/default/secrets/tls/certs/web/<key>') }}"),
    ).toBeVisible();
    await expect(page.getByRole('button', { name: 'Save' })).toBeDisabled();
  });

  test('a failed save of the step secret writes setting clears once it is edited', async ({
    page,
  }) => {
    await page.route(/\/api\/secrets\/step-writes(\?.*)?$/, async (route) => {
      if (route.request().method() === 'PUT') {
        await route.fulfill({ status: 500, json: { detail: 'Backend unavailable' } });
        return;
      }
      await route.fallback();
    });
    await page.goto('/secrets');
    await page.waitForURL('**/secrets');

    await page.getByRole('radio', { name: 'Allowed' }).click();
    await page.getByRole('button', { name: 'Save' }).click();
    await expect(page.getByText('Backend unavailable')).toBeVisible();

    const prefixes = page.getByLabel('Prefixes steps may use');
    await prefixes.fill('tls/certs');
    await prefixes.press('Enter');
    await expect(page.getByText('Backend unavailable')).toHaveCount(0);
  });

  test('installed plugins lists problems first and opens a plugin', async ({ page }) => {
    await page.goto('/settings');
    await waitForSettingsPage(page);

    await page
      .getByRole('main')
      .getByRole('link', { name: /^Installed Plugins\b/ })
      .click();
    await page.waitForURL('**/settings/plugins');

    // A plugin that failed to load is told apart from one that needs a restart.
    const problems = page.getByRole('region', { name: '2 of 5 plugins need attention' });
    const failed = problems.getByRole('listitem').filter({ hasText: 'conjur' });
    await expect(failed.getByText('Failed to load')).toBeVisible();
    await expect(failed.getByText(/No module named 'conjur_api'/)).toBeVisible();
    const stale = problems.getByRole('listitem').filter({ hasText: 'vault' });
    await expect(stale.getByText('Restart required')).toBeVisible();
    await expect(stale.getByText(/0\.2\.0 is installed, but version 0\.1\.0/)).toBeVisible();

    await problems.getByRole('button', { name: 'How to fix conjur' }).click();
    const details = page.getByRole('dialog', { name: 'conjur' });
    await expect(details.getByText(/A restart alone will not fix this/)).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(details).toHaveCount(0);

    // Each plugin holds its own types: the vault ones, not its group's 1Password.
    await page
      .getByRole('row')
      .getByRole('button', { name: /^vault\b/ })
      .click();
    const vault = page.getByRole('dialog', { name: 'vault' });
    await expect(vault.getByRole('heading', { name: 'What it adds (2)' })).toBeVisible();
    await expect(vault.getByText('1Password (Service Account)')).toHaveCount(0);
    await vault.getByRole('button', { name: /^HashiCorp Vault \(KV v2\) / }).click();
    await expect(vault.getByText(/address, kv_mount/)).toBeVisible();
  });

  test('installed plugins opens a step type documentation page', async ({ page }) => {
    await page.route('**/api/settings/plugins', (route) =>
      route.fulfill({
        status: 200,
        json: {
          groups: [
            {
              group: 'hegemony.step_handlers',
              label: 'Step handlers',
              plugins: [
                {
                  name: 'netcli',
                  distribution: 'hegemony-steps-netcli',
                  version: '0.1.0',
                  state: 'loaded',
                  loaded: true,
                  loaded_version: '0.1.0',
                  restart_required: false,
                },
              ],
              types: [
                {
                  type_name: 'netcli.execute',
                  plugin: 'netcli',
                  display_name: 'Execute CLI',
                  has_docs: true,
                },
              ],
            },
          ],
        },
      }),
    );
    await page.route('**/api/flows/step-handler-types/netcli.execute/docs', (route) =>
      route.fulfill({
        status: 200,
        json: {
          handler_id: 'netcli.execute',
          markdown: '# Execute CLI\n\nRuns commands on a device.',
          source_package: 'hegemony_steps_netcli',
          distribution: 'hegemony-steps-netcli',
          version: '0.1.0',
        },
      }),
    );
    await page.goto('/settings/plugins?plugin=hegemony.step_handlers:netcli:hegemony-steps-netcli');
    await page.getByRole('button', { name: /^Execute CLI / }).click();
    await page.getByRole('button', { name: 'Documentation for Execute CLI' }).click();

    const help = page.getByRole('dialog', { name: 'Help' });
    await expect(help.getByRole('button', { name: 'Installed Handlers' })).toBeVisible();
    await expect(help.getByText('Runs commands on a device.')).toBeVisible();
  });

  test('installed plugins search finds a plugin by what it adds', async ({ page }) => {
    await page.goto('/settings/plugins');
    const search = page.getByRole('textbox', { name: 'Search plugins' });
    // Typed without a pause: no letter may be lost on the way to the address.
    await search.pressSequentially('discord', { delay: 0 });
    await expect(search).toHaveValue('discord');
    await expect(page).toHaveURL(/\?q=discord$/);

    await expect(page.getByRole('row').filter({ hasText: 'core_transports' })).toBeVisible();
    await expect(page.getByRole('row').filter({ hasText: 'netbox' })).toHaveCount(0);

    // The search is part of the address, so a link keeps it.
    await page.reload();
    await expect(search).toHaveValue('discord');
    await expect(page.getByRole('row').filter({ hasText: 'netbox' })).toHaveCount(0);
    await page.getByRole('button', { name: 'Clear search' }).click();
    await expect(page.getByRole('row').filter({ hasText: 'netbox' })).toBeVisible();
  });

  test('installed plugins says when the API withheld a load error', async ({ page }) => {
    await page.route('**/api/settings/plugins', (route) =>
      route.fulfill({
        status: 200,
        json: {
          groups: [
            {
              group: 'hegemony.probes',
              label: 'Probes',
              plugins: [
                {
                  name: 'net',
                  distribution: 'hegemony-probe-net',
                  version: null,
                  state: 'failed',
                  loaded: false,
                  restart_required: false,
                  load_error: null,
                },
              ],
              // Added before the plugin failed, so it is in use.
              types: [{ type_name: 'icmp_ping', plugin: 'net', display_name: 'Icmp Ping' }],
            },
          ],
        },
      }),
    );
    await page.goto('/settings/plugins');
    await expect(page.getByText(/Only platform admins can see the error/)).toBeVisible();
    await expect(page.getByRole('row').filter({ hasText: 'Icmp Ping' })).toBeVisible();

    // A package without version metadata is still installed.
    await page.getByRole('button', { name: 'How to fix net' }).click();
    const details = page.getByRole('dialog', { name: 'net' });
    await expect(details.getByText('Unknown version')).toBeVisible();
    await expect(details.getByText('Not installed')).toHaveCount(0);
  });

  test('settings permissions route loads with table controls', async ({ page }) => {
    await page.goto('/settings');
    await waitForSettingsPage(page);

    // Navigate via the Permissions hub tile
    await page
      .getByRole('main')
      .getByRole('link', { name: /^Permissions\b/ })
      .click();
    await page.waitForURL('**/settings/permissions');

    await expect(page.getByRole('heading', { name: 'Permissions', exact: true })).toBeVisible({
      timeout: 15000,
    });

    // Actions tab is the default; the route table lives on the Routes tab.
    await expect(page.getByRole('tab', { name: 'Actions' })).toHaveAttribute(
      'aria-selected',
      'true',
    );
    await expect(page.getByText('device:view').first()).toBeVisible();
    await page.getByRole('tab', { name: 'Routes' }).click();
    await expect(page.getByText('/api/v1/devices').first()).toBeVisible();
    const targetOrgRow = page.locator('tbody tr').filter({
      hasText: '/orgs/{org_ref}/idp-mappings/{mapping_id}',
    });
    await expect(targetOrgRow).toContainText('org_admin');

    // Sorting control: click Method header twice to switch to descending order
    const methodHeader = page.getByRole('button', { name: /^Method$/ }).first();
    await methodHeader.click();
    await methodHeader.click();
    await expect(page.locator('tbody tr').first()).toContainText('POST');

    // Filtering control: the Method filter is a dropdown of the methods in view.
    const methodFilter = page.getByRole('combobox', { name: 'Filter Method' });
    await methodFilter.click();
    await page.getByRole('option', { name: 'GET', exact: true }).click();
    await page.keyboard.press('Escape');
    await expect(methodFilter).toHaveText('GET');
    await expect(page.locator('tbody tr')).toHaveCount(1);
    await expect(page.locator('tbody tr').first()).toContainText('GET');

    // Method tags are color-coded
    await expect(page.locator('tbody tr').first().getByText('GET', { exact: true })).toHaveClass(
      /bg-blue-600\/20/,
    );
  });

  test('permissions action override save and reset flow', async ({ page }) => {
    const mocks = await mockActionOverrideState(page);

    await page.goto('/settings/permissions');
    await page.waitForURL('**/settings/permissions');
    await expect(page.getByRole('heading', { name: 'Permissions', exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByText('0 action overrides', { exact: true })).toBeVisible();

    const actionRow = page.locator('tbody tr').filter({ hasText: 'device:view' });
    await expect(actionRow).toHaveCount(1);
    await expect(actionRow.getByRole('combobox')).toHaveText('viewer');
    await expect(actionRow.getByText('default', { exact: true })).toBeVisible();
    // No override yet, so the row has no actions menu (and no Reset).
    await expect(actionRow.getByRole('button', { name: 'Open menu' })).toHaveCount(0);

    // Change the policy: the select opens a confirm dialog; nothing is saved
    // until the dialog is confirmed.
    await actionRow.getByRole('combobox').click();
    await page.getByRole('option', { name: 'operator', exact: true }).click();
    const changeDialog = page.getByRole('dialog', { name: 'Confirm permission change' });
    await expect(changeDialog).toBeVisible();
    await expect(changeDialog).toContainText(
      'Reallocate action device:view from viewer to operator? This applies to all 1 route(s) of the action.',
    );
    expect(mocks.upsertBodies).toHaveLength(0);
    await changeDialog.getByRole('button', { name: 'Change Policy', exact: true }).click();
    await expect(changeDialog).toBeHidden();

    expect(mocks.upsertBodies).toEqual([{ action: 'device:view', policy: 'operator' }]);

    // The table reloads and the row shows the new policy and override state.
    await expect(actionRow.getByRole('combobox')).toHaveText('operator');
    await expect(actionRow.getByText('override', { exact: true })).toBeVisible();
    await expect(actionRow).toContainText('admin@example.com');
    await expect(page.getByText('1 action overrides', { exact: true })).toBeVisible();

    // Reset the override from the row actions menu.
    await actionRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Reset' }).click();
    const resetDialog = page.getByRole('dialog', { name: 'Reset permission override' });
    await expect(resetDialog).toBeVisible();
    await expect(resetDialog).toContainText(
      'Revert action device:view to its default policy (viewer)?',
    );
    expect(mocks.deleteUrls).toHaveLength(0);
    await resetDialog.getByRole('button', { name: 'Reset Override', exact: true }).click();
    await expect(resetDialog).toBeHidden();

    expect(mocks.deleteUrls).toHaveLength(1);
    expect(mocks.deleteUrls[0]).toContain('/api/settings/permissions/actions/override?');
    expect(mocks.deleteUrls[0]).toContain('action=device%3Aview');

    // Back to the default: policy, source badge and no Reset control.
    await expect(actionRow.getByRole('combobox')).toHaveText('viewer');
    await expect(actionRow.getByText('default', { exact: true })).toBeVisible();
    await expect(actionRow.getByRole('button', { name: 'Open menu' })).toHaveCount(0);
    await expect(page.getByText('0 action overrides', { exact: true })).toBeVisible();
  });

  test('permissions action can be disabled from the Actions tab', async ({ page }) => {
    const mocks = await mockActionOverrideState(page);

    await page.goto('/settings/permissions');
    await page.waitForURL('**/settings/permissions');
    await expect(page.getByRole('heading', { name: 'Permissions', exact: true })).toBeVisible({
      timeout: 15000,
    });

    // `disabled` is offered alongside the role policies and spells out the
    // consequence before it is saved.
    const actionRow = page.locator('tbody tr').filter({ hasText: 'device:view' });
    await actionRow.getByRole('combobox').click();
    await page.getByRole('option', { name: 'disabled', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Confirm permission change' });
    await expect(dialog).toContainText('Disable action device:view (currently viewer)?');
    await expect(dialog).toContainText(
      'Every caller is refused, platform admins included, until an administrator assigns another policy here.',
    );
    // No route override pins any of its routes, so the refusal is unqualified.
    await expect(dialog).not.toContainText('not pinned');
    await dialog.getByRole('button', { name: 'Change Policy', exact: true }).click();
    await expect(dialog).toBeHidden();

    expect(mocks.upsertBodies).toEqual([{ action: 'device:view', policy: 'disabled' }]);
    await expect(actionRow.getByRole('combobox')).toHaveText('disabled');
    await expect(actionRow.getByText('override', { exact: true })).toBeVisible();

    // Assigning a role policy switches it back on.
    await actionRow.getByRole('combobox').click();
    await page.getByRole('option', { name: 'viewer', exact: true }).click();
    await dialog.getByRole('button', { name: 'Change Policy', exact: true }).click();
    await expect(dialog).toBeHidden();
    expect(mocks.upsertBodies).toHaveLength(2);
    expect(mocks.upsertBodies[1]).toEqual({ action: 'device:view', policy: 'viewer' });
    await expect(actionRow.getByRole('combobox')).toHaveText('viewer');
  });

  test('disabling an action with pinned routes says only the rest are refused', async ({
    page,
  }) => {
    await mockActionOverrideState(page, { routeOverrideCount: 1 });

    await page.goto('/settings/permissions');
    await page.waitForURL('**/settings/permissions');
    await expect(page.getByRole('heading', { name: 'Permissions', exact: true })).toBeVisible({
      timeout: 15000,
    });

    const actionRow = page.locator('tbody tr').filter({ hasText: 'device:view' });
    await actionRow.getByRole('combobox').click();
    await page.getByRole('option', { name: 'disabled', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Confirm permission change' });
    // A route override still wins over the disabled action, so the refusal
    // must not claim to cover the pinned route.
    await expect(dialog).toContainText(
      '1 route override(s) keep pinning their routes and are not affected.',
    );
    await expect(dialog).toContainText(
      'Every caller is refused on every route that is not pinned, platform admins included',
    );
  });

  test('permissions override badges on Actions and Routes tabs', async ({ page }) => {
    await mockActionOverrideState(page, { overridden: true });

    await page.goto('/settings/permissions');
    await page.waitForURL('**/settings/permissions');
    await expect(page.getByRole('heading', { name: 'Permissions', exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByText('1 action overrides', { exact: true })).toBeVisible();

    // Actions tab: the overridden action carries the "override" source badge
    // and offers Reset; the untouched one shows "default" without a menu.
    const overriddenAction = page.locator('tbody tr').filter({ hasText: 'device:view' });
    await expect(overriddenAction.getByText('override', { exact: true })).toBeVisible();
    await expect(overriddenAction.getByRole('combobox')).toHaveText('operator');
    await overriddenAction.getByRole('button', { name: 'Open menu' }).click();
    await expect(page.getByRole('menuitem', { name: 'Reset' })).toBeVisible();
    await page.keyboard.press('Escape');
    const defaultAction = page.locator('tbody tr').filter({ hasText: 'device:manage' });
    await expect(defaultAction.getByText('default', { exact: true })).toBeVisible();
    await expect(defaultAction.getByRole('button', { name: 'Open menu' })).toHaveCount(0);

    // Routes tab: the route of the overridden action shows the "action" source
    // badge with a tooltip pointing at the Actions tab, and no Reset (only
    // route overrides can be reset here).
    await page.getByRole('tab', { name: 'Routes' }).click();
    await expect(page).toHaveURL(/[?&]tab=routes/);
    const inheritedRoute = page.locator('tbody tr').filter({ hasText: '/api/v1/devices' }).filter({
      hasText: 'device:view',
    });
    await expect(inheritedRoute).toHaveCount(1);
    const actionBadge = inheritedRoute.getByText('action', { exact: true });
    await expect(actionBadge).toBeVisible();
    await expect(inheritedRoute.getByRole('combobox')).toHaveText('operator');
    await expect(inheritedRoute.getByRole('button', { name: 'Open menu' })).toHaveCount(0);
    await actionBadge.hover();
    await expect(page.getByRole('tooltip')).toHaveText(
      'Policy comes from the action override; change it on the Actions tab',
    );
    await closeTooltip(page);

    // Inherited policy column (4th cell): what the route receives from its
    // action — the reallocated policy, and a tooltip naming the default it
    // replaced.
    const inheritedCell = inheritedRoute.locator('td').nth(3);
    await expect(inheritedCell).toHaveText('operator');
    await inheritedCell.getByText('operator', { exact: true }).hover();
    await expect(page.getByRole('tooltip')).toHaveText(
      'device:view is reallocated to operator; its default is viewer',
    );
    await closeTooltip(page);

    const defaultRoute = page.locator('tbody tr').filter({ hasText: 'device:manage' });
    await expect(defaultRoute.getByText('default', { exact: true })).toBeVisible();
    // Not reallocated: the inherited policy is the action's own default.
    const defaultInherited = defaultRoute.locator('td').nth(3);
    await expect(defaultInherited).toHaveText('operator');
    await defaultInherited.getByText('operator', { exact: true }).hover();
    await expect(page.getByRole('tooltip')).toHaveText('Default policy of device:manage');
  });

  test('configuration exchange YAML import tab loads', async ({ page }) => {
    await page.goto('/settings/configuration-exchange');
    await page.waitForURL('**/settings/configuration-exchange');

    await page.getByRole('tab', { name: 'Platform<>YAML' }).click();
    await page.getByRole('tab', { name: 'Upload' }).click();

    await expect(
      page.getByRole('heading', {
        name: 'Configuration Exchange',
        exact: true,
      }),
    ).toBeVisible({ timeout: 15000 });
    await expect(page.getByText('YAML Import Instructions', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Preview Changes', exact: true })).toBeVisible();
  });

  test('configuration exchange YAML export tab loads', async ({ page }) => {
    await page.goto('/settings/configuration-exchange');
    await page.waitForURL('**/settings/configuration-exchange');

    await page.getByRole('tab', { name: 'Platform<>YAML' }).click();
    await page.getByRole('tab', { name: 'Download' }).click();

    await expect(
      page.getByRole('heading', {
        name: 'Configuration Exchange',
        exact: true,
      }),
    ).toBeVisible({ timeout: 15000 });
    await expect(page.getByText('YAML Export', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Download YAML', exact: true })).toBeVisible();
  });
});
