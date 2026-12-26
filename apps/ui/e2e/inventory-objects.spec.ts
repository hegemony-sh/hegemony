// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * One object-type page lists every provider's rows together, so the table
 * names the provider on each row and filters by it, the selection lives in
 * the URL, and a provider's own page links to its lists with that filter
 * preset.
 */

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createDevice, createInventoryProvider } from './mocks/factories';
import type { InventoryObjectRead, InventoryProviderConfigRead } from '../src/api/contract';

function provider(id: string, name: string): InventoryProviderConfigRead {
  return createInventoryProvider({
    id,
    name,
    config_redacted: { url: `https://${name}.example.test`, token_ref: '***' },
    last_sync_status: 'ok',
    last_sync_at: '2026-05-20T11:00:00Z',
    created_at: '2026-05-20T09:00:00Z',
    updated_at: '2026-05-20T09:30:00Z',
    created_by: 'admin',
    updated_by: 'admin',
  });
}

let nextId = 1;

function prefix(index: number, providerId: string): InventoryObjectRead {
  const serial = String(nextId++).padStart(4, '0');
  return {
    id: `00000000-0000-4000-8000-00000000${serial}`,
    object_type: 'ip_prefix',
    provider_id: providerId,
    external_id: `prefix-${index}`,
    name: `10.0.${index}.0/24`,
    display_name: `10.0.${index}.0/24`,
    attributes: { prefix: `10.0.${index}.0/24` },
    descriptive: {},
    relationships: [],
    sync_status: 'active',
    maintenance_state: 'active',
    last_seen_at: '2026-05-20T11:00:00Z',
    created_at: '2026-05-01T00:00:00Z',
    updated_at: '2026-05-20T11:00:00Z',
  } as InventoryObjectRead;
}

async function mockPrefixType(page: Page) {
  await page.route('**/api/inventory/object-types/counts*', async (route) => {
    await route.fulfill({ status: 200, json: { counts: { ip_prefix: 3 } } });
  });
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
            ui: { columns: ['name', 'external_id'] },
          },
        ],
      },
    });
  });
}

function objectTypeManifest(id: string, displayName: string, plural: string) {
  return {
    id,
    display_name: displayName,
    plural,
    description: null,
    field_schema: {},
    identity_keys: ['external_id'],
    ui: { columns: ['name', 'external_id'] },
  };
}

/**
 * Two types with rows and one registered type without, plus the counts that say so —
 * the shape a plugin that declares far more than a provider reads produces.
 */
async function mockTwoTypes(page: Page, countsRequests: string[] = []) {
  await page.route(/\/api\/inventory\/object-types(?:\?.*)?$/, async (route) => {
    await route.fulfill({
      status: 200,
      json: {
        items: [
          objectTypeManifest('ip_prefix', 'Prefix', 'Prefixes'),
          objectTypeManifest('vlan', 'VLAN', 'VLANs'),
          objectTypeManifest('journal_entry', 'Journal Entry', 'Journal Entries'),
        ],
      },
    });
  });
  await page.route('**/api/inventory/object-types/counts*', async (route) => {
    countsRequests.push(new URL(route.request().url()).search);
    await route.fulfill({ status: 200, json: { counts: { ip_prefix: 3, vlan: 2 } } });
  });
}

