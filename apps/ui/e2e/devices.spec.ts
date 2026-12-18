// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createDevice, getAllDevices } from './mocks/factories';

async function openDevicesPage(page: Page) {
  await page.goto('/devices');
  await page.waitForSelector('text=Loading devices...', { state: 'detached' });
  await expect(page.getByRole('heading', { name: 'Devices', exact: true })).toBeVisible();
}

test.describe('Devices Page', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('displays devices list', async ({ page }) => {
    await openDevicesPage(page);
    // Use .first() to avoid strict mode violations when hostname also matches
    await expect(page.getByText('router-01', { exact: true })).toBeVisible();
    await expect(page.getByText('switch-01', { exact: true })).toBeVisible();
  });

  test('shows device details in table', async ({ page }) => {
    await openDevicesPage(page);

    // Verify device details are visible
    await expect(page.getByText('192.168.1.1')).toBeVisible();
    await expect(page.getByText('ISR4331')).toBeVisible();
  });

  test('can open add device form', async ({ page }) => {
    await openDevicesPage(page);

    await page.getByRole('button', { name: '+ Add Device' }).click();

    // Form should be visible
    await expect(page.getByLabel('Device Name *')).toBeVisible();
    await expect(page.getByLabel('Hostname')).toBeVisible();
    await expect(page.getByLabel('Management Host *')).toBeVisible();
  });

  test('can create a new device', async ({ page }) => {
    await openDevicesPage(page);

    await page.getByRole('button', { name: '+ Add Device' }).click();

    // Fill form
    await page.getByLabel('Device Name *').fill('router-03');
    await page.getByLabel('Hostname').fill('router-03.example.com');
    await page.getByLabel('Management Host *').fill('192.168.1.3');

    await page.getByRole('button', { name: 'Create' }).click();

    await expect(page).toHaveURL(/\/devices\/device-/);
    await expect(page.getByRole('heading', { name: 'Device', exact: true })).toBeVisible();
    await expect(page.getByText('router-03').first()).toBeVisible();
    await page.getByText('Identity and synchronization details').click();
    await expect(page.getByText('router-03.example.com')).toBeVisible();
  });

  test('shows platform input', async ({ page }) => {
    await openDevicesPage(page);

    await page.getByRole('button', { name: '+ Add Device' }).click();

    await expect(page.getByLabel('Platform *')).toHaveValue('ios-xe');
  });

  test('can edit a device', async ({ page }) => {
    await openDevicesPage(page);

    // Find RowActions menu for router-01 and click Edit
    const deviceRow = page.locator('tr').filter({ hasText: 'router-01' }).first();
    await deviceRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Edit' }).click();

    // Modify hostname
    await page.getByLabel('Hostname').clear();
    await page.getByLabel('Hostname').fill('router-01-updated.example.com');

    await page.getByRole('button', { name: /Update Device|Update|Save/i }).click();
    await openDevicesPage(page);
    await expect(page.getByText('router-01-updated.example.com')).toBeVisible();
  });

  test('can delete a device', async ({ page }) => {
    await openDevicesPage(page);

    // Find RowActions menu for switch-01 and click Delete
    const deviceRow = page.locator('tr').filter({ hasText: 'switch-01' }).first();
    await deviceRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Delete' }).click();

    // Confirm deletion dialog
    await page.getByRole('button', { name: 'Delete' }).click();

    await expect(page.locator('tr').filter({ hasText: 'switch-01' })).not.toBeVisible();
  });

  test('bulk deletes selected devices @smoke', async ({ page }) => {
    await openDevicesPage(page);

    await page.getByLabel('Select router-01').click();
    await page.getByLabel('Select switch-01').click();

    await expect(page.getByText('2 devices selected')).toBeVisible();
    await page.getByRole('button', { name: 'Delete selected' }).click();
    await expect(page.getByRole('dialog', { name: 'Delete Selected Devices' })).toBeVisible();
    await page.getByRole('button', { name: 'Delete Selected' }).click();

    await expect(page.locator('tr').filter({ hasText: 'router-01' })).not.toBeVisible();
    await expect(page.locator('tr').filter({ hasText: 'switch-01' })).not.toBeVisible();

    await page.getByRole('tab', { name: /Deleted/ }).click();
    await expect(page.locator('tr').filter({ hasText: 'router-01' })).toBeVisible();
    await expect(page.locator('tr').filter({ hasText: 'switch-01' })).toBeVisible();
  });

  test('shows partial failure details for bulk device delete @smoke', async ({ page }) => {
    const devices = getAllDevices().map((device) => ({ ...device }));
    await setupApiMocks(page, { devices });
    await page.route('**/api/devices/bulk/delete', async (route) => {
      devices[0] = {
        ...devices[0],
        deleted_at: new Date().toISOString(),
        deleted_by: 'e2e-user',
      };
      await route.fulfill({
        status: 200,
        json: {
          total: 2,
          succeeded: 1,
          failed: 1,
          results: [
            {
              id: devices[0].id,
              name: devices[0].name,
              status: 'deleted',
              status_code: null,
              detail: null,
            },
            {
              id: devices[1].id,
              name: devices[1].name,
              status: 'error',
              status_code: 409,
              detail: 'Simulated provider lock',
            },
          ],
        },
      });
    });

    await openDevicesPage(page);
    await page.getByLabel('Select router-01').click();
    await page.getByLabel('Select switch-01').click();
    await page.getByRole('button', { name: 'Delete selected' }).click();
    await page.getByRole('button', { name: 'Delete Selected' }).click();

    await expect(page.getByText(/1 succeeded, 1 failed/)).toBeVisible();
    await expect(page.getByText(/Simulated provider lock/)).toBeVisible();
    await expect(page.getByText('1 device selected')).toBeVisible();
    await expect(page.locator('tr').filter({ hasText: 'switch-01' })).toBeVisible();
    await expect(page.locator('tr').filter({ hasText: 'router-01' })).not.toBeVisible();
  });

  test('shows device tags', async ({ page }) => {
    await openDevicesPage(page);

    // router-01 has tags
    await expect(page.getByText('core').first()).toBeVisible();
  });

  test('shows source column and source filters', async ({ page }) => {
    await openDevicesPage(page);

    await expect(page.getByRole('columnheader', { name: 'Source' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'All Sources' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'local' })).toBeVisible();
  });

  test('external provider devices do not expose local edit or delete actions', async ({ page }) => {
    await setupApiMocks(page, {
      devices: [
        ...getAllDevices(),
        createDevice({
          id: 'device-netbox-1',
          provider_id: 'netbox:primary',
          external_id: 'nb-device-1',
          name: 'netbox-router-01',
          hostname: 'netbox-router-01.example.com',
        }),
      ],
    });

    await openDevicesPage(page);

    const deviceRow = page.locator('tr').filter({ hasText: 'netbox-router-01' }).first();
    await deviceRow.getByRole('button', { name: 'Open menu' }).click();

    await expect(page.getByRole('menuitem', { name: 'Duplicate' })).toBeVisible();
    await expect(page.getByRole('menuitem', { name: 'Edit' })).toHaveCount(0);
    await expect(page.getByRole('menuitem', { name: 'Delete' })).toHaveCount(0);
  });
});

