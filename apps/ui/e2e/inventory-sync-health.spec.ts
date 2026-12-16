// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Sync health is rendered from fields the API already returns: the last sync
 * outcome and error, when the next automatic sync is due, the error of a
 * history row, and stale objects the provider stopped reporting.
 */

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import type { InventoryProviderConfigRead } from '../src/api/contract';

const FLAKY_ERROR = 'unavailable: Provider unavailable';

function provider(overrides: Partial<InventoryProviderConfigRead>): InventoryProviderConfigRead {
  return {
    id: 'netbox:flaky',
    provider_type: 'netbox',
    name: 'flaky',
    enabled: true,
    config_version: 1,
    config_redacted: { url: 'https://netbox.example.test', token_ref: '***' },
    sync_interval_seconds: 30 * 60,
    last_sync_status: 'ok',
    last_sync_at: '2026-05-20T11:00:00Z',
    last_sync_error: null,
    next_sync_at: null,
    last_tested_at: null,
    last_test_ok: null,
    last_test_error: null,
    created_at: '2026-05-20T09:00:00Z',
    updated_at: '2026-05-20T09:30:00Z',
    created_by: 'admin',
    updated_by: 'admin',
    deleted_at: null,
    deleted_by: null,
    ...overrides,
  } as InventoryProviderConfigRead;
}

async function openProviderList(page: Page) {
  await page.goto('/settings/inventory-providers');
  await expect(page.getByRole('heading', { name: 'Inventory Providers' })).toBeVisible({
    timeout: 15000,
  });
}

