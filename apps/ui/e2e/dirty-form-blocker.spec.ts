// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { getAllSchedules } from './mocks/factories';

const mockSecretBackend = {
  id: 'backend-internal',
  tag: 'vault_internal',
  scheme: 'vault',
  name: 'Internal OpenBao',
  type: 'vault_kv2',
  schema_type: 'vault_approle',
  is_default: true,
  description: 'Internal OpenBao backend',
  config: {},
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-02T00:00:00Z',
  created_by: 'system',
  updated_by: 'system',
} as any;

const mockSecret = {
  id: 'secret-1',
  name: 'Test Secret',
  description: 'E2E test secret',
  backend_id: 'backend-internal',
  backend_scheme: 'vault',
  folder: 'orgs/default/secrets/test-secret',
  keys: ['password'],
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-02T00:00:00Z',
  last_rotated_at: '2026-01-02T00:00:00Z',
  created_by: 'e2e-user',
  updated_by: 'e2e-user',
} as any;

const mockVariable = {
  id: 'variable-1',
  name: 'TEST_VARIABLE',
  description: 'E2E test variable',
  value: 'alpha',
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-02T00:00:00Z',
} as any;

const mockNotificationDestination = {
  id: 'notification-1',
  name: 'Ops Email',
  type: 'email',
  enabled: false,
  config_json: {
    to: ['ops@example.test'],
    cc: [],
    from: 'alerts@example.test',
    smtp_host_ref: 'smtp.example.test',
    smtp_port_ref: '587',
    smtp_username_ref: "{{ secret('vault://orgs/default/secrets/smtp/username') }}",
    smtp_password_ref: "{{ secret('vault://orgs/default/secrets/smtp/password') }}",
    smtp_use_tls_ref: 'false',
    smtp_use_starttls_ref: 'true',
  },
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-02T00:00:00Z',
  created_by: 'e2e-user',
  updated_by: 'e2e-user',
} as any;

const mockWebhook = {
  id: 'webhook-1',
  name: 'Incoming Deploy Hook',
  description: 'Triggers the deploy flow',
  flow_id: 'flow-1',
  flow_name: 'Pre-Change Checks',
  auth_mode: 'hmac_sha256',
  secret_id: 'secret-1',
  enabled: true,
  replay_window_seconds: 300,
  rate_limit_per_minute: 60,
  flow_version: null,
  allowed_source_ips_json: ['192.0.2.0/24'],
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-02T00:00:00Z',
} as any;

