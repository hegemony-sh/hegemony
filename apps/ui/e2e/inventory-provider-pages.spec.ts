// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The inventory provider list and detail pages lead with health: one word per
 * provider, a warning for a stale connection test, runs that changed nothing
 * folded away, empty object types hidden, and configuration shown as sections
 * with secrets as references.
 */

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import type { InventoryProviderConfigRead } from '../src/api/contract';

const NOW = new Date('2026-12-16T13:27:00Z');
const SECRET = "{{ secret('vault://orgs/default/secrets/netbox-token/token') }}";

function provider(overrides: Partial<InventoryProviderConfigRead>): InventoryProviderConfigRead {
  return {
    id: 'netbox:prod',
    provider_type: 'netbox',
    name: 'prod',
    enabled: true,
    config_version: 6,
    config_valid: true,
    config_errors: [],
    config_redacted: {
      url: 'https://netbox.example.test/',
      token_ref: SECRET,
      verify_tls: true,
      timeout_seconds: 10,
      status_map: { active: 'active', offline: 'disabled' },
    },
    sync_interval_seconds: 1800,
    delta_sync_enabled: true,
    last_sync_status: 'ok',
    last_sync_at: '2026-12-16T13:19:00Z',
    last_sync_error: null,
    next_sync_at: '2026-12-16T13:49:00Z',
    // Six days before NOW: older than a day, so the result is shown as stale.
    last_tested_at: '2026-12-10T19:50:00Z',
    last_test_ok: true,
    last_test_error: null,
    served_object_types: ['ip_prefix', 'vlan', 'circuit'],
    object_types: null,
    created_at: '2026-11-02T09:00:00Z',
    updated_at: '2026-12-10T19:48:00Z',
    created_by: 'admin',
    updated_by: 'admin',
    deleted_at: null,
    deleted_by: null,
    ...overrides,
  } as InventoryProviderConfigRead;
}

function objectType(id: string, displayName: string, plural: string, group: string) {
  return {
    id,
    display_name: displayName,
    plural,
    description: null,
    group,
    field_schema: {},
    query_schema: {},
    identity_keys: ['id'],
    relationships: [],
    ui: {},
  };
}

const OBJECT_TYPES = [
  objectType('ip_prefix', 'Prefix', 'Prefixes', 'ipam'),
  objectType('vlan', 'VLAN', 'VLANs', 'ipam'),
  objectType('circuit', 'Circuit', 'Circuits', 'circuits'),
];

function run(index: number, overrides: Record<string, unknown> = {}) {
  const started = new Date(Date.parse('2026-12-16T13:19:00Z') - index * 30 * 60_000);
  return {
    id: `run-${index}`,
    provider_config_id: 'netbox:prod',
    trigger_source: 'tick',
    status: 'ok',
    started_at: started.toISOString(),
    finished_at: new Date(started.getTime() + 9000).toISOString(),
    duration_ms: 9000,
    items_added: 0,
    items_updated: 0,
    items_unchanged: 100,
    items_stale: 0,
    items_restored: 0,
    sites_added: 0,
    sites_updated: 0,
    sites_stale: 0,
    sites_restored: 0,
    error_message: null,
    error_detail: null,
    error_code: null,
    retryable: null,
    ...overrides,
  };
}

/** Newest first: three quiet runs, one with changes, a failure, then two quiet runs. */
const HISTORY = [
  run(0),
  run(1),
  run(2),
  run(3, { trigger_source: 'manual', items_added: 14, items_updated: 31, items_stale: 2 }),
  run(4, { status: 'error', error_message: 'HTTP 502 from NetBox' }),
  run(5),
  run(6),
];