test.describe('Inventory sync health', () => {
  test('the list and the detail page show status, error and the next scheduled sync', async ({
    page,
  }) => {
    const twoMinutesAhead = new Date(Date.now() + 2 * 60_000).toISOString();
    await setupApiMocks(page, {
      inventoryProviders: [
        provider({
          last_sync_status: 'error',
          last_sync_error: FLAKY_ERROR,
          next_sync_at: twoMinutesAhead,
        }),
        provider({
          id: 'git:manual',
          provider_type: 'git',
          name: 'manual',
          config_redacted: {
            repo_url: 'https://git.example.test/inventory.git',
          },
          sync_interval_seconds: 0,
        }),
      ],
    });

    await openProviderList(page);

    const flakyRow = page.getByRole('row', { name: /flaky/ });
    await expect(flakyRow.getByText('Failing', { exact: true })).toBeVisible();
    await expect(flakyRow.getByTitle(FLAKY_ERROR)).toBeVisible();
    await expect(flakyRow.getByText(/^in [12] min$/)).toBeVisible();

    const manualRow = page.getByRole('row', { name: /manual/ });
    await expect(manualRow.getByText('Healthy', { exact: true })).toBeVisible();
    await expect(manualRow.getByText('Manual only')).toBeVisible();

    await page.goto('/settings/inventory-providers/netbox:flaky');
    await expect(page.getByText('Next scheduled sync')).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByText(/^in [12] min$/)).toBeVisible();
    // The last-sync card and the run in Recent syncs both carry the message.
    await expect(page.getByText(FLAKY_ERROR)).toHaveCount(2);
  });

  test('a manual-only provider says so on its detail page', async ({ page }) => {
    await setupApiMocks(page, {
      inventoryProviders: [
        provider({
          id: 'netbox:manual',
          name: 'manual',
          sync_interval_seconds: 0,
        }),
      ],
    });

    await page.goto('/settings/inventory-providers/netbox:manual');
    await expect(page.getByText('Next scheduled sync')).toBeVisible({
      timeout: 15000,
    });
    // The next-sync card and the settings card both say so.
    await expect(page.getByText('Manual only')).toHaveCount(2);
    await expect(page.getByText('Automatic sync is off')).toBeVisible();
  });

  test('Sync Now is disabled while the sync runs', async ({ page }) => {
    await setupApiMocks(page, { inventoryProviders: [provider({})] });

    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    // Registered after setupApiMocks, so it takes precedence (LIFO) over the
    // shared sync mock, and answers only when the test lets it.
    await page.route(/\/api\/inventory\/providers\/[^/?]+\/sync(\?.*)?$/, async (route) => {
      await held;
      await route.fulfill({
        status: 200,
        json: {
          provider_id: 'netbox:flaky',
          history_id: '44444444-4444-4444-8444-444444444444',
          status: 'ok',
          trigger_source: 'manual',
          started_at: '2026-05-20T12:30:00Z',
          finished_at: '2026-05-20T12:30:05Z',
          duration_ms: 5000,
          items_added: 1,
          items_updated: 0,
          items_unchanged: 0,
          items_stale: 0,
          items_restored: 0,
          sites_added: 0,
          sites_updated: 0,
          sites_stale: 0,
          sites_restored: 0,
          error_message: null,
        },
      });
    });

    await page.goto('/settings/inventory-providers/netbox:flaky');
    const syncButton = page.getByRole('button', { name: 'Sync Now' });
    await expect(syncButton).toBeEnabled({ timeout: 15000 });
    await syncButton.click();

    const pending = page.getByRole('button', { name: 'Syncing…' });
    await expect(pending).toBeVisible();
    await expect(pending).toBeDisabled();

    release();
    await expect(page.getByRole('button', { name: 'Sync Now' })).toBeEnabled();
    await expect(page.getByText(/Sync completed: added 1/)).toBeVisible();
  });

  test('stale inventory objects stay listed with a Stale badge', async ({ page }) => {
    await setupApiMocks(page);

    await page.route(/\/api\/inventory\/object-types(?:\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          items: [
            {
              id: 'ip_prefix',
              display_name: 'Prefix',
              plural: 'Prefixes',
              description: null,
              field_schema: {},
              identity_keys: ['external_id'],
              ui: { columns: ['name', 'external_id', 'sync_status'] },
            },
          ],
        },
      });
    });

    const row = (index: number, syncStatus: 'active' | 'stale') => ({
      id: `00000000-0000-4000-8000-00000000000${index}`,
      object_type: 'ip_prefix',
      provider_id: 'netbox:primary',
      external_id: `prefix-${index}`,
      name: `10.0.${index}.0/24`,
      display_name: `10.0.${index}.0/24`,
      attributes: { prefix: `10.0.${index}.0/24` },
      descriptive: {},
      relationships: [],
      sync_status: syncStatus,
      maintenance_state: 'active',
      last_seen_at: syncStatus === 'stale' ? '2026-05-19T08:00:00Z' : '2026-05-20T11:00:00Z',
      created_at: '2026-05-01T00:00:00Z',
      updated_at: '2026-05-20T11:00:00Z',
    });
    const requests: string[] = [];
    await page.route(/\/api\/inventory\/objects\/ip_prefix(\?.*)?$/, async (route) => {
      const url = new URL(route.request().url());
      requests.push(url.search);
      const all = [row(1, 'active'), row(2, 'stale')];
      const items =
        url.searchParams.get('filter_sync_status') === 'stale'
          ? all.filter((item) => item.sync_status === 'stale')
          : all;
      await route.fulfill({
        status: 200,
        json: {
          items,
          total: items.length,
          page: 1,
          per_page: 25,
          total_pages: 1,
        },
      });
    });

    await page.goto('/inventory/ip_prefix');
    await expect(page.getByRole('combobox', { name: 'Object type' })).toHaveText(/Prefixes/, {
      timeout: 15000,
    });
    await expect(page.getByRole('cell', { name: '10.0.1.0/24', exact: true })).toBeVisible();
    await expect(page.getByRole('cell', { name: '10.0.2.0/24', exact: true })).toBeVisible();

    const staleBadge = page.getByRole('row', { name: /10\.0\.2\.0\/24/ }).getByText('stale');
    await expect(staleBadge).toBeVisible();
    await expect(staleBadge).toHaveAttribute('title', /Not seen since/);
    expect(requests.every((search) => search.includes('include_stale=true'))).toBe(true);
  });

  test('a connection test shows what the provider reported about the instance', async ({
    page,
  }) => {
    // The provider decides what is safe to show; the page renders whatever it sent
    // rather than interpreting it, so a NetBox release and a Git revision both
    // arrive the same way.
    await setupApiMocks(page, {
      inventoryProviders: [provider({ id: 'netbox:primary', name: 'primary' })],
      inventoryProviderTestDetails: {
        netbox_version: '4.3.0',
        netbox_full_version: '4.3.0-Docker-3.3.0',
        netbox_plugins: { netbox_dns: '1.1.4' },
        // A nested boolean: a fact a provider states plainly, and the shape most
        // easily dropped by a renderer that only counts strings and numbers.
        connection: { tls_verified: true },
      },
    });

    await page.goto('/settings/inventory-providers/netbox:primary');
    await expect(page.getByText('Next scheduled sync')).toBeVisible({
      timeout: 15000,
    });
    await page.getByRole('button', { name: 'Test' }).click();

    await expect(page.getByText('Connection successful')).toBeVisible();
    await expect(page.getByText('Netbox full version')).toBeVisible();
    await expect(page.getByText('4.3.0-Docker-3.3.0')).toBeVisible();
    await expect(page.getByText('netbox_dns 1.1.4')).toBeVisible();
    await expect(page.getByText('tls_verified true')).toBeVisible();
  });
  test('a connection test that reports nothing shows only its message', async ({ page }) => {
    await setupApiMocks(page, {
      inventoryProviders: [provider({ id: 'netbox:quiet', name: 'quiet' })],
    });

    await page.goto('/settings/inventory-providers/netbox:quiet');
    await expect(page.getByText('Next scheduled sync')).toBeVisible({
      timeout: 15000,
    });
    await page.getByRole('button', { name: 'Test' }).click();

    await expect(page.getByText('Connection successful')).toBeVisible();
    await expect(page.locator('dl').filter({ hasText: 'version' })).toHaveCount(0);
  });

  test('discovery reports what the instance serves, and only where it can be asked', async ({
    page,
  }) => {
    // The control exists only for a provider type that can describe its own instance.
    // For one with a fixed shape the route answers 409, so offering the button would be
    // offering a guaranteed error.
    await setupApiMocks(page, {
      inventoryProviders: [provider({ id: 'netbox:primary', name: 'primary' })],
      inventoryProviderCapabilities: ['read', 'query', 'sync', 'test', 'discover'],
      inventoryProviderDiscovery: {
        provider_id: 'netbox:primary',
        source_version: '4.3.0',
        added: ['netbox_dns.records'],
        updated: ['interface'],
        removed: [],
        warnings: [],
      },
    });

    await page.goto('/settings/inventory-providers/netbox:primary');
    await expect(page.getByText('Next scheduled sync')).toBeVisible({ timeout: 15000 });
    await page.getByRole('button', { name: 'Discover' }).click();

    await expect(page.getByText('This instance reports version 4.3.0.')).toBeVisible();
    await expect(page.getByText('1 new, 1 already known')).toBeVisible();
    await expect(page.getByText('netbox_dns.records')).toBeVisible();
  });

  test('discovery says what the next sync would do to devices before it does it', async ({
    page,
  }) => {
    // Discovery stores bindings and the next scheduled sync starts writing from them.
    // A binding that keys rows differently from the ones already there does not fail:
    // it writes a second set beside the first, and the first goes stale on the pass
    // after. Nothing turns red, so the only chance to notice is here, while it is
    // still a plan.
    await setupApiMocks(page, {
      inventoryProviders: [provider({ id: 'netbox:primary', name: 'primary' })],
      inventoryProviderCapabilities: ['read', 'query', 'sync', 'test', 'discover'],
      inventoryProviderDiscovery: {
        provider_id: 'netbox:primary',
        source_version: '4.3.0',
        added: [],
        updated: ['device', 'site'],
        removed: [],
        warnings: [],
        projection_plan: {
          entries: [
            {
              object_type: 'device',
              target: 'device',
              external_id_prefix: '',
              source_objects: 302,
              projects: 300,
              skipped: 2,
            },
          ],
          targets: [{ target: 'device', existing: 300, kept: 12, superseded: 288, created: 288 }],
        },
      },
    });

    await page.goto('/settings/inventory-providers/netbox:primary');
    await expect(page.getByText('Next scheduled sync')).toBeVisible({ timeout: 15000 });
    await page.getByRole('button', { name: 'Discover' }).click();

    await expect(page.getByText('12 kept, 288 new, 288 superseded')).toBeVisible();
    await expect(page.getByText(/288 existing row\(s\) are keyed differently/)).toBeVisible();
  });

  test('a type this discovery found is listed by the page that reported finding it', async ({
    page,
  }) => {
    // Two separate queries stand between "discovery found it" and "the page shows it":
    // the provider, and the object-type manifest, which is a union across every plugin
    // and every instance and keeps its data fresh for a minute. A discovery that
    // refetched only the provider would announce a new type and then not list it, which
    // reads as the discovery having done nothing.
    await setupApiMocks(page, {
      inventoryProviders: [
        provider({
          id: 'netbox:primary',
          name: 'primary',
          // Before discovery this provider serves only what its plugin declares.
          served_object_types: ['device', 'site'],
        }),
      ],
      inventoryProviderCapabilities: ['read', 'query', 'sync', 'test', 'discover'],
      inventoryProviderDiscovery: {
        provider_id: 'netbox:primary',
        source_version: '4.3.0',
        added: ['netbox_dns.records'],
        updated: [],
        removed: [],
        warnings: [],
      },
      inventoryObjectTypesAfterDiscovery: [
        {
          id: 'netbox_dns.records',
          display_name: 'DNS Record',
          plural: 'DNS Records',
          description: 'Records served by a NetBox plugin nothing shipped knows about.',
          group: 'Netbox Dns',
          columns: ['name'],
          search_fields: ['name'],
        },
      ],
    });

    await page.goto('/settings/inventory-providers/netbox:primary?tab=objects');
    await expect(page.getByText('Synced objects', { exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByText('This provider type serves devices and sites only')).toBeVisible();

    await page.getByRole('button', { name: 'Discover' }).click();

    await expect(page.getByText('This instance reports version 4.3.0.')).toBeVisible();
    // The list, not just the report: the type is on the page now.
    await expect(page.getByRole('link', { name: 'DNS Records' })).toBeVisible();
  });

  test('a family found by discovery reaches the edit form, and a double click discovers once', async ({
    page,
  }) => {
    await setupApiMocks(page, {
      inventoryProviders: [
        provider({
          id: 'netbox:primary',
          name: 'primary',
          // One family beyond devices and sites, so the form has a picker to show
          // before the discovery adds another.
          served_object_types: ['device', 'site', 'ip_prefix'],
        }),
      ],
      inventoryProviderCapabilities: ['read', 'query', 'sync', 'test', 'discover'],
      inventoryProviderDiscovery: {
        provider_id: 'netbox:primary',
        source_version: '4.3.0',
        added: ['netbox_dns.records'],
        updated: [],
        removed: [],
        warnings: [],
      },
      inventoryObjectTypesAfterDiscovery: [
        {
          id: 'netbox_dns.records',
          display_name: 'DNS Record',
          plural: 'DNS Records',
          description: null,
          group: 'Netbox Dns',
          columns: ['name'],
          search_fields: ['name'],
        },
      ],
    });

    // The edit form asks for the manifest scoped to this provider, under its own
    // query key, and keeps the answer fresh for a minute. Opening it first is what
    // leaves that answer -- no families yet -- in the cache.
    await page.goto('/settings/inventory-providers/netbox:primary/edit');
    await expect(page.getByText('Object types to sync')).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole('checkbox', { name: 'Netbox Dns' })).toHaveCount(0);
    await page.getByRole('button', { name: 'Cancel' }).click();
    await expect(page.getByText('Next scheduled sync')).toBeVisible({ timeout: 15000 });

    // Two clicks in quick succession are one discovery, not two.
    const discoveries: string[] = [];
    page.on('request', (request) => {
      if (request.method() === 'POST' && request.url().endsWith('/discover')) {
        discoveries.push(request.url());
      }
    });
    await page.getByRole('button', { name: 'Discover' }).dblclick();
    await expect(page.getByText('This instance reports version 4.3.0.')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Discover', exact: true })).toBeEnabled();
    expect(discoveries).toHaveLength(1);

    // Well inside the manifest's freshness window, and the family is there: the
    // discovery invalidated the provider-scoped manifest, not only the page's own.
    await page.getByRole('button', { name: 'Edit', exact: true }).click();
    await expect(page.getByRole('checkbox', { name: 'Netbox Dns' })).toBeVisible({
      timeout: 15000,
    });
  });

  test('a provider that cannot describe itself is not offered the control', async ({ page }) => {
    await setupApiMocks(page, {
      inventoryProviders: [provider({ id: 'netbox:primary', name: 'primary' })],
      inventoryProviderCapabilities: ['read', 'query', 'sync', 'test'],
    });

    await page.goto('/settings/inventory-providers/netbox:primary');
    await expect(page.getByText('Next scheduled sync')).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole('button', { name: 'Test' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Discover' })).toHaveCount(0);
  });
});