test.describe('Local overlay on a provider-sourced device', () => {
  test('the overlay card saves local tags and the state override, and a local device has none', async ({
    page,
  }) => {
    await setupApiMocks(page, {
      devices: [
        ...getAllDevices(),
        createDevice({
          id: 'device-netbox-1',
          provider_id: 'netbox:primary',
          external_id: 'nb-device-1',
          name: 'netbox-router-01',
          hostname: 'netbox-router-01.example.com',
          tags: { role: 'core' },
          tags_local: {},
          maintenance_state: 'maintenance',
          maintenance_state_override: null,
          descriptive: { provider_maintenance_state: 'maintenance' },
        }),
      ],
    });

    await page.goto('/devices/device-netbox-1');
    await expect(page.getByText('External Source')).toBeVisible({
      timeout: 15000,
    });
    const card = page.getByTestId('local-overlay-card');
    await expect(card).toBeVisible();
    await expect(page.getByText('Maintenance', { exact: true })).toBeVisible();

    await card.getByLabel('Local tags').fill('owner=noc');
    await card.getByLabel('Local tags').press('Enter');
    await card.getByRole('combobox', { name: 'Maintenance state override' }).click();
    await page.getByRole('option', { name: 'Active (local override)' }).click();
    await card.getByRole('button', { name: 'Save overlay' }).click();
    await expect(card.getByText('Overlay saved')).toBeVisible();

    // The effective tags now carry the local pair, drawn as set locally, and
    // the state badge is gone because the override says active.
    await expect(page.locator('[data-tag="owner=noc"][data-tag-local="true"]')).toBeVisible();
    await expect(page.getByText('Maintenance', { exact: true })).toHaveCount(0);

    const local = getAllDevices()[0];
    await page.goto(`/devices/${local.id}`);
    await expect(page.getByText('Connection', { exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByTestId('local-overlay-card')).toHaveCount(0);
  });
});

test('typed local attributes survive create, edit, and duplicate', async ({ page }) => {
  await setupApiMocks(page);
  await page.goto('/devices/new');
  await page.getByLabel('Device Name *').fill('palantir');
  await page.getByLabel('Management Host *').fill('192.0.2.30');
  await page.getByRole('button', { name: 'Add attribute', exact: true }).click();
  await page.getByLabel('Attribute 1 name').fill('custodian');
  await page.getByLabel('Attribute 1 value').fill('Faramir');
  await page.getByRole('button', { name: 'Add attribute', exact: true }).click();
  await page.getByLabel('Attribute 2 name').fill('priority');
  await page.getByLabel('Attribute 2 type').selectOption('number');
  await page.getByLabel('Attribute 2 value').fill('3');
  await page.getByRole('button', { name: 'Add attribute', exact: true }).click();
  await page.getByLabel('Attribute 3 name').fill('support');
  await page.getByLabel('Attribute 3 type').selectOption('object');
  await page.getByLabel('Attribute 3 value').fill('{"hours":24}');
  await page.getByLabel('Additional management addresses').fill('2001:db8::30, 192.0.2.31');
  const saved = page.waitForRequest(
    (request) => request.method() === 'POST' && request.url().endsWith('/devices'),
  );
  await page.getByRole('button', { name: 'Create Device', exact: true }).click();
  expect((await saved).postDataJSON().attributes).toEqual({
    custodian: 'Faramir',
    priority: 3,
    support: { hours: 24 },
  });
  await expect(page.getByText('Faramir', { exact: true })).toBeVisible();
  await page.getByLabel('Search attributes').fill('custodian');
  await expect(page.getByText('Support', { exact: true })).not.toBeVisible();
  await page.getByRole('button', { name: 'Edit', exact: true }).click();
  await expect(page.getByLabel('Attribute 2 type')).toHaveValue('number');
  await page.getByLabel('Attribute 1 value').fill('Aragorn');
  await page.getByRole('button', { name: 'Update Device', exact: true }).click();
  await expect(page.getByText('Aragorn', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Duplicate', exact: true }).click();
  await expect(page.getByLabel('Attribute 1 value')).toHaveValue('Aragorn');
  await expect(page.getByLabel('Attribute 3 value')).toHaveValue('{"hours":24}');
});

test('vendor, model and reported version use only the common attribute editor', async ({
  page,
}) => {
  await setupApiMocks(page, {
    devices: [
      createDevice({
        id: 'facts-device',
        name: 'edge',
        attributes: {
          vendor: 'Cisco',
          model: 'C8300',
          current_version: '17.12.4',
        },
      }),
    ],
  });
  await page.goto('/devices/facts-device/edit');
  await expect(page.locator('#vendor, #model, #currentVersion')).toHaveCount(0);
  await expect(page.getByLabel('Attribute 1 name')).toHaveValue('vendor');
  await expect(page.getByLabel('Attribute 2 name')).toHaveValue('model');
  await expect(page.getByLabel('Attribute 3 name')).toHaveValue('current_version');
  await page.getByLabel('Attribute 3 value').fill('17.15.1');
  const saved = page.waitForRequest(
    (request) => request.method() === 'PUT' && request.url().endsWith('/devices/facts-device'),
  );
  await page.getByRole('button', { name: 'Update Device', exact: true }).click();
  const payload = (await saved).postDataJSON();
  expect(payload.attributes).toEqual({
    vendor: 'Cisco',
    model: 'C8300',
    current_version: '17.15.1',
  });
  for (const key of ['vendor', 'model', 'current_version']) expect(payload).not.toHaveProperty(key);
  await expect(page.getByText('17.15.1', { exact: true })).toBeVisible();
});

test('provider attributes are visible without exposing an edit action', async ({
  page,
}, testInfo) => {
  await setupApiMocks(page, {
    devices: [
      createDevice({
        id: 'netbox-detail',
        name: 'Stone',
        provider_id: 'netbox:gondor',
        external_id: '41',
        source_object_id: 'source-41',
        source_object_type: 'device',
        attributes: {
          custodian: 'Faramir',
          powered: false,
          ports: 0,
          unused: null,
        },
      }),
    ],
  });
  await page.goto('/devices/netbox-detail');
  await expect(page.getByText('Faramir', { exact: true })).toBeVisible();
  await expect(page.getByRole('link', { name: 'Source inventory object' })).toHaveAttribute(
    'href',
    '/inventory/device/source-41',
  );
  await expect(page.getByRole('button', { name: 'Edit', exact: true })).toHaveCount(0);
  await expect(page.getByText('Unused', { exact: true })).toHaveCount(0);
  await page.getByLabel('Show empty fields').check();
  await expect(page.getByText('Unused', { exact: true })).toBeVisible();
  await expect(page.getByText('No', { exact: true })).toBeVisible();
  await page.screenshot({
    path: testInfo.outputPath('provider-device.png'),
    fullPage: true,
  });
});

test('attribute editor rejects duplicate names and invalid typed values', async ({ page }) => {
  await setupApiMocks(page);
  await page.goto('/devices/new');
  await page.getByLabel('Device Name *').fill('invalid-facts');
  await page.getByLabel('Management Host *').fill('192.0.2.40');
  await page.getByRole('button', { name: 'Add attribute', exact: true }).click();
  await page.getByLabel('Attribute 1 name').fill('priority');
  await page.getByLabel('Attribute 1 type').selectOption('number');
  await page.getByLabel('Attribute 1 value').fill('oops');
  await page.getByRole('button', { name: 'Create Device', exact: true }).click();
  await expect(page.getByText('Invalid number value for priority.')).toBeVisible();
  await page.getByLabel('Attribute 1 value').fill('2');
  await page.getByRole('button', { name: 'Add attribute', exact: true }).click();
  await page.getByLabel('Attribute 2 name').fill('priority');
  await page.getByRole('button', { name: 'Create Device', exact: true }).click();
  await expect(page.getByText('Attribute names must be nonempty and unique.')).toBeVisible();
});

test('changing an attribute type keeps the text that was typed', async ({ page }) => {
  await setupApiMocks(page);
  await page.goto('/devices/new');
  await page.getByLabel('Device Name *').fill('palantir');
  await page.getByLabel('Management Host *').fill('192.0.2.30');

  // 42 typed as a string is still 42 as a number.
  await page.getByRole('button', { name: 'Add attribute', exact: true }).click();
  await page.getByLabel('Attribute 1 name').fill('ports');
  await page.getByLabel('Attribute 1 value').fill('42');
  await page.getByLabel('Attribute 1 type').selectOption('number');
  await expect(page.getByLabel('Attribute 1 value')).toHaveValue('42');

  // An object's JSON is a fine string; it used to be replaced by an empty box.
  await page.getByRole('button', { name: 'Add attribute', exact: true }).click();
  await page.getByLabel('Attribute 2 name').fill('support');
  await page.getByLabel('Attribute 2 type').selectOption('object');
  await page.getByLabel('Attribute 2 value').fill('{"hours":24}');
  await page.getByLabel('Attribute 2 type').selectOption('string');
  await expect(page.getByLabel('Attribute 2 value')).toHaveValue('{"hours":24}');

  // An empty box has nothing to keep, so it takes the type's default. Text the new
  // type cannot hold stays in view and is named on submit, rather than zeroed.
  await page.getByRole('button', { name: 'Add attribute', exact: true }).click();
  await page.getByLabel('Attribute 3 name').fill('rack');
  await page.getByLabel('Attribute 3 type').selectOption('number');
  await expect(page.getByLabel('Attribute 3 value')).toHaveValue('0');
  await page.getByLabel('Attribute 3 value').fill('R7');
  await page.getByLabel('Attribute 3 type').selectOption('string');
  await page.getByLabel('Attribute 3 type').selectOption('number');
  await expect(page.getByLabel('Attribute 3 value')).toHaveValue('R7');
  await page.getByRole('button', { name: 'Create Device', exact: true }).click();
  await expect(page.getByText('Invalid number value for rack.')).toBeVisible();

  await page.getByLabel('Attribute 3 type').selectOption('string');
  const saved = page.waitForRequest(
    (request) => request.method() === 'POST' && request.url().endsWith('/devices'),
  );
  await page.getByRole('button', { name: 'Create Device', exact: true }).click();
  expect((await saved).postDataJSON().attributes).toEqual({
    ports: 42,
    support: '{"hours":24}',
    rack: 'R7',
  });
});

test('WinRM access is saved as its own scope and reloads into the form @smoke', async ({
  page,
}) => {
  await setupApiMocks(page);
  await page.goto('/devices/new');
  await page.getByLabel('Device Name *').fill('win-app-1');
  await page.getByLabel('Management Host *').fill('192.0.2.40');
  await page.getByLabel('Reach this host over WinRM').check();
  // Both refs are required before the form saves.
  await page.getByRole('button', { name: 'Create Device', exact: true }).click();
  await expect(
    page.getByText('WinRM access requires a username ref and a password ref'),
  ).toBeVisible();
  await page.getByLabel('WinRM Username Ref').fill('svc-hegemony@corp.example');
  await page.getByLabel('WinRM Password Ref').fill("{{ secret('vault://win/password') }}");
  await page.getByLabel("Check the host's TLS certificate").uncheck();
  const saved = page.waitForRequest(
    (request) => request.method() === 'POST' && request.url().endsWith('/devices'),
  );
  await page.getByRole('button', { name: 'Create Device', exact: true }).click();
  // HTTPS is the default, so only the certificate opt-out is stored.
  expect((await saved).postDataJSON().access_config.winrm).toEqual({
    username_ref: 'svc-hegemony@corp.example',
    password_ref: "{{ secret('vault://win/password') }}",
    verify_tls: false,
  });
  await page.getByRole('button', { name: 'Edit', exact: true }).click();
  await expect(page.getByLabel('Reach this host over WinRM')).toBeChecked();
  await expect(page.getByLabel('WinRM Username Ref')).toHaveValue('svc-hegemony@corp.example');
  await expect(page.getByLabel("Check the host's TLS certificate")).not.toBeChecked();
});

test('a gNMI port is saved as its own scope and reloads into the form @smoke', async ({ page }) => {
  await setupApiMocks(page);
  await page.goto('/devices/new');
  await page.getByLabel('Device Name *').fill('srl-1');
  await page.getByLabel('Management Host *').fill('192.0.2.50');
  // The browser refuses a port out of range, so nothing is sent.
  await page.getByLabel('gNMI Port').fill('70000');
  await page.getByRole('button', { name: 'Create Device', exact: true }).click();
  expect(
    await page.getByLabel('gNMI Port').evaluate((input: HTMLInputElement) => input.validity.valid),
  ).toBe(false);
  await expect(page).toHaveURL(/\/devices\/new$/);
  await page.getByLabel('gNMI Port').fill('57400');
  const saved = page.waitForRequest(
    (request) => request.method() === 'POST' && request.url().endsWith('/devices'),
  );
  await page.getByRole('button', { name: 'Create Device', exact: true }).click();
  expect((await saved).postDataJSON().access_config.gnmi).toEqual({ port: 57400 });
  await page.getByRole('button', { name: 'Edit', exact: true }).click();
  await expect(page.getByLabel('gNMI Port')).toHaveValue('57400');
});