async function mock(page: Page, providers: InventoryProviderConfigRead[], history = HISTORY) {
  await page.clock.setFixedTime(NOW);
  await setupApiMocks(page, { inventoryProviders: providers });
  await page.route(/\/api\/inventory\/object-types(?:\?.*)?$/, (route) =>
    route.fulfill({ status: 200, json: { items: OBJECT_TYPES } }),
  );
  await page.route('**/api/inventory/object-types/counts*', (route) =>
    route.fulfill({ status: 200, json: { counts: { ip_prefix: 388, circuit: 61 } } }),
  );
  await page.route(/\/api\/inventory\/providers\/[^/?]+\/sync-history(\?.*)?$/, (route) =>
    route.fulfill({ status: 200, json: { items: history } }),
  );
}

test.describe('Inventory provider pages', () => {
  test('the list leads with health, counts what needs attention and flags a stale test', async ({
    page,
  }) => {
    await mock(page, [
      provider({}),
      provider({
        id: 'netbox:lab',
        name: 'lab',
        last_sync_status: 'error',
        last_sync_error: 'HTTP 401 Unauthorized',
        last_tested_at: '2026-12-16T13:00:00Z',
      }),
    ]);
    await page.goto('/settings/inventory-providers');

    const prodRow = page.getByRole('row', { name: /\bprod\b/ });
    await expect(prodRow.getByText('Healthy', { exact: true })).toBeVisible({ timeout: 15000 });
    await expect(prodRow.getByText(/^Connection tested 5d ago$/)).toBeVisible();

    const labRow = page.getByRole('row', { name: /lab/ });
    await expect(labRow.getByText('Failing', { exact: true })).toBeVisible();
    await expect(labRow.getByText('HTTP 401 Unauthorized')).toBeVisible();
    // A failing provider shows its error, not a stale-test warning.
    await expect(labRow.getByText(/Connection tested/)).toHaveCount(0);

    await expect(page.getByText('Need attention')).toBeVisible();
    await expect(page.getByText('What installed providers can sync')).toBeVisible();
    // Object types are summarized by group rather than listed one by one.
    await expect(page.getByText('IPAM', { exact: true })).toBeVisible();
    await expect(page.getByText('1 of 2 types')).toBeVisible();
    await expect(page.getByRole('link', { name: 'Prefix' })).toHaveCount(0);
  });

  test('recent syncs fold runs that changed nothing, but never a failure', async ({ page }) => {
    await mock(page, [provider({})]);
    await page.goto('/settings/inventory-providers/netbox:prod');

    await expect(page.getByText('Recent syncs')).toBeVisible({ timeout: 15000 });
    await expect(page.getByText('3 runs with no changes')).toBeVisible();
    await expect(page.getByText('2 runs with no changes')).toBeVisible();
    await expect(page.getByText('+14 added · 31 updated · 2 stale')).toBeVisible();
    await expect(page.getByText('HTTP 502 from NetBox')).toBeVisible();
    await expect(page.getByText('No changes', { exact: true })).toHaveCount(0);

    await page.getByRole('button', { name: 'Show' }).first().click();
    await expect(page.getByText('No changes', { exact: true })).toHaveCount(3);

    // The connection test is six days old, which the card says.
    await expect(page.getByText('result may be out of date', { exact: false })).toBeVisible();
  });

  test('the objects tab hides empty types until asked, and opens lists for this provider', async ({
    page,
  }) => {
    await mock(page, [provider({})]);
    await page.goto('/settings/inventory-providers/netbox:prod?tab=objects');

    await expect(page.getByText('Synced objects', { exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('link', { name: 'Prefixes' })).toHaveAttribute(
      'href',
      '/inventory/ip_prefix?provider=netbox%3Aprod',
    );
    await expect(page.getByRole('link', { name: 'Circuits' })).toBeVisible();
    await expect(page.getByRole('link', { name: 'VLANs' })).toHaveCount(0);

    await page.getByLabel('Hide types with no records (1)').uncheck();
    await expect(page.getByRole('link', { name: 'VLANs' })).toBeVisible();
  });

  test("record counts are this provider's own, not the organization total", async ({ page }) => {
    await mock(page, [provider({})]);
    // Another provider also syncs prefixes: the unscoped count is the shared total.
    await page.route('**/api/inventory/object-types/counts*', (route) => {
      const scoped = new URL(route.request().url()).searchParams.get('provider_id');
      const prefixes = scoped === 'netbox:prod' ? 12 : 400;
      return route.fulfill({ status: 200, json: { counts: { ip_prefix: prefixes } } });
    });
    await page.goto('/settings/inventory-providers/netbox:prod?tab=objects');

    const row = page.getByRole('row', { name: /Prefixes/ });
    await expect(row).toContainText('12', { timeout: 15000 });
    await expect(row).not.toContainText('400');
  });

  test('the configuration tab shows a secret as a reference and keeps the raw JSON', async ({
    page,
  }) => {
    await mock(page, [provider({})]);
    await page.goto('/settings/inventory-providers/netbox:prod?tab=configuration');

    await expect(page.getByText('Status map')).toBeVisible({ timeout: 15000 });
    await expect(page.getByText('vault://orgs/default/secrets/netbox-token/token')).toBeVisible();
    await expect(page.getByText(SECRET)).toHaveCount(0);
    await expect(page.getByText('10.0s')).toBeVisible();

    await page.getByRole('button', { name: 'Raw JSON' }).click();
    await expect(page.getByText(/"token_ref": "\{\{ secret/)).toBeVisible();
  });

  test('the history tab is linkable and can hide runs that changed nothing', async ({ page }) => {
    await mock(page, [provider({})]);
    await page.goto('/settings/inventory-providers/netbox:prod');
    await page.getByRole('tab', { name: /Sync history/ }).click();
    await expect(page).toHaveURL(/\?tab=history$/);

    await expect(page.getByRole('row', { name: /tick/ })).toHaveCount(6, { timeout: 15000 });
    await page.getByLabel('Hide runs with no changes').check();
    // The run with changes stays, and so does the failure, which changed nothing.
    await expect(page.getByRole('row', { name: /manual/ })).toHaveCount(1);
    await expect(page.getByRole('row', { name: /tick/ })).toHaveCount(1);
    await expect(page.getByRole('row', { name: /HTTP 502 from NetBox/ })).toHaveCount(1);
  });

  test('a run that only restored sites counts as a change', async ({ page }) => {
    await mock(page, [provider({})], [run(0), run(1, { sites_restored: 2 }), run(2)]);
    await page.goto('/settings/inventory-providers/netbox:prod');

    await expect(page.getByText('Recent syncs')).toBeVisible({ timeout: 15000 });
    await expect(page.getByText('2 site changes')).toBeVisible();
    await expect(page.getByText('No changes', { exact: true })).toHaveCount(2);
  });

  test('a manual sync refreshes the imported totals', async ({ page }) => {
    await mock(page, [provider({})]);
    let synced = false;
    page.on('request', (request) => {
      if (
        request.method() === 'POST' &&
        /\/inventory\/providers\/[^/]+\/sync$/.test(request.url())
      ) {
        synced = true;
      }
    });
    await page.route('**/api/inventory/provider-inventory', (route) =>
      route.fulfill({
        status: 200,
        json: {
          items: [
            {
              provider_id: 'netbox:prod',
              provider_exists: true,
              provider_deleted: false,
              provider_type: 'netbox',
              provider_name: 'prod',
              device_count: synced ? 7 : 0,
              site_count: synced ? 2 : 0,
              object_count: synced ? 40 : 0,
              sync_history_count: 7,
              total_count: synced ? 49 : 0,
            },
          ],
        },
      }),
    );
    await page.goto('/settings/inventory-providers/netbox:prod');
    await expect(page.getByText('7 devices')).toHaveCount(0, { timeout: 15000 });
    await expect(page.getByText(/^0 devices/)).toBeVisible();

    await page.getByRole('button', { name: 'Sync Now' }).click();
    await expect(page.getByText(/^7 devices · 2 sites/)).toBeVisible();
  });
});
