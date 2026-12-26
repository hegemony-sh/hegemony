// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import type { AuditSinkRead, AuditSinkTypeRead } from '../src/api/contract';

const PAGE_PATH = '/settings/audit-streaming';

const TYPES: AuditSinkTypeRead[] = [
  {
    sink_type: 'https',
    display_name: 'HTTPS',
    description: 'NDJSON over HTTPS POST',
    config_schema: {
      type: 'object',
      properties: {
        url: { type: 'string', title: 'URL' },
        token: { type: 'string', title: 'Token', x_secret_ref: true },
      },
      required: ['url'],
    },
    formats: ['hegemony.v1', 'cloudevents.v1'],
    base_sink_type: null,
    can_check: true,
  },
];

function sink(overrides: Partial<AuditSinkRead> = {}): AuditSinkRead {
  return {
    id: 'sink-1',
    name: 'Corporate SIEM',
    sink_type: 'https',
    event_format: 'hegemony.v1',
    config: { url: 'https://siem.example/ingest' },
    enabled: true,
    delivered_seq: 40,
    pending: 2,
    status: 'healthy',
    consecutive_failures: 0,
    next_attempt_at: null,
    last_error: null,
    last_error_at: null,
    last_delivered_at: '2026-12-21T10:00:00Z',
    created_by: 'admin',
    created_at: '2026-12-01T10:00:00Z',
    updated_at: null,
    ...overrides,
  };
}

/** Serve the audit sink routes from an in-memory list the test can inspect. */
async function mockSinks(page: Page, sinks: AuditSinkRead[]) {
  await page.route('**/api/settings/audit-sinks/types', async (route) => {
    await route.fulfill({ status: 200, json: TYPES });
  });
  await page.route('**/api/settings/audit-sinks', async (route) => {
    const method = route.request().method();
    if (method === 'GET') {
      await route.fulfill({ status: 200, json: sinks });
      return;
    }
    if (method !== 'POST') {
      await route.fallback();
      return;
    }
    const body = route.request().postDataJSON() as Record<string, unknown>;
    const config = body.config as Record<string, unknown>;
    if (config.token && !String(config.token).startsWith('{{')) {
      await route.fulfill({
        status: 400,
        json: { detail: "Credential fields 'token' must be secret references, not values" },
      });
      return;
    }
    const created = sink({
      id: `sink-${sinks.length + 1}`,
      name: String(body.name),
      config,
      pending: 0,
      last_delivered_at: null,
    });
    sinks.push(created);
    await route.fulfill({ status: 201, json: created });
  });
  await page.route('**/api/settings/audit-sinks/*/test', async (route) => {
    await route.fulfill({
      status: 200,
      json: { success: false, message: 'PermanentDeliveryError: 401 from the receiver' },
    });
  });
  await page.route('**/api/settings/audit-sinks/sink-*', async (route) => {
    const id = new URL(route.request().url()).pathname.split('/').pop() ?? '';
    const index = sinks.findIndex((item) => item.id === id);
    const method = route.request().method();
    if (method === 'DELETE' && index >= 0) {
      sinks.splice(index, 1);
      await route.fulfill({ status: 204, body: '' });
      return;
    }
    if (method === 'PATCH' && index >= 0) {
      const body = route.request().postDataJSON() as Partial<AuditSinkRead>;
      sinks[index] = { ...sinks[index], ...body, status: 'healthy', last_error: null };
      await route.fulfill({ status: 200, json: sinks[index] });
      return;
    }
    await route.fallback();
  });
}

async function openPage(page: Page, sinks: AuditSinkRead[]) {
  await setupApiMocks(page);
  await mockSinks(page, sinks);
  await page.goto(PAGE_PATH);
  await page.waitForURL(`**${PAGE_PATH}`);
  await expect(page.getByRole('heading', { name: 'Audit Streaming', exact: true })).toBeVisible({
    timeout: 15000,
  });
}

