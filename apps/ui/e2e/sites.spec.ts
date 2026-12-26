// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createDevice, createSite, getAllSites } from './mocks/factories';

async function openSitesPage(page: Page) {
  await page.goto('/sites');
  await page.waitForURL('**/sites');
  await expect(page.getByRole('heading', { name: 'Sites', exact: true })).toBeVisible({
    timeout: 15000,
  });
}

test.describe('Sites Page', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('displays sites heading', async ({ page }) => {
    await openSitesPage(page);
  });

  test('displays sites in table with hierarchy', async ({ page }) => {
    await openSitesPage(page);

    // Sites should be visible in the table
    await expect(page.getByRole('row', { name: /Headquarters/ })).toBeVisible();
    await expect(page.getByRole('cell', { name: 'Data Center 1', exact: true })).toBeVisible();
    await expect(page.getByRole('cell', { name: 'Branch Office', exact: true })).toBeVisible();
  });

  test('can expand/collapse site with children', async ({ page }) => {
    await openSitesPage(page);

    // Data Center 1 should be visible (expanded by default)
    await expect(page.getByRole('cell', { name: 'Data Center 1', exact: true })).toBeVisible();

    // Find the expand/collapse toggle for Headquarters.
    await page.getByRole('button', { name: 'Collapse Headquarters' }).click();
    await expect(page.getByRole('cell', { name: 'Data Center 1', exact: true })).not.toBeVisible();

    await page.getByRole('button', { name: 'Expand Headquarters' }).click();
    await expect(page.getByRole('cell', { name: 'Data Center 1', exact: true })).toBeVisible();
  });

  test('shows add site button', async ({ page }) => {
    await openSitesPage(page);

    await expect(page.getByRole('button', { name: '+ Add Site' })).toBeVisible();
  });

  test('can open add site form', async ({ page }) => {
    await openSitesPage(page);

    await page.getByRole('button', { name: '+ Add Site' }).click();

    // Form should appear
    await expect(page.locator('#name')).toBeVisible();
  });

  test('can add a root site', async ({ page }) => {
    await openSitesPage(page);

    await page.getByRole('button', { name: '+ Add Site' }).click();

    await page.locator('#name').fill('New Root Site');
    await page.locator('#description').fill('A new root site');
    await page.locator('#location').fill('Los Angeles, CA');

    await page.getByRole('button', { name: 'Create' }).click();

    await expect(page).toHaveURL(/\/sites\/site-/);
    await expect(page.getByRole('heading', { name: 'Site', exact: true })).toBeVisible();
    await expect(page.getByText('New Root Site').first()).toBeVisible();
    await expect(page.getByText('A new root site')).toBeVisible();
    await expect(page.getByText('Los Angeles, CA')).toBeVisible();
  });

  test('shows site data in table columns', async ({ page }) => {
    await openSitesPage(page);

    // Table should have Location column with data
    await expect(page.getByRole('cell', { name: 'New York, NY', exact: true })).toBeVisible();
  });

  test('shows site tags in table', async ({ page }) => {
    await openSitesPage(page);

    // Tags should be visible in the table - use getByText for partial match
    await expect(page.getByText('region').first()).toBeVisible();
    await expect(page.getByText('us-east').first()).toBeVisible();
  });

  test('bulk deletes selected leaf sites @smoke', async ({ page }) => {
    await openSitesPage(page);

    await page.getByLabel('Select Data Center 1').click();
    await page.getByLabel('Select Branch Office').click();

    await expect(page.getByText('2 sites selected')).toBeVisible();
    await page.getByRole('button', { name: 'Delete selected' }).click();
    await expect(page.getByRole('dialog', { name: 'Delete Selected Sites' })).toBeVisible();
    await page.getByRole('button', { name: 'Delete Selected' }).click();

    await expect(page.getByRole('cell', { name: 'Data Center 1', exact: true })).not.toBeVisible();
    await expect(page.getByRole('cell', { name: 'Branch Office', exact: true })).not.toBeVisible();

    await page.getByRole('tab', { name: /Deleted/ }).click();
    await expect(page.locator('tr').filter({ hasText: 'Data Center 1' })).toBeVisible();
    await expect(page.locator('tr').filter({ hasText: 'Branch Office' })).toBeVisible();
  });

  test('shows partial failure details for bulk site delete @smoke', async ({ page }) => {
    await openSitesPage(page);

    await page.getByLabel('Select Headquarters').click();
    await page.getByLabel('Select Branch Office').click();
    await page.getByRole('button', { name: 'Delete selected' }).click();
    await page.getByRole('button', { name: 'Delete Selected' }).click();

    await expect(page.getByText(/1 succeeded, 1 failed/)).toBeVisible();
    await expect(page.getByText(/Cannot delete site with child sites/)).toBeVisible();
    await expect(page.getByText('1 site selected')).toBeVisible();
    await expect(page.getByRole('row', { name: /Headquarters/ })).toBeVisible();
    await expect(page.getByRole('cell', { name: 'Branch Office', exact: true })).not.toBeVisible();
  });

  test('external provider sites do not expose local edit delete or add-child actions', async ({
    page,
  }) => {
    await setupApiMocks(page, {
      sites: [
        ...getAllSites(),
        createSite({
          id: 'site-netbox-1',
          provider_id: 'netbox:primary',
          external_id: 'nb-site-1',
          name: 'NetBox DC',
          location: 'Prague',
        }),
      ],
    });

    await openSitesPage(page);

    await expect(page.getByRole('button', { name: 'All Sources' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'local' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'netbox:primary' })).toBeVisible();

    await page.getByRole('button', { name: 'netbox:primary' }).click();
    await expect(page.getByRole('row', { name: /NetBox DC/ })).toBeVisible();
    await expect(page.getByRole('row', { name: /Headquarters/ })).not.toBeVisible();

    await page.getByRole('button', { name: 'local' }).click();
    await expect(page.getByRole('row', { name: /Headquarters/ })).toBeVisible();
    await expect(page.getByRole('row', { name: /NetBox DC/ })).not.toBeVisible();

    await page.getByRole('button', { name: 'All Sources' }).click();
    const siteRow = page.getByRole('row', { name: /NetBox DC/ });
    await expect(siteRow.getByText('netbox:primary')).toBeVisible();
    await siteRow.getByRole('button', { name: 'Open menu' }).click();

    await expect(page.getByRole('menuitem', { name: 'Duplicate' })).toBeVisible();
    await expect(page.getByRole('menuitem', { name: 'Edit' })).toHaveCount(0);
    await expect(page.getByRole('menuitem', { name: 'Add Child' })).toHaveCount(0);
    await expect(page.getByRole('menuitem', { name: 'Delete' })).toHaveCount(0);
  });
});