const formFixtures: Array<{
  label: string;
  createPath: string;
  editPath: string;
  detailPath: string;
  listPath: string;
  dirtyFieldSelector: string;
  createSubmitLabel: string;
  editSubmitLabel: string;
  createdDetailPattern: RegExp;
  prepareCreate: (page: Page) => Promise<void>;
}> = [
  {
    label: 'Site',
    createPath: '/sites/new',
    editPath: '/sites/site-1/edit',
    detailPath: '/sites/site-1',
    listPath: '/sites',
    dirtyFieldSelector: '#name',
    createSubmitLabel: 'Create',
    editSubmitLabel: 'Update',
    createdDetailPattern: /\/sites\/.+/,
    prepareCreate: async (page) => {
      await page.locator('#name').fill('Created Site');
    },
  },
  {
    label: 'Device',
    createPath: '/devices/new',
    editPath: '/devices/device-1/edit',
    detailPath: '/devices/device-1',
    listPath: '/devices',
    dirtyFieldSelector: '#name',
    createSubmitLabel: 'Create Device',
    editSubmitLabel: 'Update Device',
    createdDetailPattern: /\/devices\/.+/,
    prepareCreate: async (page) => {
      await page.locator('#name').fill('Created Device');
      await page.locator('#mgmtHost').fill('192.0.2.10');
    },
  },
  {
    label: 'Schedule',
    createPath: '/schedules/new',
    editPath: '/schedules/a0000000-0000-4000-8000-000000000001/edit',
    detailPath: '/schedules/a0000000-0000-4000-8000-000000000001',
    listPath: '/schedules',
    dirtyFieldSelector: 'input[placeholder="Enter schedule name"]',
    createSubmitLabel: 'Create Schedule',
    editSubmitLabel: 'Save Changes',
    createdDetailPattern: /\/schedules\/.+/,
    prepareCreate: async (page) => {
      await page.locator('input[placeholder="Enter schedule name"]').fill('Created Schedule');
      await page.getByRole('combobox').first().click();
      await page.getByRole('option', { name: /Pre-Change Checks/ }).click();
      await page.locator('input[type="datetime-local"]').fill('2026-12-01T10:00');
    },
  },
  {
    label: 'Notification destination',
    createPath: '/notifications/new',
    editPath: '/notifications/notification-1/edit',
    detailPath: '/notifications/notification-1',
    listPath: '/notifications',
    dirtyFieldSelector: '[data-testid="notification-name-field"] input',
    createSubmitLabel: 'Create',
    editSubmitLabel: 'Update',
    createdDetailPattern: /\/notifications\/.+/,
    prepareCreate: async (page) => {
      await page
        .locator('[data-testid="notification-name-field"] input')
        .fill('Created Destination');
      const notificationInputs = page.locator('main form input[type="text"]');
      await notificationInputs.nth(1).fill('ops@example.test');
      await page.getByRole('textbox', { name: /^From Address/ }).fill('alerts@example.test');
      await page.getByRole('textbox', { name: /^SMTP Host/ }).fill('smtp.example.test');
    },
  },
  {
    label: 'Webhook',
    createPath: '/webhooks/new',
    editPath: '/webhooks/webhook-1/edit',
    detailPath: '/webhooks/webhook-1',
    listPath: '/webhooks',
    dirtyFieldSelector: '#name',
    createSubmitLabel: 'Create',
    editSubmitLabel: 'Update',
    createdDetailPattern: /\/webhooks\/.+/,
    prepareCreate: async (page) => {
      await page.locator('#name').fill('Created Webhook');
      await page.getByRole('combobox', { name: 'Flow *' }).click();
      await page.getByRole('option', { name: /Pre-Change Checks/ }).click();
      await page.getByRole('combobox', { name: 'Secret' }).click();
      await page.getByRole('option', { name: 'Test Secret' }).click();
    },
  },
  {
    label: 'Secret backend',
    createPath: '/settings/backends/new',
    editPath: '/settings/backends/backend-internal/edit',
    detailPath: '/settings/backends/backend-internal',
    listPath: '/settings/backends',
    dirtyFieldSelector: '#name',
    createSubmitLabel: 'Create Backend',
    editSubmitLabel: 'Save Changes',
    createdDetailPattern: /\/settings\/backends\/.+/,
    prepareCreate: async (page) => {
      await page.getByLabel(/^Tag/).fill('dirty_suite_backend');
      await page.getByLabel(/^Reference Prefix/).fill('dirty_suite_backend');
      await page.getByLabel(/^Name/).fill('Dirty Suite Backend');
    },
  },
  {
    label: 'Variable',
    createPath: '/variables/new',
    editPath: '/variables/variable-1/edit',
    detailPath: '/variables/variable-1',
    listPath: '/variables',
    dirtyFieldSelector: '#description',
    createSubmitLabel: 'Create Variable',
    editSubmitLabel: 'Update Variable',
    createdDetailPattern: /\/variables\/.+/,
    prepareCreate: async (page) => {
      await page.locator('#name').fill('CREATED_VARIABLE');
      await page.locator('#value').fill('created value');
    },
  },
  {
    label: 'Secret',
    createPath: '/secrets/new',
    editPath: '/secrets/secret-1/edit',
    detailPath: '/secrets/secret-1',
    listPath: '/secrets',
    dirtyFieldSelector: '#description',
    createSubmitLabel: 'Create Secret',
    editSubmitLabel: 'Update Secret',
    createdDetailPattern: /\/secrets\/.+/,
    prepareCreate: async (page) => {
      await page.locator('#name').fill('created_secret');
      await page.locator('input[placeholder="Key name (e.g., password)"]').fill('password');
      await page.locator('input[placeholder="Secret value"]').first().fill('supersecret');
    },
  },
];