/** Serve `rows`, honouring the exact `provider_id` filter the page sends. */
async function mockPrefixes(page: Page, rows: InventoryObjectRead[], requests: string[]) {
  await page.route(/\/api\/inventory\/objects\/ip_prefix(\?.*)?$/, async (route) => {
    const url = new URL(route.request().url());
    requests.push(url.search);
    const wanted = url.searchParams.getAll('provider_id');
    const items = wanted.length > 0 ? rows.filter((row) => wanted.includes(row.provider_id)) : rows;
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
}

test.describe('Inventory objects from several providers', () => {
  test('the list names each row’s provider and filters by it', async ({ page }) => {
    await setupApiMocks(page, {
      inventoryProviders: [provider('netbox:prod', 'prod'), provider('netbox:lab', 'lab')],
    });
    await mockPrefixType(page);
    const requests: string[] = [];
    // The same prefix from two providers is two rows.
    await mockPrefixes(
      page,
      [prefix(1, 'netbox:prod'), prefix(1, 'netbox:lab'), prefix(2, 'netbox:lab')],
      requests,
    );

    await page.goto('/inventory/ip_prefix');
    await expect(page.getByRole('combobox', { name: 'Object type' })).toHaveText(/Prefixes/, {
      timeout: 15000,
    });
    await expect(page.getByRole('columnheader', { name: /Provider/ })).toBeVisible();

    const duplicates = page.getByRole('row', { name: /10\.0\.1\.0\/24/ });
    await expect(duplicates).toHaveCount(2);
    await expect(duplicates.filter({ hasText: 'netbox: prod' })).toHaveCount(1);
    await expect(duplicates.filter({ hasText: 'netbox: lab' })).toHaveCount(1);

    // Filtering sends exact provider ids and records the choice in the URL.
    await page.getByRole('combobox', { name: 'Filter Provider' }).click();
    await page.getByRole('option', { name: 'netbox: lab' }).click();
    await page.keyboard.press('Escape');
    await expect(page).toHaveURL(/provider=netbox%3Alab/);
    await expect(page.getByRole('row', { name: /10\.0\.1\.0\/24/ })).toHaveCount(1);
    await expect(page.getByRole('cell', { name: '10.0.2.0/24', exact: true })).toBeVisible();
    expect(requests.at(-1)).toContain('provider_id=netbox%3Alab');
    expect(requests.at(-1)).not.toContain('filter_provider_id');
  });

  test('a ?provider= link opens the list already scoped to that provider', async ({ page }) => {
    await setupApiMocks(page, {
      inventoryProviders: [provider('netbox:prod', 'prod'), provider('netbox:lab', 'lab')],
    });
    await mockPrefixType(page);
    const requests: string[] = [];
    await mockPrefixes(page, [prefix(1, 'netbox:prod'), prefix(1, 'netbox:lab')], requests);

    await page.goto('/inventory/ip_prefix?provider=netbox%3Aprod');
    await expect(page.getByRole('combobox', { name: 'Object type' })).toHaveText(/Prefixes/, {
      timeout: 15000,
    });
    await expect(page.getByRole('row', { name: /10\.0\.1\.0\/24/ })).toHaveCount(1);
    await expect(page.getByRole('combobox', { name: 'Filter Provider' })).toHaveText(
      /netbox: prod/,
    );
    expect(requests.length).toBeGreaterThan(0);
    expect(requests.every((search) => search.includes('provider_id=netbox%3Aprod'))).toBe(true);

    // Clearing the filter clears the URL too.
    await page.getByRole('button', { name: 'Clear Provider filter' }).click();
    await expect(page).not.toHaveURL(/provider=/);
    await expect(page.getByRole('row', { name: /10\.0\.1\.0\/24/ })).toHaveCount(2);
    expect(requests.at(-1)).not.toContain('provider_id');
  });

  test('a provider’s page links to its own object lists', async ({ page }) => {
    await setupApiMocks(page, {
      inventoryProviders: [provider('netbox:prod', 'prod')],
    });
    await mockPrefixType(page);
    await page.route('**/api/inventory/provider-types', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          items: [
            {
              provider_type: 'netbox',
              display_name: 'NetBox',
              capabilities: ['read', 'query', 'sync', 'test'],
              supported_resources: ['device', 'site', 'ip_prefix'],
              config_schema: { type: 'object' },
              default_config: {},
              description: 'NetBox inventory provider',
            },
          ],
        },
      });
    });
    const requests: string[] = [];
    await mockPrefixes(page, [prefix(1, 'netbox:prod')], requests);

    await page.goto('/settings/inventory-providers/netbox:prod?tab=objects');
    await expect(page.getByText('Synced objects', { exact: true })).toBeVisible({
      timeout: 15000,
    });
    await page.getByRole('link', { name: 'Prefixes' }).click();

    await expect(page).toHaveURL(/\/inventory\/ip_prefix\?provider=netbox%3Aprod/);
    await expect(page.getByRole('combobox', { name: 'Object type' })).toHaveText(/Prefixes/, {
      timeout: 15000,
    });
    await expect(page.getByRole('combobox', { name: 'Filter Provider' })).toHaveText(
      /netbox: prod/,
    );
    expect(requests.at(-1)).toContain('provider_id=netbox%3Aprod');
  });

  test('a failed object-type load says so instead of claiming there are none', async ({ page }) => {
    await setupApiMocks(page, { inventoryProviders: [provider('netbox:prod', 'prod')] });
    await page.route('**/api/inventory/provider-types', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          items: [
            {
              provider_type: 'netbox',
              display_name: 'NetBox',
              capabilities: ['read', 'query', 'sync', 'test'],
              supported_resources: ['device', 'site', 'ip_prefix'],
              config_schema: { type: 'object' },
              default_config: {},
              description: 'NetBox inventory provider',
            },
          ],
        },
      });
    });
    await page.route(/\/api\/inventory\/object-types(?:\?.*)?$/, async (route) => {
      await route.fulfill({ status: 500, json: { detail: 'object types unavailable' } });
    });

    await page.goto('/settings/inventory-providers/netbox:prod?tab=objects');
    await expect(page.getByText('Synced objects', { exact: true })).toBeVisible({
      timeout: 15000,
    });
    // An unanswered request must not read as "this provider type has no object
    // types" — that is a statement about the provider, not about the request.
    await expect(page.getByText(/object types unavailable/)).toBeVisible({ timeout: 20000 });
    await expect(page.getByText('it registers no other object types')).toHaveCount(0);
  });

  test('the objects page says so when the object types cannot be loaded', async ({ page }) => {
    await setupApiMocks(page);
    await page.route(/\/api\/inventory\/object-types(?:\?.*)?$/, async (route) => {
      await route.fulfill({ status: 403, json: { detail: 'Insufficient permissions' } });
    });
    await page.route('**/api/inventory/object-types/counts*', async (route) => {
      await route.fulfill({ status: 403, json: { detail: 'Insufficient permissions' } });
    });

    await page.goto('/inventory');

    await expect(page.getByText('Failed to load object types')).toBeVisible({ timeout: 15000 });
    await expect(page.getByText('Loading…')).toHaveCount(0);
  });

  test('a failed types load is not reported as nothing synced', async ({ page }) => {
    await setupApiMocks(page);
    await page.route(/\/api\/inventory\/object-types(?:\?.*)?$/, async (route) => {
      await route.fulfill({ status: 500, json: { detail: 'object types unavailable' } });
    });
    await page.route('**/api/inventory/object-types/counts*', async (route) => {
      await route.fulfill({ status: 200, json: { counts: { ip_prefix: 3 } } });
    });

    await page.goto('/inventory');

    await expect(page.getByText('Failed to load object types')).toBeVisible({ timeout: 15000 });
    await expect(page.getByText('No object type to show')).toHaveCount(0);
    await expect(page.getByText('No objects synced yet')).toHaveCount(0);
  });

  test('the inventory menu is Sites, Devices and Objects — not one entry per type', async ({
    page,
  }) => {
    // A sidebar with Inventory open is taller than 720px; below that the menu
    // moves behind the header's menu button, so give it room like the other
    // sidebar tests do.
    await page.setViewportSize({ width: 1280, height: 900 });
    await setupApiMocks(page, { inventoryProviders: [provider('netbox:prod', 'prod')] });
    await mockTwoTypes(page);

    await page.goto('/home');
    const inventory = page.getByRole('button', { name: 'Inventory' });
    await expect(inventory).toBeVisible({ timeout: 15000 });
    await inventory.click();

    const sidebar = page.getByRole('complementary');
    await expect(sidebar.getByRole('link', { name: 'Sites' })).toBeVisible();
    await expect(sidebar.getByRole('link', { name: 'Devices' })).toBeVisible();
    await expect(sidebar.getByRole('link', { name: 'Objects' })).toBeVisible();
    // The menu no longer grows with the registry: the type is chosen on the page.
    await expect(sidebar.getByRole('link', { name: 'Prefixes' })).toHaveCount(0);
    await expect(sidebar.getByRole('link', { name: 'Journal Entries' })).toHaveCount(0);
  });

  test('the objects page picks a type, and /inventory lands on a synced one', async ({ page }) => {
    await setupApiMocks(page, { inventoryProviders: [provider('netbox:prod', 'prod')] });
    const countsRequests: string[] = [];
    await mockTwoTypes(page, countsRequests);
    const requests: string[] = [];
    await mockPrefixes(page, [prefix(1, 'netbox:prod')], requests);
    await page.route(/\/api\/inventory\/objects\/vlan(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { items: [], total: 0, page: 1, per_page: 25, total_pages: 1 },
      });
    });

    // The menu entry carries no type; the page redirects to the first synced one.
    await page.goto('/inventory');
    await expect(page).toHaveURL(/\/inventory\/ip_prefix$/, { timeout: 15000 });
    await expect(page.getByRole('heading', { name: /Objects/ })).toBeVisible();

    const picker = page.getByRole('combobox', { name: 'Object type' });
    await expect(picker).toHaveText(/Prefixes/);
    // Only synced types are offered — journal entries are registered with no rows.
    await picker.click();
    await expect(page.getByRole('option', { name: 'VLANs' })).toBeVisible();
    await expect(page.getByRole('option', { name: 'Journal Entries' })).toHaveCount(0);

    // Choosing a type swaps the table and the URL, so the choice is shareable.
    await page.getByRole('option', { name: 'VLANs' }).click();
    await expect(page).toHaveURL(/\/inventory\/vlan$/);
    await expect(picker).toHaveText(/VLANs/);

    // The counts behind this picker see what the table sees. Untick a type and its
    // rows go stale rather than vanish: counting only active ones would drop the type
    // out of the picker while its page still lists everything it holds.
    expect(countsRequests.length).toBeGreaterThan(0);
    expect(countsRequests.every((search) => search.includes('include_stale=true'))).toBe(true);
  });

  test('a provider filter survives a type change; a deep link still opens its type', async ({
    page,
  }) => {
    await setupApiMocks(page, {
      inventoryProviders: [provider('netbox:prod', 'prod'), provider('netbox:lab', 'lab')],
    });
    await mockTwoTypes(page);
    const requests: string[] = [];
    await mockPrefixes(page, [prefix(1, 'netbox:lab')], requests);
    await page.route(/\/api\/inventory\/objects\/vlan(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { items: [], total: 0, page: 1, per_page: 25, total_pages: 1 },
      });
    });

    // A bookmarked type URL with a provider preset still opens exactly that view.
    await page.goto('/inventory/ip_prefix?provider=netbox%3Alab');
    await expect(page.getByRole('combobox', { name: 'Object type' })).toHaveText(/Prefixes/, {
      timeout: 15000,
    });

    // A provider scopes every type alike, so it is kept across the switch.
    await page.getByRole('combobox', { name: 'Object type' }).click();
    await page.getByRole('option', { name: 'VLANs' }).click();
    await expect(page).toHaveURL(/\/inventory\/vlan\?provider=netbox%3Alab$/);
  });

  test('the landing page waits for counts rather than guessing an empty type', async ({ page }) => {
    await setupApiMocks(page, { inventoryProviders: [provider('netbox:prod', 'prod')] });
    // Manifests answer immediately and list the empty type FIRST; the counts arrive late.
    // Redirecting on the manifests alone would strand the reader on journal entries.
    await page.route(/\/api\/inventory\/object-types(?:\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          items: [
            objectTypeManifest('journal_entry', 'Journal Entry', 'Journal Entries'),
            objectTypeManifest('ip_prefix', 'Prefix', 'Prefixes'),
          ],
        },
      });
    });
    await page.route('**/api/inventory/object-types/counts*', async (route) => {
      await new Promise((resolve) => setTimeout(resolve, 1200));
      await route.fulfill({ status: 200, json: { counts: { ip_prefix: 3 } } });
    });
    const requests: string[] = [];
    await mockPrefixes(page, [prefix(1, 'netbox:prod')], requests);

    await page.goto('/inventory');
    await expect(page).toHaveURL(/\/inventory\/ip_prefix$/, { timeout: 15000 });
    await expect(page.getByRole('combobox', { name: 'Object type' })).toHaveText(/Prefixes/);
  });

  test('rows whose plugin is gone are named, not reported as nothing synced', async ({ page }) => {
    await setupApiMocks(page, { inventoryProviders: [provider('netbox:prod', 'prod')] });
    // A plugin synced these and was then removed: the counts still report the rows, but
    // nothing registers a spec, so the list route has no columns to render them with.
    await page.route(/\/api\/inventory\/object-types(?:\?.*)?$/, async (route) => {
      await route.fulfill({ status: 200, json: { items: [] } });
    });
    await page.route('**/api/inventory/object-types/counts*', async (route) => {
      await route.fulfill({ status: 200, json: { counts: { wireless_lan: 4 } } });
    });

    await page.goto('/inventory');
    // Not "No objects synced yet" — four rows exist, they just have no page.
    await expect(page.getByText('No object type to show')).toBeVisible({ timeout: 15000 });
    await expect(page.getByText(/wireless_lan/)).toBeVisible();

    // Opening one by URL says why it cannot be listed rather than failing anonymously.
    await page.route(/\/api\/inventory\/objects\/wireless_lan(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 404,
        json: { detail: 'Unknown inventory object type: wireless_lan' },
      });
    });
    await page.goto('/inventory/wireless_lan');
    await expect(page.getByText('No plugin describes this object type')).toBeVisible({
      timeout: 15000,
    });
  });

  test('the provider form chooses which object types to sync', async ({ page }) => {
    await setupApiMocks(page, {
      inventoryProviders: [{ ...provider('netbox:prod', 'prod'), object_types: ['vlan'] }],
    });
    await page.route('**/api/inventory/provider-types', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          items: [
            {
              provider_type: 'netbox',
              display_name: 'NetBox',
              capabilities: ['read', 'query', 'sync', 'test'],
              supported_resources: ['device', 'site', 'ip_prefix', 'vlan', 'rack'],
              config_schema: {
                type: 'object',
                properties: {
                  // A pydantic `list[str] | None` and a plain dict: the JSON editor
                  // used to show `{}` for both.
                  allowed_tags: {
                    title: 'Allowed Tags',
                    anyOf: [{ type: 'array', items: { type: 'string' } }, { type: 'null' }],
                  },
                  status_map: { title: 'Status Map', type: 'object' },
                },
              },
              default_config: {},
              description: 'NetBox inventory provider',
            },
          ],
        },
      });
    });
    await page.route(/\/api\/inventory\/object-types(?:\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          items: [
            { ...objectTypeManifest('ip_prefix', 'Prefix', 'Prefixes'), group: 'IPAM' },
            { ...objectTypeManifest('vlan', 'VLAN', 'VLANs'), group: 'IPAM' },
            { ...objectTypeManifest('rack', 'Rack', 'Racks'), group: 'DCIM' },
          ],
        },
      });
    });
    const created: Array<Record<string, unknown>> = [];
    const patched: Array<Record<string, unknown>> = [];
    await page.route(/\/api\/inventory\/providers(\?.*)?$/, async (route) => {
      if (route.request().method() === 'POST') {
        created.push(route.request().postDataJSON() as Record<string, unknown>);
      }
      await route.fallback();
    });
    await page.route(/\/api\/inventory\/providers\/[^/?]+(\?.*)?$/, async (route) => {
      if (route.request().method() === 'PATCH') {
        patched.push(route.request().postDataJSON() as Record<string, unknown>);
      }
      await route.fallback();
    });

    // Create: devices and sites are shown but not deselectable, nothing else is ticked,
    // and the families are a tree rather than a row of checkboxes.
    await page.goto('/settings/inventory-providers/new');
    await expect(page.getByRole('heading', { name: /New Inventory Provider/ })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByText('Object types to sync')).toBeVisible();
    // An unset advanced field reads as its own shape: a nullable list is null, not the
    // empty object that looked like a value someone had to replace.
    await expect(page.getByLabel('Allowed Tags')).toHaveValue('null');
    await expect(page.getByLabel('Status Map')).toHaveValue('{}');
    // Emptying a box means "no value", which for a non-nullable field is its empty
    // shape. Submitting the raw parse would send null against a schema forbidding it,
    // while the box went on showing {}.
    await page.getByLabel('Status Map').fill('');
    await expect(page.getByText('Always synced', { exact: true })).toBeVisible();
    await expect(page.getByRole('checkbox', { name: 'Devices' })).toBeChecked();
    await expect(page.getByRole('checkbox', { name: 'Devices' })).toBeDisabled();
    await expect(page.getByRole('checkbox', { name: 'Sites' })).toBeDisabled();
    // Sites pulls more than the sites: a provider stores whatever it puts above them.
    await expect(page.getByText('and the hierarchy each provider places above them')).toBeVisible();
    // Collapsed until asked: nothing is selected, so nothing inside needs showing.
    await expect(page.getByRole('checkbox', { name: 'IPAM' })).not.toBeChecked();
    await expect(page.getByRole('checkbox', { name: 'DCIM' })).not.toBeChecked();
    await expect(page.getByRole('checkbox', { name: 'VLANs' })).toHaveCount(0);
    await page.getByRole('button', { name: 'Expand IPAM' }).click();
    await expect(page.getByRole('checkbox', { name: 'Prefixes' })).not.toBeChecked();
    await page.getByRole('checkbox', { name: 'VLANs' }).check();
    await page.getByLabel('Name *').fill('scoped');
    await page.getByRole('button', { name: 'Create Provider' }).click();
    await page.waitForURL('**/settings/inventory-providers/provider-*');
    expect(created.at(-1)?.object_types).toEqual(['vlan']);
    expect((created.at(-1)?.config as Record<string, unknown>)?.status_map).toEqual({});

    // Detail: a type the provider does not sync says so, but still links to its rows.
    await page.goto('/settings/inventory-providers/netbox:prod?tab=objects');
    await expect(page.getByText('Synced objects', { exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('link', { name: 'Prefixes' })).toBeVisible();
    await expect(page.getByRole('link', { name: 'VLANs' })).toBeVisible();
    await expect(page.getByText('not synced')).toHaveCount(2);

    // Edit: the stored selection opens the family holding it, and a family checkbox
    // takes all of it. Ticking every family means "all", which is stored as null.
    await page.goto('/settings/inventory-providers/netbox:prod/edit');
    await expect(page.getByRole('checkbox', { name: 'VLANs' })).toBeChecked({ timeout: 15000 });
    await expect(page.getByRole('checkbox', { name: 'Prefixes' })).not.toBeChecked();
    await expect(page.getByText('1 of 2')).toBeVisible();
    await page.getByRole('checkbox', { name: 'IPAM' }).check();
    await expect(page.getByRole('checkbox', { name: 'Prefixes' })).toBeChecked();
    await page.getByRole('checkbox', { name: 'DCIM' }).check();
    await page.getByRole('button', { name: 'Save Changes' }).click();
    await page.waitForURL('**/settings/inventory-providers/netbox:prod');
    expect(patched.at(-1)?.object_types).toBeNull();
    await page.getByRole('tab', { name: /Objects/ }).click();
    await expect(page.getByText('Synced objects', { exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByText('not synced')).toHaveCount(0);
  });

  test('a reader who cannot list providers keeps the ones they have seen', async ({ page }) => {
    // Listing providers is a separate policy from listing their objects, so this
    // reader's filter options can only come from the rows on screen -- and a
    // provider filter narrows those rows.
    await setupApiMocks(page, { inventoryProviders: [] });
    await page.route('**/api/auth/capabilities', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        json: {
          items: [
            {
              method: 'GET',
              path: '/inventory/providers',
              policy: 'inventory_provider:view',
              allowed: false,
            },
          ],
        },
      });
    });
    await mockPrefixType(page);
    const requests: string[] = [];
    await mockPrefixes(page, [prefix(1, 'netbox:prod'), prefix(2, 'netbox:lab')], requests);

    await page.goto('/inventory/ip_prefix');
    await expect(page.getByRole('combobox', { name: 'Object type' })).toHaveText(/Prefixes/, {
      timeout: 15000,
    });
    // No provider list to name them, so the ids stand in.
    await expect(page.getByRole('cell', { name: 'netbox:prod' })).toBeVisible();

    await page.getByRole('combobox', { name: 'Filter Provider' }).click();
    await page.getByRole('option', { name: 'netbox:lab' }).click();
    await page.keyboard.press('Escape');
    await expect(page).toHaveURL(/provider=netbox%3Alab/);
    await expect(page.getByRole('row', { name: /10\.0\.1\.0\/24/ })).toHaveCount(0);

    // Only one provider is in the rows now, but the other is still offered:
    // otherwise this filter could narrow and never widen again.
    await page.getByRole('combobox', { name: 'Filter Provider' }).click();
    await page.getByRole('option', { name: 'netbox:prod' }).click();
    await page.keyboard.press('Escape');
    await expect(page.getByRole('row', { name: /10\.0\.1\.0\/24/ })).toHaveCount(1);
    await expect(page.getByRole('cell', { name: '10.0.2.0/24', exact: true })).toBeVisible();
    expect(requests.at(-1)).toContain('provider_id=netbox%3Aprod');
  });

  test('a filter keystroke keeps the chosen sort, and back brings the filter back', async ({
    page,
  }) => {
    // A sidebar with Inventory open is taller than 720px; below that the menu
    // moves behind the header's menu button, so give it room like the other
    // sidebar tests do.
    await page.setViewportSize({ width: 1280, height: 900 });
    await setupApiMocks(page, { inventoryProviders: [provider('netbox:prod', 'prod')] });
    await mockPrefixType(page);
    // Served the way the API serves them -- ordered and filtered as asked -- so the
    // first row on screen says which sort and filter are in force. Requests are no
    // evidence here: an order the page already fetched comes back from the cache.
    const rows = [prefix(1, 'netbox:prod'), prefix(2, 'netbox:prod'), prefix(12, 'netbox:prod')];
    await page.route(/\/api\/inventory\/objects\/ip_prefix(\?.*)?$/, async (route) => {
      const url = new URL(route.request().url());
      const wanted = url.searchParams.get('filter_name') ?? '';
      const direction = url.searchParams.get('sort_dir') === 'desc' ? -1 : 1;
      const items = rows
        .filter((row) => row.name.includes(wanted))
        .sort((a, b) => direction * (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
      await route.fulfill({
        status: 200,
        json: { items, total: items.length, page: 1, per_page: 25, total_pages: 1 },
      });
    });
    const firstRow = page
      .getByRole('row')
      .filter({ has: page.getByRole('cell', { name: /\/24$/ }) })
      .first();

    await page.goto('/inventory/ip_prefix');
    await expect(page.getByRole('combobox', { name: 'Object type' })).toHaveText(/Prefixes/, {
      timeout: 15000,
    });
    await expect(firstRow).toContainText('10.0.1.0/24');

    // Name sorts ascending by default; one click turns it around.
    const nameHeader = page
      .getByRole('columnheader', { name: 'Name', exact: true })
      .getByRole('button');
    await nameHeader.click();
    await expect(firstRow).toContainText('10.0.2.0/24');

    // Typing a filter used to undo that: every keystroke rewrote the URL, and the
    // URL was what reset the sort. Descending, 10.0.12 comes before 10.0.1.
    const nameFilter = page.getByPlaceholder('Filter').first();
    await nameFilter.fill('10.0.1');
    await expect(page).toHaveURL(/filter_name=10\.0\.1$/);
    await expect(firstRow).toContainText('10.0.12.0/24');
    await expect(page.getByRole('cell', { name: '10.0.2.0/24', exact: true })).toHaveCount(0);

    // The menu's Objects entry lands on the same type with no filter, as a new
    // history entry (its redirect replaces only the bare /inventory step).
    const inventory = page.getByRole('button', { name: 'Inventory' });
    if ((await inventory.getAttribute('aria-expanded')) !== 'true') {
      await inventory.click();
    }
    await page.getByRole('complementary').getByRole('link', { name: 'Objects' }).click();
    await expect(page).toHaveURL(/\/inventory\/ip_prefix$/);
    await expect(nameFilter).toHaveValue('');
    await expect(firstRow).toContainText('10.0.1.0/24');
    await nameHeader.click();
    await expect(firstRow).toContainText('10.0.2.0/24');

    // Back restores the filter from the URL, and only the filter: the sort stays.
    await page.goBack();
    await expect(page).toHaveURL(/filter_name=10\.0\.1$/);
    await expect(nameFilter).toHaveValue('10.0.1');
    await expect(firstRow).toContainText('10.0.12.0/24');
  });
});