test.describe('Audit streaming settings page @smoke', () => {
  test('the Settings tile leads to the sinks and their delivery state', async ({ page }) => {
    await setupApiMocks(page);
    await mockSinks(page, [
      sink(),
      sink({
        id: 'sink-2',
        name: 'Backup collector',
        status: 'failing',
        last_error: '401 token refused',
        pending: 1200,
      }),
    ]);
    await page.goto('/settings');
    await page.waitForURL('**/settings');
    await page
      .getByRole('main')
      .getByRole('link', { name: /^Audit Streaming\b/ })
      .click();
    await page.waitForURL(`**${PAGE_PATH}`);

    const table = page.getByRole('table');
    await expect(table.getByRole('row', { name: /Corporate SIEM/ })).toContainText('Healthy');
    const failing = table.getByRole('row', { name: /Backup collector/ });
    await expect(failing).toContainText('Failing');
    await expect(failing).toContainText('401 token refused');
    await expect(failing).toContainText('1,200');
  });

  test('an admin adds a sink from the type’s schema', async ({ page }) => {
    const sinks: AuditSinkRead[] = [];
    await openPage(page, sinks);
    await expect(page.getByText('No audit sinks')).toBeVisible();

    await page.getByRole('button', { name: 'Add sink' }).click();
    const dialog = page.getByRole('dialog', { name: 'Add Audit Sink' });
    await dialog.getByLabel('Name').fill('Splunk');
    await dialog.getByRole('combobox', { name: 'Type' }).click();
    await page.getByRole('option', { name: 'HTTPS' }).click();
    await dialog.getByLabel('URL').fill('https://splunk.example/services/collector');
    await dialog.getByRole('button', { name: 'Add sink' }).click();

    await expect(dialog).toHaveCount(0);
    await expect(page.getByText('Splunk added')).toBeVisible();
    await expect(page.getByRole('table').getByText('Splunk', { exact: true })).toBeVisible();
    expect(sinks[0].config).toMatchObject({ url: 'https://splunk.example/services/collector' });
  });

  test('a save in progress cannot be cancelled', async ({ page }) => {
    await openPage(page, []);
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    // Registered after the shared mocks, so it answers the POST first.
    await page.route('**/api/settings/audit-sinks', async (route) => {
      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }
      await held;
      await route.fulfill({ status: 201, json: sink({ id: 'sink-9', name: 'Slow' }) });
    });

    await page.getByRole('button', { name: 'Add sink' }).click();
    const dialog = page.getByRole('dialog', { name: 'Add Audit Sink' });
    await dialog.getByLabel('Name').fill('Slow');
    await dialog.getByRole('combobox', { name: 'Type' }).click();
    await page.getByRole('option', { name: 'HTTPS' }).click();
    await dialog.getByLabel('URL').fill('https://slow.example/in');
    await dialog.getByRole('button', { name: 'Add sink' }).click();

    await expect(dialog.getByRole('button', { name: 'Saving…' })).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Cancel' })).toBeDisabled();
    release();
    await expect(dialog).toHaveCount(0);
  });

  test('with no sink types the page says why nothing can be added', async ({ page }) => {
    await setupApiMocks(page);
    await mockSinks(page, []);
    await page.route('**/api/settings/audit-sinks/types', async (route) => {
      await route.fulfill({ status: 200, json: [] });
    });
    await page.goto(PAGE_PATH);

    await expect(page.getByText('No audit sink types are available')).toBeVisible({
      timeout: 15000,
    });
  });

  test('a sink whose plugin is gone can only be turned off', async ({ page }) => {
    await openPage(page, [sink({ sink_type: 'removed-sink' })]);

    await page.getByRole('button', { name: 'Edit Corporate SIEM' }).click();
    const dialog = page.getByRole('dialog', { name: 'Edit Corporate SIEM' });
    await expect(dialog).toContainText("'removed-sink' is not installed");
    await expect(dialog.getByLabel('Name')).toBeDisabled();
    const save = dialog.getByRole('button', { name: 'Save' });
    await expect(save).toBeDisabled();

    await dialog.getByRole('checkbox', { name: 'Enabled' }).click();
    const patched = page.waitForRequest((request) => request.method() === 'PATCH');
    await save.click();
    // The server refuses every other field while the plugin is missing.
    expect((await patched).postDataJSON()).toEqual({ enabled: false });
    await expect(dialog).toHaveCount(0);
    await expect(page.getByRole('row', { name: /Corporate SIEM/ })).toContainText('Disabled');

    // Turning it on again needs the plugin.
    await page.getByRole('button', { name: 'Edit Corporate SIEM' }).click();
    await expect(dialog.getByRole('checkbox', { name: 'Enabled' })).toBeDisabled();
    await expect(save).toBeDisabled();
  });

  test('the connection test result and delete reach the admin', async ({ page }) => {
    await openPage(page, [sink()]);

    await page.getByRole('button', { name: 'Test Corporate SIEM' }).click();
    await expect(page.getByText('401 from the receiver')).toBeVisible();

    await page.getByRole('button', { name: 'Delete Corporate SIEM' }).click();
    await page.getByRole('dialog').getByRole('button', { name: 'Delete' }).click();
    await expect(page.getByText('Corporate SIEM no longer receives the audit log')).toBeVisible();
    await expect(page.getByText('No audit sinks')).toBeVisible();
  });
});
