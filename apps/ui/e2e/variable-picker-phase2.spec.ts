// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';

/**
 * Variable Picker Phase 2 — Notification, Device, and Files tab integrations.
 *
 * Uses mocked `/api/variable-contexts` from shared mocks (context-aware).
 *
 * @smoke
 */

test.describe('Variable Picker Phase 2 @smoke', () => {
  // ── Notification Form ──────────────────────────────────────
  test('notification form shows picker next to payload template and subject prefix', async ({
    page,
  }) => {
    await setupApiMocks(page);

    await page.goto('/notifications/new');
    await page.waitForURL('**/notifications/new');

    // Select Outgoing Webhook type
    const typeCombo = page.getByLabel('Destination type');
    await expect(typeCombo).toBeVisible({ timeout: 10000 });
    await typeCombo.click();
    await page.getByRole('option', { name: /Outgoing Webhook/i }).click();

    // Payload Template area should have a VariablePicker
    const payloadField = page.getByTestId('payload-template-field');
    await expect(payloadField).toBeVisible({ timeout: 10000 });
    const payloadPicker = payloadField.getByLabel('Insert variable');
    await expect(payloadPicker).toBeVisible();
  });

  test('notification form payload picker shows destination message fields scope', async ({
    page,
  }) => {
    await setupApiMocks(page);

    await page.goto('/notifications/new');
    await page.waitForURL('**/notifications/new');

    const typeCombo = page.getByLabel('Destination type');
    await expect(typeCombo).toBeVisible({ timeout: 10000 });
    await typeCombo.click();
    await page.getByRole('option', { name: /Outgoing Webhook/i }).click();

    const payloadField = page.getByTestId('payload-template-field');
    await expect(payloadField).toBeVisible({ timeout: 10000 });
    const payloadPicker = payloadField.getByLabel('Insert variable');

    // Open the picker and verify destination-message-specific scope heading
    await payloadPicker.click();
    const popover = page.getByRole('dialog');
    await expect(popover).toBeVisible({ timeout: 5000 });
    await expect(popover.getByText('Destination Message Fields')).toBeVisible();
    // Expand the scope (scopes start collapsed)
    await popover.getByText('Destination Message Fields').click();
    await expect(popover.getByRole('option', { name: /\{\{ title \}\}/ })).toBeVisible();
  });

  test('notification form accepts templated endpoint URL strings', async ({ page }) => {
    await setupApiMocks(page);

    let createRequestBody: Record<string, unknown> | null = null;
    await page.route('**/api/notifications/destinations', async (route) => {
      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }

      createRequestBody = route.request().postDataJSON() as Record<string, unknown>;
      await route.fulfill({
        status: 201,
        json: {
          id: 'test-dest-1',
          name: createRequestBody?.name ?? 'Templated Webhook',
          type: 'outgoing_webhook',
          enabled: true,
          config_json: createRequestBody?.config_json ?? {},
        },
      });
    });

    await page.goto('/notifications/new');
    await page.waitForURL('**/notifications/new');

    await page
      .getByTestId('notification-name-field')
      .getByRole('textbox')
      .fill('Templated Webhook');

    const typeCombo = page.getByRole('combobox').first();
    await expect(typeCombo).toBeVisible({ timeout: 5000 });
    await typeCombo.click();
    await page.getByRole('option', { name: /Outgoing Webhook/i }).click();

    await page
      .getByTestId('webhook-url-field')
      .getByRole('textbox')
      .fill('https://hooks.example.com/{{ vars.TENANT }}');

    const createButton = page.getByRole('button', { name: 'Create' });
    await expect(createButton).toBeEnabled();
    await createButton.click();

    await expect
      .poll(() => {
        const config = createRequestBody?.config_json as Record<string, unknown> | undefined;
        return typeof config?.url === 'string' ? config.url : undefined;
      })
      .toBe('https://hooks.example.com/{{ vars.TENANT }}');
    await expect(page).toHaveURL(/\/notifications\/test-dest-1$/);
  });

  test('notification plugin secret-ref fields show picker and plaintext warning', async ({
    page,
  }) => {
    await setupApiMocks(page);

    await page.route('**/api/notifications/destination-types', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }

      await route.fulfill({
        status: 200,
        json: {
          types: [
            {
              destination_type: 'email',
              display_name: 'Email',
              description: 'SMTP email destination',
              config_schema: { type: 'object' },
              is_preset: false,
              base_transport: null,
            },
            {
              destination_type: 'shoutrrr',
              display_name: 'Shoutrrr (Custom URL)',
              description: 'Shoutrrr destination',
              config_schema: { type: 'object' },
              is_preset: false,
              base_transport: null,
            },
            {
              destination_type: 'outgoing_webhook',
              display_name: 'Outgoing Webhook',
              description: 'Outgoing webhook destination',
              config_schema: { type: 'object' },
              is_preset: false,
              base_transport: null,
            },
            {
              destination_type: 'webex',
              display_name: 'Webex',
              description: 'Friendly Webex preset',
              is_preset: true,
              base_transport: 'shoutrrr',
              config_schema: {
                type: 'object',
                properties: {
                  token: {
                    type: 'string',
                    title: 'Incoming webhook token',
                    format: 'secret-ref',
                    description: 'Secret reference for the Webex incoming webhook token',
                  },
                  room: {
                    type: 'string',
                    title: 'Room ID',
                  },
                },
                required: ['token', 'room'],
              },
            },
          ],
        },
      });
    });

    await page.goto('/notifications/new');
    await page.waitForURL('**/notifications/new');

    const typeCombo = page.getByLabel('Destination type');
    await expect(typeCombo).toBeVisible({ timeout: 10000 });
    await typeCombo.click();
    await page.getByRole('option', { name: 'Webex' }).click();

    const tokenInput = page.getByLabel(/Incoming webhook token/i);
    await expect(tokenInput).toBeVisible();
    const tokenField = page.getByTestId('schema-secret-field-token');
    await expect(tokenField.getByLabel('Insert variable')).toBeVisible();

    await tokenInput.fill('plain-token-value');
    await expect(tokenField.getByText('This value is not a secure reference')).toBeVisible();
  });

  // ── Device Form ────────────────────────────────────────────
  test('device form shows picker next to hostname and management host', async ({ page }) => {
    await setupApiMocks(page);

    await page.goto('/devices/new');
    await page.waitForURL('**/devices/new');

    // Hostname picker
    const hostnameField = page.getByTestId('hostname-field');
    await expect(hostnameField).toBeVisible({ timeout: 10000 });
    const hostnamePicker = hostnameField.getByLabel('Insert variable');
    await expect(hostnamePicker).toBeVisible();

    // Management Host picker
    const mgmtField = page.getByTestId('mgmt-host-field');
    await expect(mgmtField).toBeVisible();
    const mgmtPicker = mgmtField.getByLabel('Insert variable');
    await expect(mgmtPicker).toBeVisible();
  });
});