/**
 * A NetBox provider type whose config carries an inventory filter, and a device
 * family that advertises a few filters -- the shape the filter builder is built for.
 */
async function mockNetboxFilterSchema(page: Page) {
  await page.route('**/api/inventory/provider-types', async (route) => {
    await route.fulfill({
      status: 200,
      json: {
        items: [
          {
            provider_type: 'netbox',
            display_name: 'NetBox',
            description: 'NetBox inventory',
            capabilities: ['read', 'discover'],
            supported_resources: ['device', 'site'],
            config_schema: {
              type: 'object',
              properties: {
                inventory_filter: { type: 'object' },
              },
            },
            default_config: { inventory_filter: {} },
          },
        ],
      },
    });
  });
  await page.route(/\/api\/inventory\/object-types(?:\?.*)?$/, async (route) => {
    await route.fulfill({
      status: 200,
      json: {
        items: [
          {
            ...objectTypeManifest('device', 'Device', 'Devices'),
            query_schema: {
              type: 'object',
              properties: {
                name: { type: 'string' },
                name__ic: { type: 'string' },
                tenant: { type: 'string' },
                tenant__n: { type: 'string' },
              },
            },
          },
        ],
      },
    });
  });
}

test('inventory filters offer only advertised filter operations', async ({ page }) => {
  await setupApiMocks(page, { inventoryProviders: [] });
  await mockNetboxFilterSchema(page);
  await page.goto('/settings/inventory-providers/new');
  await expect(page.getByText('Inventory filters', { exact: true })).toBeVisible();
  await expect(page.getByLabel('NetBox tenant slug')).toBeVisible();
  await expect(page.getByRole('button', { name: 'New scope' })).toHaveCount(0);
  await page.getByRole('button', { name: 'Add rule' }).click();
  await page.getByLabel('Filter operator', { exact: true }).click();
  await expect(page.getByRole('option', { name: 'contains', exact: true })).toBeVisible();
  await expect(page.getByRole('option', { name: 'greater than', exact: true })).toHaveCount(0);
  await page.getByRole('option', { name: 'contains', exact: true }).click();
  await page.getByLabel('Filter field', { exact: true }).click();
  await page.getByRole('option', { name: 'tenant', exact: true }).click();
  await expect(page.getByLabel('Filter operator', { exact: true })).toHaveText('equals');
  await page.getByLabel('Filter operator', { exact: true }).click();
  await expect(page.getByRole('option', { name: 'does not equal', exact: true })).toBeVisible();
  await expect(page.getByRole('option', { name: 'contains', exact: true })).toHaveCount(0);
});