async function openFormAndTriggerUnsavedGuard(page: Page, fixture: (typeof formFixtures)[number]) {
  await page.goto(fixture.createPath);

  const editableField = page.locator('input:not([disabled]), textarea:not([disabled])').first();
  await expect(editableField).toBeVisible({ timeout: 15000 });

  await editableField.fill('dirty value');
  await page.getByRole('button', { name: 'Cancel' }).first().click();

  await expect(page.getByText('Discard unsaved changes?')).toBeVisible({ timeout: 10000 });

  await page.getByRole('button', { name: 'Stay on page' }).click();
  await expect(page.getByText('Discard unsaved changes?')).not.toBeVisible();

  await page.getByRole('button', { name: 'Cancel' }).first().click();
  await page.getByRole('button', { name: 'Discard changes' }).click();

  await expect(page).toHaveURL(new RegExp(`${fixture.listPath.replaceAll('/', '\\/')}(?:\\?.*)?$`));
}

async function openEditFormAndTriggerUnsavedGuard(
  page: Page,
  fixture: (typeof formFixtures)[number],
) {
  await page.goto(fixture.editPath);

  const editableField = page.locator(fixture.dirtyFieldSelector);
  await expect(editableField).toBeVisible({ timeout: 15000 });

  await editableField.fill('dirty value');
  await page.getByRole('button', { name: 'Cancel' }).first().click();

  await expect(page.getByText('Discard unsaved changes?')).toBeVisible({ timeout: 10000 });

  await page.getByRole('button', { name: 'Discard changes' }).click();

  await expect(page).toHaveURL(
    new RegExp(`${fixture.detailPath.replaceAll('/', '\\/')}(?:\\?.*)?$`),
  );
}

async function verifyPristineEditForm(page: Page, fixture: (typeof formFixtures)[number]) {
  await page.goto(fixture.editPath);

  const editableField = page.locator(fixture.dirtyFieldSelector);
  await expect(editableField).toBeVisible({ timeout: 15000 });

  await expect(page.getByRole('button', { name: fixture.editSubmitLabel })).toBeDisabled();

  await page.getByRole('button', { name: 'Cancel' }).first().click();

  await expect(page).toHaveURL(
    new RegExp(`${fixture.detailPath.replaceAll('/', '\\/')}(?:\\?.*)?$`),
  );
}

async function verifyEditFormEnablesSaveAfterChange(
  page: Page,
  fixture: (typeof formFixtures)[number],
) {
  await page.goto(fixture.editPath);

  const editableField = page.locator(fixture.dirtyFieldSelector);
  const saveButton = page.getByRole('button', { name: fixture.editSubmitLabel });

  await expect(editableField).toBeVisible({ timeout: 15000 });
  await expect(saveButton).toBeDisabled();

  await editableField.fill('dirty value');

  await expect(saveButton).toBeEnabled();
}

async function verifyUntouchedCreateCancel(page: Page, fixture: (typeof formFixtures)[number]) {
  await page.goto(fixture.createPath);

  await expect(page.locator('input:not([disabled]), textarea:not([disabled])').first()).toBeVisible(
    {
      timeout: 15000,
    },
  );

  await page.getByRole('button', { name: 'Cancel' }).first().click();

  await expect(page).toHaveURL(new RegExp(`${fixture.listPath.replaceAll('/', '\\/')}(?:\\?.*)?$`));
  await expect(page.getByText('Discard unsaved changes?')).toHaveCount(0);
}

async function verifyEditSaveLeavesWithoutBlocker(
  page: Page,
  fixture: (typeof formFixtures)[number],
) {
  await page.goto(fixture.editPath);
  await expect(page.locator(fixture.dirtyFieldSelector)).toBeVisible({ timeout: 15000 });

  await page.locator(fixture.dirtyFieldSelector).fill('saved value');
  await page.getByRole('button', { name: fixture.editSubmitLabel }).click();

  await expect(page).toHaveURL(
    new RegExp(`${fixture.detailPath.replaceAll('/', '\\/')}(?:\\?.*)?$`),
    { timeout: 15000 },
  );
  await expect(page.getByText('Discard unsaved changes?')).toHaveCount(0);
}