test.describe('Provider aggregation nodes', () => {
  test('a region groups its sites, rolls up their devices and cannot be duplicated', async ({
    page,
  }) => {
    const region = createSite({
      id: 'site-region-eu',
      name: 'Europe',
      provider_id: 'netbox:primary',
      external_id: 'region:eu',
      tags: { node_type: 'region' },
      descriptive: { node_type: 'region', slug: 'eu' },
    });
    const amsterdam = createSite({
      id: 'site-ams',
      name: 'Amsterdam',
      provider_id: 'netbox:primary',
      external_id: 'site:ams',
      parent_id: region.id,
      tags: { role: 'edge' },
    });
    await setupApiMocks(page, {
      sites: [region, amsterdam],
      devices: [
        createDevice({
          id: 'device-ams-1',
          name: 'ams-edge-1',
          provider_id: 'netbox:primary',
          external_id: '1',
          site_id: amsterdam.id,
        }),
      ],
    });

    await openSitesPage(page);

    const regionRow = page.getByRole('row', { name: /Europe/ });
    await expect(regionRow.getByText('Region', { exact: true })).toBeVisible();
    // The node_type marker is the badge, not a tag chip.
    await expect(regionRow.getByText(/node_type/)).toHaveCount(0);
    // One device in Amsterdam beneath it, none of its own.
    await expect(regionRow.getByRole('cell', { name: '1', exact: true })).toBeVisible();
    // Provider-owned and an aggregation node: nothing to edit, duplicate or add under it.
    await expect(regionRow.getByRole('button', { name: 'Open menu' })).toHaveCount(0);

    const amsterdamRow = page.getByRole('row', { name: /Amsterdam/ });
    await expect(amsterdamRow.getByText('Region', { exact: true })).toHaveCount(0);
    await amsterdamRow.getByRole('button', { name: 'Open menu' }).click();
    await expect(page.getByRole('menuitem', { name: 'Duplicate' })).toBeVisible();
    await page.keyboard.press('Escape');

    await regionRow.getByText('Europe').click();
    await page.waitForURL(`**/sites/${region.id}`);
    await expect(page.getByText('Region', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Duplicate' })).toHaveCount(0);
  });
});

test.describe('Site relations and ordering', () => {
  test('sorting reorders sites only among their siblings', async ({ page }) => {
    const north = createSite({ id: 'site-north', name: 'North', location: 'Oslo' });
    const south = createSite({ id: 'site-south', name: 'South', location: 'Athens' });
    const north1 = createSite({ id: 'site-n1', name: 'N-Alpha', parent_id: north.id });
    const north2 = createSite({ id: 'site-n2', name: 'N-Beta', parent_id: north.id });
    await setupApiMocks(page, { sites: [south, north, north1, north2], devices: [] });

    await openSitesPage(page);
    const names = () =>
      page.getByRole('row').locator('td:nth-child(2) span.font-medium').allTextContents();
    await expect.poll(names).toEqual(['North', 'N-Alpha', 'N-Beta', 'South']);
    const nameHeader = page.getByRole('columnheader', { name: 'Sort by Name' });
    await expect(nameHeader).toHaveAttribute('aria-sort', 'ascending');

    await page.getByRole('button', { name: 'Sort by Name' }).click();
    await expect.poll(names).toEqual(['South', 'North', 'N-Beta', 'N-Alpha']);
    await expect(nameHeader).toHaveAttribute('aria-sort', 'descending');

    // By location: Athens before Oslo; the children stay under North.
    await page.getByRole('button', { name: 'Sort by Location' }).click();
    await expect.poll(names).toEqual(['South', 'North', 'N-Alpha', 'N-Beta']);
    await expect(nameHeader).not.toHaveAttribute('aria-sort', /.*/);
    await expect(page.getByRole('columnheader', { name: 'Sort by Location' })).toHaveAttribute(
      'aria-sort',
      'ascending',
    );
  });

  test('moving to another site starts its device list on the first page', async ({ page }) => {
    const site = createSite({ id: 'site-big', name: 'Big Site' });
    const room = createSite({ id: 'site-small', name: 'Small Room', parent_id: site.id });
    await setupApiMocks(page, {
      sites: [site, room],
      devices: [
        ...Array.from({ length: 30 }, (_, index) =>
          createDevice({
            id: `device-big-${index}`,
            name: `big-${String(index).padStart(2, '0')}`,
            site_id: site.id,
          }),
        ),
        createDevice({ id: 'device-small-1', name: 'small-sw-1', site_id: room.id }),
      ],
    });

    // Open the small room first, so its record is cached when the link leads back to it.
    await page.goto(`/sites/${room.id}`);
    await expect(page.getByRole('link', { name: 'small-sw-1' })).toBeVisible();
    await page.getByRole('link', { name: 'Big Site', exact: true }).click();
    await page.getByRole('button', { name: 'Next' }).click();
    await expect(page.getByRole('link', { name: 'big-29' })).toBeVisible();

    await page.getByRole('link', { name: 'Small Room' }).click();
    // The previous list stays on screen until the new one arrives, so wait for it to go.
    await expect(page.getByRole('link', { name: 'big-29' })).toHaveCount(0);
    await expect(page.getByRole('link', { name: 'small-sw-1' })).toBeVisible();
  });

  test('a device page that fails or comes back empty leads back to a page with devices', async ({
    page,
  }) => {
    const site = createSite({ id: 'site-big', name: 'Big Site' });
    await setupApiMocks(page, {
      sites: [site],
      devices: Array.from({ length: 30 }, (_, index) =>
        createDevice({
          id: `device-big-${index}`,
          name: `big-${String(index).padStart(2, '0')}`,
          site_id: site.id,
        }),
      ),
    });
    // Page 2 fails once, then answers empty: its devices moved away meanwhile.
    let secondPageCalls = 0;
    await page.route(/\/api\/devices\/search\?(.*&)?page=2(&|$)/, async (route) => {
      secondPageCalls += 1;
      if (secondPageCalls === 1) {
        await route.fulfill({ status: 400, json: { detail: 'bad page' } });
        return;
      }
      await route.fulfill({
        json: { items: [], total: 20, page: 2, per_page: 25, total_pages: 1 },
      });
    });

    await page.goto(`/sites/${site.id}`);
    await page.getByRole('button', { name: 'Next' }).click();
    await expect(page.getByText('Failed to load the devices at this site.')).toBeVisible();
    await page.getByRole('button', { name: 'Back to first page' }).click();
    await expect(page.getByRole('link', { name: 'big-00' })).toBeVisible();

    await page.getByRole('button', { name: 'Next' }).click();
    await expect(page.getByRole('link', { name: 'big-00' })).toBeVisible();
    await expect(page.getByText('No devices at this site.')).toHaveCount(0);
  });

  test('child sites say when the site list fails to load', async ({ page }) => {
    const site = createSite({ id: 'site-lonely', name: 'Lonely Site' });
    await setupApiMocks(page, { sites: [site], devices: [] });
    await page.route(/\/api\/sites(\?.*)?$/, (route) =>
      route.request().method() === 'GET'
        ? route.fulfill({ status: 400, json: { detail: 'no list' } })
        : route.fallback(),
    );

    await page.goto(`/sites/${site.id}`);
    await expect(page.getByText('Failed to load the child sites.')).toBeVisible();
    await expect(page.getByText('No child sites.')).toHaveCount(0);
  });

  test('a site page lists its devices, child sites and what points at it @smoke', async ({
    page,
  }) => {
    const siteObject = {
      id: '00000000-0000-4000-8000-000000009001',
      object_type: 'netbox.site',
      provider_id: 'netbox:primary',
      external_id: '1',
      name: 'ams01',
      display_name: 'Amsterdam 01',
      attributes: {},
      descriptive: {},
      relationships: [],
      sync_status: 'active',
      maintenance_state: 'active',
      created_at: '2026-05-01T00:00:00Z',
    };
    const rackObject = {
      ...siteObject,
      id: '00000000-0000-4000-8000-000000009002',
      object_type: 'netbox.rack',
      external_id: 'r1',
      name: 'rack-a1',
      display_name: 'Rack A1',
      relationships: [{ rel: 'site', target_object_type: 'netbox.site', target_external_id: '1' }],
    };
    const site = createSite({
      id: 'site-ams01',
      name: 'Amsterdam 01',
      provider_id: 'netbox:primary',
      external_id: '1',
      source_object_id: siteObject.id,
      source_object_type: 'netbox.site',
    });
    const room = createSite({ id: 'site-room', name: 'Room 1', parent_id: site.id });
    await setupApiMocks(page, {
      sites: [site, room],
      devices: [
        createDevice({ id: 'device-ams-1', name: 'ams-edge-1', site_id: site.id }),
        createDevice({ id: 'device-room-1', name: 'room-sw-1', site_id: room.id }),
      ],
      inventoryObjects: [siteObject, rackObject] as never,
    });

    await page.goto(`/sites/${site.id}`);
    await expect(page.getByRole('link', { name: 'ams-edge-1' })).toBeVisible();
    await expect(page.getByRole('link', { name: 'room-sw-1' })).toBeVisible();
    await page.getByLabel('Include devices at child sites').uncheck();
    await expect(page.getByRole('link', { name: 'room-sw-1' })).toHaveCount(0);

    await expect(page.getByRole('link', { name: 'Room 1' })).toHaveAttribute(
      'href',
      `/sites/${room.id}`,
    );

    await page.getByRole('button', { name: /via Site\s*1/ }).click();
    await expect(page.getByRole('link', { name: 'Rack A1' })).toHaveAttribute(
      'href',
      `/inventory/netbox.rack/${rackObject.id}`,
    );
  });

  test('a user who may not browse inventory objects sees no Referenced by card', async ({
    page,
  }) => {
    const site = createSite({
      id: 'site-ams01',
      name: 'Amsterdam 01',
      provider_id: 'netbox:primary',
      external_id: '1',
      source_object_id: '00000000-0000-4000-8000-000000009001',
      source_object_type: 'netbox.site',
    });
    await setupApiMocks(page, { sites: [site], devices: [] });
    await page.route('**/api/auth/capabilities', (route) =>
      route.fulfill({
        status: 200,
        json: {
          items: [
            {
              method: 'GET',
              path: '/inventory/objects/{object_type}/{object_id}/referenced-by',
              allowed: false,
              policy: 'operator',
              scope: 'org',
            },
          ],
        },
      }),
    );
    let asked = 0;
    await page.route('**/api/inventory/objects/*/*/referenced-by', async (route) => {
      asked += 1;
      await route.fulfill({ status: 403, json: { detail: 'Requires operator' } });
    });

    await page.goto(`/sites/${site.id}`);
    await expect(page.getByLabel('Include devices at child sites')).toBeVisible();
    await expect(page.getByText('Referenced by')).toHaveCount(0);
    expect(asked).toBe(0);
  });
});