const TENANT_SLUG_SHAPE =
  'Use lowercase letters and digits, with - or _ after the first character.';

test('a rule the plugin would reject keeps the provider from being saved, and says why', async ({
  page,
}) => {
  await setupApiMocks(page, { inventoryProviders: [] });
  await mockNetboxFilterSchema(page);
  await page.goto('/settings/inventory-providers/new');
  await expect(page.getByText('Inventory filters', { exact: true })).toBeVisible();
  await page.getByLabel('Name *').fill('gondor');
  const save = page.getByRole('button', { name: 'Create Provider' });
  await expect(save).toBeEnabled();

  // A fresh rule starts blank, and blank is exactly what the plugin rejects. It used
  // to reach the API and come back as a generic 422; now it never leaves the form.
  await page.getByRole('button', { name: 'Add rule' }).click();
  await expect(page.getByText('Enter a value.')).toBeVisible();
  await expect(save).toBeDisabled();
  await page.getByLabel('Filter value', { exact: true }).fill('mt1-edge-02');
  await expect(page.getByText('Enter a value.')).toHaveCount(0);
  await expect(save).toBeEnabled();

  // The tenant slug has a shape, and the message names it.
  const slug = page.getByLabel('NetBox tenant slug');
  await slug.fill('Gondor');
  await expect(page.getByText(TENANT_SLUG_SHAPE)).toBeVisible();
  await expect(save).toBeDisabled();
  await slug.fill('gondor');
  await expect(page.getByText(TENANT_SLUG_SHAPE)).toHaveCount(0);
  await expect(save).toBeEnabled();
});