async function verifyCreateSaveLeavesWithoutBlocker(
  page: Page,
  fixture: (typeof formFixtures)[number],
) {
  await page.goto(fixture.createPath);
  await fixture.prepareCreate(page);

  const createButton = page.getByRole('button', { name: fixture.createSubmitLabel });
  await expect(createButton).toBeEnabled({ timeout: 15000 });
  await createButton.click();

  await expect(page).toHaveURL(fixture.createdDetailPattern, { timeout: 15000 });
  await expect(page.getByText('Discard unsaved changes?')).toHaveCount(0);
}

test.describe('unsaved change blocker on form pages', () => {
  test.beforeEach(async ({ page }) => {
    const schedules = getAllSchedules().map((schedule) =>
      schedule.id === 'a0000000-0000-4000-8000-000000000001'
        ? {
            ...schedule,
            related_targets_json: { primary: ['device-1'] },
          }
        : schedule,
    );

    await setupApiMocks(page, {
      schedules,
      secrets: [mockSecret],
      secretBackends: [mockSecretBackend],
      variables: [mockVariable],
    });

    const notificationDestinations = [{ ...mockNotificationDestination }];
    const webhooks = [{ ...mockWebhook }];

    await page.route(/\/api\/notifications\/destinations(\?.*)?$/, async (route) => {
      const method = route.request().method();

      if (method === 'GET') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(notificationDestinations),
        });
        return;
      }

      if (method === 'POST') {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        const created = {
          id: `notification-${Date.now()}`,
          created_at: '2026-01-03T00:00:00Z',
          updated_at: '2026-01-03T00:00:00Z',
          created_by: 'e2e-user',
          updated_by: 'e2e-user',
          ...body,
        };
        notificationDestinations.push(created as typeof mockNotificationDestination);
        await route.fulfill({
          status: 201,
          contentType: 'application/json',
          body: JSON.stringify(created),
        });
        return;
      }

      await route.fallback();
    });

    await page.route(/\/api\/notifications\/destinations\/[^/?]+(\?.*)?$/, async (route) => {
      const method = route.request().method();
      const destinationId = route
        .request()
        .url()
        .split('/notifications/destinations/')[1]
        ?.split('?')[0];
      const destinationIndex = notificationDestinations.findIndex(
        (item) => item.id === destinationId,
      );

      if (destinationIndex < 0) {
        await route.fulfill({
          status: 404,
          json: { detail: 'Notification destination not found' },
        });
        return;
      }

      if (method === 'GET') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(notificationDestinations[destinationIndex]),
        });
        return;
      }

      if (method === 'PATCH') {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        notificationDestinations[destinationIndex] = {
          ...notificationDestinations[destinationIndex],
          ...body,
          updated_at: '2026-01-03T00:00:00Z',
        };
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(notificationDestinations[destinationIndex]),
        });
        return;
      }

      await route.fallback();
    });

    await page.route(/\/api\/webhooks(\?.*)?$/, async (route) => {
      const method = route.request().method();

      if (method === 'GET') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(webhooks),
        });
        return;
      }

      if (method === 'POST') {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        const created = {
          id: `webhook-${Date.now()}`,
          created_at: '2026-01-03T00:00:00Z',
          updated_at: '2026-01-03T00:00:00Z',
          ...body,
        };
        webhooks.push(created as typeof mockWebhook);
        await route.fulfill({
          status: 201,
          contentType: 'application/json',
          body: JSON.stringify(created),
        });
        return;
      }

      await route.fallback();
    });

    await page.route(/\/api\/webhooks\/[^/?]+(\?.*)?$/, async (route) => {
      const method = route.request().method();
      const webhookId = route.request().url().split('/webhooks/')[1]?.split('?')[0];
      const webhookIndex = webhooks.findIndex((item) => item.id === webhookId);

      if (webhookIndex < 0) {
        await route.fulfill({ status: 404, json: { detail: 'Webhook not found' } });
        return;
      }

      if (method === 'GET') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(webhooks[webhookIndex]),
        });
        return;
      }

      if (method === 'PATCH') {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        webhooks[webhookIndex] = {
          ...webhooks[webhookIndex],
          ...body,
          updated_at: '2026-01-03T00:00:00Z',
        };
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(webhooks[webhookIndex]),
        });
        return;
      }

      await route.fallback();
    });
  });

  for (const fixture of formFixtures) {
    test(`${fixture.label} blocks navigating away from a new form`, async ({ page }) => {
      await openFormAndTriggerUnsavedGuard(page, fixture);
    });

    test(`${fixture.label} blocks navigating away from an existing form`, async ({ page }) => {
      await openEditFormAndTriggerUnsavedGuard(page, fixture);
    });

    test(`${fixture.label} pristine existing form leaves without blocker`, async ({ page }) => {
      await verifyPristineEditForm(page, fixture);
    });

    test(`${fixture.label} untouched create cancel returns to list without blocker`, async ({
      page,
    }) => {
      await verifyUntouchedCreateCancel(page, fixture);
    });

    test(`${fixture.label} edit form enables save only after changes`, async ({ page }) => {
      await verifyEditFormEnablesSaveAfterChange(page, fixture);
    });

    test(`${fixture.label} successful edit save returns to detail without blocker`, async ({
      page,
    }) => {
      await verifyEditSaveLeavesWithoutBlocker(page, fixture);
    });

    test(`${fixture.label} successful create save returns to detail without blocker`, async ({
      page,
    }) => {
      await verifyCreateSaveLeavesWithoutBlocker(page, fixture);
    });
  }

  test('Variable edit form blocks leaving after editing the description field', async ({
    page,
  }) => {
    await setupApiMocks(page, {
      schedules: getAllSchedules(),
      secrets: [mockSecret],
      secretBackends: [mockSecretBackend],
      variables: [mockVariable],
    });

    await page.goto('/variables/variable-1/edit');
    await expect(page.locator('#description')).toBeVisible({ timeout: 15000 });

    await page.locator('#description').fill('Updated description');
    await page.getByRole('button', { name: 'Cancel' }).first().click();

    await expect(page.getByText('Discard unsaved changes?')).toBeVisible({ timeout: 10000 });

    await page.getByRole('button', { name: 'Stay on page' }).click();
    await expect(page.getByText('Discard unsaved changes?')).not.toBeVisible();
  });

  test('Variable edit form blocks leaving after editing the value textarea', async ({ page }) => {
    await setupApiMocks(page, {
      schedules: getAllSchedules(),
      secrets: [mockSecret],
      secretBackends: [mockSecretBackend],
      variables: [mockVariable],
    });

    await page.goto('/variables/variable-1/edit');
    await expect(page.locator('#value')).toBeVisible({ timeout: 15000 });

    await page.locator('#value').fill('{"updated":true}');
    await page.getByRole('button', { name: 'Cancel' }).first().click();

    await expect(page.getByText('Discard unsaved changes?')).toBeVisible({ timeout: 10000 });

    await page.getByRole('button', { name: 'Discard changes' }).click();

    await expect(page).toHaveURL(/\/variables\/variable-1$/);
  });

  test('Secret edit form still blocks after discarding and reopening the same secret', async ({
    page,
  }) => {
    await page.goto('/secrets');
    await expect(page.locator('tbody tr').filter({ hasText: 'Test Secret' }).first()).toBeVisible({
      timeout: 15000,
    });

    await page.locator('tbody tr').filter({ hasText: 'Test Secret' }).first().click();
    await expect(page).toHaveURL(/\/secrets\/secret-1$/);
    await page.getByRole('button', { name: 'Edit' }).click();
    await expect(page).toHaveURL(/\/secrets\/secret-1\/edit$/);
    await expect(page.locator('#description')).toBeVisible({ timeout: 15000 });

    const updateButton = page.getByRole('button', { name: 'Update Secret' });
    await expect(updateButton).toBeDisabled();

    await page.locator('#description').fill('Updated once');
    await expect(updateButton).toBeEnabled();

    await page.getByRole('button', { name: 'Cancel' }).first().click();
    await page.getByRole('button', { name: 'Discard changes' }).click();
    await expect(page).toHaveURL(/\/secrets\/secret-1$/);

    await page.getByRole('button', { name: 'Edit' }).click();
    await expect(page).toHaveURL(/\/secrets\/secret-1\/edit$/);
    await expect(page.locator('#description')).toBeVisible({ timeout: 15000 });
    await expect(updateButton).toBeDisabled();

    await page.locator('#description').fill('Updated twice');
    await expect(updateButton).toBeEnabled();

    await page.getByRole('button', { name: 'Cancel' }).first().click();
    await expect(page.getByText('Discard unsaved changes?')).toBeVisible({ timeout: 10000 });
  });

  test('Secret edit form save leaves without blocker', async ({ page }) => {
    await page.goto('/secrets/secret-1/edit');
    await expect(page.locator('#description')).toBeVisible({ timeout: 15000 });

    await page.locator('#description').fill('Saved description');
    await page.getByRole('button', { name: 'Update Secret' }).click();

    await expect(page).toHaveURL(/\/secrets\/secret-1$/);
    await expect(page.getByText('Discard unsaved changes?')).toHaveCount(0);
  });

  test('Secret create form leaves without blocker when untouched', async ({ page }) => {
    await page.goto('/secrets/new');
    await expect(page.locator('#name')).toBeVisible({ timeout: 15000 });

    await page.getByRole('button', { name: 'Cancel' }).click();
    await expect(page).toHaveURL(/\/secrets$/);
    await expect(page.getByText('Discard unsaved changes?')).toHaveCount(0);
  });

  test('Secret create form save leaves without blocker and opens the created secret detail', async ({
    page,
  }) => {
    await page.goto('/secrets/new');
    await expect(page.locator('#name')).toBeVisible({ timeout: 15000 });

    await page.locator('#name').fill('created_secret');
    await page.locator('#description').fill('Created description');
    await page.locator('input[placeholder="Key name (e.g., password)"]').fill('password');
    await page.locator('input[placeholder="Secret value"]').first().fill('supersecret');
    const createSecretButton = page.getByRole('button', { name: 'Create Secret' });
    await expect(createSecretButton).toBeEnabled({ timeout: 15000 });
    await createSecretButton.click();

    await expect(page).toHaveURL(/\/secrets\/.+/);
    await expect(page.getByText('Discard unsaved changes?')).toHaveCount(0);
  });

  test('Variable edit form still blocks after discarding and reopening the same variable', async ({
    page,
  }) => {
    await page.goto('/variables');
    await expect(page.locator('tbody tr').filter({ hasText: 'TEST_VARIABLE' }).first()).toBeVisible(
      {
        timeout: 15000,
      },
    );

    await page.locator('tbody tr').filter({ hasText: 'TEST_VARIABLE' }).first().click();
    await expect(page).toHaveURL(/\/variables\/variable-1$/);
    await page.getByRole('button', { name: 'Edit' }).click();
    await expect(page).toHaveURL(/\/variables\/variable-1\/edit$/);
    await expect(page.locator('#description')).toBeVisible({ timeout: 15000 });

    const updateButton = page.getByRole('button', { name: 'Update Variable' });
    await expect(updateButton).toBeDisabled();

    await page.locator('#description').fill('Updated once');
    await expect(updateButton).toBeEnabled();

    await page.getByRole('button', { name: 'Cancel' }).first().click();
    await page.getByRole('button', { name: 'Discard changes' }).click();
    await expect(page).toHaveURL(/\/variables\/variable-1$/);

    await page.getByRole('button', { name: 'Edit' }).click();
    await expect(page).toHaveURL(/\/variables\/variable-1\/edit$/);
    await expect(page.locator('#description')).toBeVisible({ timeout: 15000 });
    await expect(updateButton).toBeDisabled();

    await page.locator('#description').fill('Updated twice');
    await expect(updateButton).toBeEnabled();

    await page.getByRole('button', { name: 'Cancel' }).first().click();
    await expect(page.getByText('Discard unsaved changes?')).toBeVisible({ timeout: 10000 });
  });

  test('Webhook edit form save leaves without blocker', async ({ page }) => {
    await page.goto('/webhooks/webhook-1/edit');
    await expect(page.locator('#name')).toBeVisible({ timeout: 15000 });

    await page.locator('#name').fill('Updated webhook');
    await page.getByRole('button', { name: 'Update' }).click();

    await expect(page).toHaveURL(/\/webhooks\/webhook-1$/);
    await expect(page.getByText('Discard unsaved changes?')).toHaveCount(0);
  });
});