test('a saved configuration the plugin would reject opens with its errors shown', async ({
  page,
}) => {
  // Saved before the form checked, or by hand: it must still render, and say what is
  // wrong, rather than hide the rules or drop them on the way out.
  await setupApiMocks(page, {
    inventoryProviders: [
      {
        ...provider('netbox:prod', 'prod'),
        config_redacted: {
          url: 'https://prod.example.test',
          token_ref: '***',
          inventory_filter: {
            tenant_slug: 'Gondor',
            queries: { device: [{ field: 'name', lookup: 'exact', value: '' }] },
            tenant_scope_exemptions: [],
          },
        },
      },
    ],
  });
  await mockNetboxFilterSchema(page);
  await page.goto('/settings/inventory-providers/netbox:prod/edit');
  await expect(page.getByText('Inventory filters', { exact: true })).toBeVisible({
    timeout: 15000,
  });
  await expect(page.getByLabel('NetBox tenant slug')).toHaveValue('Gondor');
  await expect(page.getByText(TENANT_SLUG_SHAPE)).toBeVisible();
  await expect(page.getByText('Enter a value.')).toBeVisible();
  const save = page.getByRole('button', { name: 'Save Changes' });
  await expect(save).toBeDisabled();

  await page.getByLabel('NetBox tenant slug').fill('gondor');
  await expect(save).toBeDisabled();
  await page.getByLabel('Filter value', { exact: true }).fill('mt1-edge-02');
  await expect(save).toBeEnabled();
});

test('IP assignment relationships resolve their targets by exact id, not by substring', async ({
  page,
}) => {
  // NetBox ids are sequential integers, so the list route's substring filter for
  // device 7 also finds 17, 70 and 107 -- and whichever sorts first by name would
  // have won. In name order, as the list sorts by default, device 7 is third.
  const lookalikes = [107, 17, 7, 70].map((externalId) => ({
    ...prefix(externalId, 'netbox:prod'),
    object_type: 'device',
    name: `mt1-edge-${externalId}`,
    display_name: `Minas Tirith edge ${externalId}`,
    external_id: String(externalId),
  }));
  expect(lookalikes[0].external_id).not.toBe('7');
  const target = lookalikes.find((device) => device.external_id === '7')!;
  const ip = {
    ...prefix(12, 'netbox:prod'),
    object_type: 'ip_address',
    name: '10.90.1.12/24',
    attributes: { device: 'mt1-edge-7', assigned_object: 'GigabitEthernet1' },
    relationships: [
      { rel: 'device', target_object_type: 'device', target_external_id: '7' },
      { rel: 'interface', target_object_type: 'interface', target_external_id: '4' },
    ],
  };
  await setupApiMocks(page, {
    inventoryProviders: [provider('netbox:prod', 'Gondor')],
    // The exact resolve route knows every lookalike; only one of them is device 7.
    inventoryObjects: lookalikes,
  });
  await page.route(/\/api\/inventory\/objects\/ip_address\/[^/?]+$/, (route) =>
    route.fulfill({ json: ip }),
  );
  // The list route answers the way the API does -- substring match, name order --
  // so consulting it would put device 107 first.
  const listRequests: string[] = [];
  await page.route(/\/api\/inventory\/objects\/device(?:\?.*)?$/, (route) => {
    const url = new URL(route.request().url());
    listRequests.push(url.search);
    const wanted = url.searchParams.get('filter_external_id') ?? '';
    const items = lookalikes.filter((device) => device.external_id.includes(wanted));
    return route.fulfill({
      json: { items, total: items.length, page: 1, per_page: 25, total_pages: 1 },
    });
  });
  const resolveRequests: string[] = [];
  page.on('request', (request) => {
    const url = new URL(request.url());
    if (url.pathname.endsWith('/resolve')) resolveRequests.push(`${url.pathname}${url.search}`);
  });

  await page.goto(`/inventory/ip_address/${ip.id}`);
  await expect(page.getByRole('link', { name: /^Back to / })).toHaveAttribute(
    'href',
    '/inventory/ip_address',
  );
  await expect(
    page.getByRole('link', { name: 'Minas Tirith edge 7', exact: true }),
  ).toHaveAttribute('href', `/inventory/device/${target.id}`);
  await expect(page.getByRole('link', { name: /Minas Tirith edge (17|70|107)/ })).toHaveCount(0);
  expect(resolveRequests).toContain(
    '/api/inventory/objects/device/resolve?provider_id=netbox%3Aprod&external_id=7',
  );
  expect(listRequests).toEqual([]);

  // A target the store does not hold resolves to nothing, and the link falls back
  // to the label it has and the filtered list.
  await expect(page.getByRole('link', { name: 'GigabitEthernet1' })).toHaveAttribute(
    'href',
    '/inventory/interface?provider=netbox%3Aprod&filter_external_id=4',
  );
});

test('custom Git objects use declared columns and detail attributes', async ({ page }) => {
  const gitProvider = { ...provider('git:repo', 'repo'), provider_type: 'git' };
  await setupApiMocks(page, { inventoryProviders: [gitProvider] });
  const service = {
    ...prefix(1, 'git:repo'),
    object_type: 'example.service',
    external_id: 'portal',
    name: 'Customer portal',
    display_name: 'Customer portal',
    attributes: { scope: 'east', port: 443, enabled: true, settings: { tier: 'production' } },
  };
  await page.route('**/api/inventory/object-types/counts*', (route) =>
    route.fulfill({ json: { counts: { 'example.service': 1 } } }),
  );
  await page.route(/\/api\/inventory\/object-types(?:\?.*)?$/, (route) =>
    route.fulfill({
      json: {
        items: [
          {
            id: 'example.service',
            display_name: 'Service',
            plural: 'Services',
            field_schema: {
              type: 'object',
              properties: {
                scope: { type: 'string' },
                port: { type: 'integer' },
                enabled: { type: 'boolean' },
                settings: { type: 'object' },
              },
            },
            identity_keys: ['external_id'],
            relationships: [],
            ui: {
              columns: ['name', 'scope', 'port', 'enabled'],
              detail_layout: ['scope', 'port', 'enabled', 'settings'],
              search_fields: ['scope'],
            },
          },
        ],
      },
    }),
  );
  await page.route(/\/api\/inventory\/objects\/example\.service(?:\?.*)?$/, (route) =>
    route.fulfill({ json: { items: [service], total: 1, page: 1, per_page: 25, total_pages: 1 } }),
  );
  await page.route(`**/api/inventory/objects/example.service/${service.id}`, (route) =>
    route.fulfill({ json: service }),
  );
  await page.goto('/inventory/example.service');
  await expect(page.getByRole('columnheader', { name: /Port/ })).toBeVisible();
  await expect(page.getByRole('cell', { name: '443', exact: true })).toBeVisible();
  await expect(page.getByRole('cell', { name: 'east', exact: true })).toBeVisible();
  await page.getByRole('cell', { name: 'Customer portal', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Customer portal' })).toBeVisible();
  await expect(page.getByText('production', { exact: false })).toBeVisible();
});

test('a tenant lists what points at it and links a device row to its device page', async ({
  page,
}) => {
  const tenant = {
    ...prefix(500, 'netbox:prod'),
    object_type: 'tenant',
    external_id: '7',
    name: 'gondor',
    display_name: 'Gondor',
    attributes: {},
  };
  const deviceObjects = [1, 2, 3].map((index) => ({
    ...prefix(600 + index, 'netbox:prod'),
    object_type: 'device',
    external_id: String(index),
    name: `mt1-edge-0${index}`,
    display_name: `mt1-edge-0${index}`,
    relationships: [{ rel: 'tenant', target_object_type: 'tenant', target_external_id: '7' }],
  }));
  const tenantPrefix = {
    ...prefix(700, 'netbox:prod'),
    relationships: [{ rel: 'tenant', target_object_type: 'tenant', target_external_id: '7' }],
  };
  // Same tenant id in another provider: never counted.
  const foreign = {
    ...prefix(701, 'netbox:other'),
    relationships: [{ rel: 'tenant', target_object_type: 'tenant', target_external_id: '7' }],
  };
  await setupApiMocks(page, {
    inventoryProviders: [provider('netbox:prod', 'Gondor')],
    inventoryObjects: [tenant, ...deviceObjects, tenantPrefix, foreign],
    devices: [
      createDevice({
        id: 'device-mt1-edge-01',
        name: 'mt1-edge-01',
        provider_id: 'netbox:prod',
        external_id: '1',
        source_object_id: deviceObjects[0].id,
      }),
    ],
  });
  await page.route(/\/api\/inventory\/objects\/tenant\/[^/?]+$/, (route) =>
    route.fulfill({ json: tenant }),
  );

  await page.goto(`/inventory/tenant/${tenant.id}`);
  await expect(page.getByText('4 objects')).toBeVisible();
  const devices = page.getByRole('button', { name: /Device via Tenant\s*3/ });
  await expect(devices).toBeVisible();
  await expect(page.getByRole('button', { name: /via Tenant\s*1/ })).toBeVisible();

  await devices.click();
  // A device projected from the object opens the device page; the others its object.
  await expect(page.getByRole('link', { name: 'mt1-edge-01' })).toHaveAttribute(
    'href',
    '/devices/device-mt1-edge-01',
  );
  await expect(page.getByRole('link', { name: 'mt1-edge-02' })).toHaveAttribute(
    'href',
    `/inventory/device/${deviceObjects[1].id}`,
  );
});

test('moving to another object closes its referenced-by groups', async ({ page }) => {
  const rohan = {
    ...prefix(800, 'netbox:prod'),
    object_type: 'tenant',
    external_id: '8',
    name: 'rohan',
    display_name: 'Rohan',
    attributes: {},
  };
  const gondor = {
    ...rohan,
    ...prefix(801, 'netbox:prod'),
    object_type: 'tenant',
    external_id: '7',
    name: 'gondor',
    display_name: 'Gondor',
    attributes: {},
    relationships: [{ rel: 'parent', target_object_type: 'tenant', target_external_id: '8' }],
  };
  const pointingAt = (externalId: string, name: string, index: number) => ({
    ...prefix(900 + index, 'netbox:prod'),
    object_type: 'device',
    external_id: `d${index}`,
    name,
    display_name: name,
    relationships: [
      { rel: 'tenant', target_object_type: 'tenant', target_external_id: externalId },
    ],
  });
  const gondorDevices = Array.from({ length: 30 }, (_, index) =>
    pointingAt('7', `gondor-${String(index).padStart(2, '0')}`, index),
  );
  const rohanDevice = pointingAt('8', 'rohan-edge-01', 99);
  const tenants = [rohan, gondor];
  await setupApiMocks(page, {
    inventoryProviders: [provider('netbox:prod', 'Middle Earth')],
    inventoryObjects: [...tenants, ...gondorDevices, rohanDevice],
  });
  await page.route(/\/api\/inventory\/objects\/tenant\/[^/?]+$/, (route) => {
    const id = new URL(route.request().url()).pathname.split('/').pop();
    return route.fulfill({ json: tenants.find((tenant) => tenant.id === id) });
  });

  // Rohan first, so its record is cached when Gondor links back to it.
  await page.goto(`/inventory/tenant/${rohan.id}`);
  const rohanDevices = page.getByRole('button', { name: /Device via Tenant\s*1/ });
  await expect(rohanDevices).toBeVisible();
  await page.getByRole('button', { name: /via Parent\s*1/ }).click();
  await page.getByRole('link', { name: 'Gondor' }).click();

  await page.getByRole('button', { name: /Device via Tenant\s*30/ }).click();
  await page.getByRole('button', { name: 'Next' }).click();
  await expect(page.getByRole('link', { name: 'gondor-29' })).toBeVisible();

  await page.getByRole('link', { name: 'Rohan' }).click();
  await expect(rohanDevices).toHaveAttribute('aria-expanded', 'false');
  await rohanDevices.click();
  await expect(page.getByRole('link', { name: 'rohan-edge-01' })).toBeVisible();
});

test('a referenced-by page that fails offers the way back to the first page', async ({ page }) => {
  const tenant = {
    ...prefix(810, 'netbox:prod'),
    object_type: 'tenant',
    external_id: '9',
    name: 'arnor',
    display_name: 'Arnor',
    attributes: {},
  };
  const devices = Array.from({ length: 30 }, (_, index) => ({
    ...prefix(950 + index, 'netbox:prod'),
    object_type: 'device',
    external_id: `a${index}`,
    name: `arnor-${String(index).padStart(2, '0')}`,
    display_name: `arnor-${String(index).padStart(2, '0')}`,
    relationships: [{ rel: 'tenant', target_object_type: 'tenant', target_external_id: '9' }],
  }));
  await setupApiMocks(page, {
    inventoryProviders: [provider('netbox:prod', 'Middle Earth')],
    inventoryObjects: [tenant, ...devices],
  });
  await page.route(/\/api\/inventory\/objects\/tenant\/[^/?]+$/, (route) =>
    route.fulfill({ json: tenant }),
  );
  await page.route(/\/referenced-by\/device\?(.*&)?page=2(&|$)/, (route) =>
    route.fulfill({ status: 400, json: { detail: 'bad page' } }),
  );

  await page.goto(`/inventory/tenant/${tenant.id}`);
  await page.getByRole('button', { name: /Device via Tenant\s*30/ }).click();
  await page.getByRole('button', { name: 'Next' }).click();
  await expect(page.getByText('Failed to load these objects.')).toBeVisible();
  await page.getByRole('button', { name: 'Back to first page' }).click();
  await expect(page.getByRole('link', { name: 'arnor-00' })).toBeVisible();
});
