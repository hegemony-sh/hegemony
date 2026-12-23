// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import type { CapabilityItem } from '../src/api/contract';
import {
  createDevice,
  createDeviceFieldInterface,
  createFlow,
  createFlowDefinitionJson,
  createSchedule,
  createSite,
} from './mocks/factories';

async function waitForSchedulesPage(page: Page) {
  // /schedules redirects to the merged Triggers page's Schedules tab.
  await page.waitForURL('**/triggers/schedules');
  await expect(page.getByRole('heading', { name: 'Triggers', exact: true })).toBeVisible({
    timeout: 15000,
  });
  await expect(page.getByRole('tab', { name: 'Schedules', exact: true })).toHaveAttribute(
    'aria-selected',
    'true',
  );
  await expect(page.getByRole('button', { name: 'New Schedule' })).toBeVisible({ timeout: 15000 });
  await expect(page.getByRole('tab', { name: /Upcoming/ })).toBeVisible();
}

test.describe('Schedules Page @smoke', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
    await page.goto('/schedules');
  });

  test('displays schedules page with header and tab buttons', async ({ page }) => {
    // Page header
    await waitForSchedulesPage(page);
    await expect(page.getByRole('button', { name: 'New Schedule' })).toBeVisible();

    // Tab-style buttons use tab roles; accessible name includes count
    await expect(page.getByRole('tab', { name: /Upcoming/ })).toBeVisible();
    await expect(page.getByRole('tab', { name: /All schedules/ })).toBeVisible();
  });

  test('shows schedules in upcoming tab', async ({ page }) => {
    await waitForSchedulesPage(page);
    // Should show active schedules
    await expect(page.getByText('Daily Health Checks')).toBeVisible();
    await expect(page.getByText('Weekly Backup')).toBeVisible();
    await expect(page.getByText('Maintenance Window')).toBeVisible();

    // Should not show completed schedules in upcoming tab
    await expect(page.getByText('Completed Upgrade Schedule')).not.toBeVisible();
  });

  test('shows all schedules in all tab', async ({ page }) => {
    // Click on "All schedules" button
    await page.getByRole('tab', { name: /All schedules/ }).click();

    // Should show all schedules including completed
    await expect(page.getByText('Daily Health Checks')).toBeVisible();
    await expect(page.getByText('Completed Upgrade Schedule')).toBeVisible();
  });

  test('displays schedule types and cadences', async ({ page }) => {
    await waitForSchedulesPage(page);
    // Check schedule types in the table
    const oneTimeLabels = page.getByText('One-time');
    await expect(oneTimeLabels.first()).toBeVisible();

    const recurringLabels = page.getByText('Recurring');
    await expect(recurringLabels.first()).toBeVisible();

    // Check cron expressions are displayed (format: "Cron (UTC): ...")
    await expect(page.getByText('Cron (UTC): 0 2 * * *')).toBeVisible();
    await expect(page.getByText('Cron (UTC): 0 0 * * 0')).toBeVisible();
  });

  test('opens and closes create schedule dialog', async ({ page }) => {
    // Click "New Schedule" button - navigates to /schedules/new
    await page.getByRole('button', { name: 'New Schedule' }).click();

    // Wait for navigation to schedule form page
    await page.waitForURL('**/schedules/new');

    // Form page should be visible with heading
    await expect(page.getByRole('heading', { name: /schedule/i })).toBeVisible();
  });

  test('displays schedule action menu', async ({ page }) => {
    await waitForSchedulesPage(page);
    // Each schedule row should have a row actions menu (three dots button)
    // Click the first row's actions menu
    const table = page.locator('table').first();
    const actionsButtons = table.getByRole('button', { name: 'Open menu' });
    await actionsButtons.first().click();

    // Should show action options in dropdown
    await expect(page.getByRole('menuitem', { name: 'Edit' })).toBeVisible();
    await expect(page.getByRole('menuitem', { name: 'Run now' })).toBeVisible();
    await expect(page.getByRole('menuitem', { name: 'Pause' })).toBeVisible();
    await expect(page.getByRole('menuitem', { name: 'Delete' })).toBeVisible();
  });

  test('an operator is offered only Run now: changing schedules is the editor role', async ({
    page,
  }) => {
    const denied: CapabilityItem[] = [
      { method: 'POST', path: '/schedules', policy: 'editor' },
      { method: 'PATCH', path: '/schedules/{schedule_id}', policy: 'editor' },
      { method: 'DELETE', path: '/schedules/{schedule_id}', policy: 'editor' },
    ].map((item) => ({ ...item, allowed: false, scope: 'org' as const }));
    await page.route('**/api/auth/capabilities', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({ status: 200, json: { items: denied } });
    });
    await page.goto('/schedules');
    await waitForSchedulesPage(page);

    const table = page.locator('table').first();
    await table.getByRole('button', { name: 'Open menu' }).first().click();
    await expect(page.getByRole('menuitem', { name: 'Run now' })).toBeVisible();
    for (const name of ['Edit', 'Duplicate', 'Pause', 'Delete']) {
      await expect(page.getByRole('menuitem', { name })).toHaveCount(0);
    }
  });

  test('shows empty state when no schedules exist', async ({ page }) => {
    // Set up page with empty schedules
    await setupApiMocks(page, { schedules: [] });
    await page.goto('/schedules');

    // Should show empty state
    await waitForSchedulesPage(page);
    await expect(page.getByText('No upcoming schedules')).toBeVisible();
    await expect(
      page.getByText('Create a schedule to automate one-time or recurring workflow runs.'),
    ).toBeVisible();
  });

  test('create schedule form shows flow selection', async ({ page }) => {
    // Wait for schedules page to fully load before navigating
    await waitForSchedulesPage(page);

    // Navigate to new schedule form
    await page.getByRole('button', { name: 'New Schedule' }).click();
    await page.waitForURL('**/schedules/new');

    // Wait for the form to be fully loaded
    await expect(page.getByRole('heading', { name: 'New Schedule' })).toBeVisible({
      timeout: 15000,
    });

    // Find and click the flow dropdown (labeled "Flow" with placeholder "Select a flow...")
    const flowSelect = page.locator('button[role="combobox"]').filter({ hasText: 'Select a flow' });
    await flowSelect.click();

    // Wait for dropdown to open and show flows from mock data
    await expect(page.getByRole('option', { name: /Pre-Change Checks/ })).toBeVisible();
    await expect(page.getByRole('option', { name: /Post-Change Verification/ })).toBeVisible();
  });

  test('a flow with a maintenance window warns that a schedule stores fixed dates', async ({
    page,
  }) => {
    const compiled_contract = {
      sections: [{ id: 'main', title: 'Inputs', description: null, rows: [{ field_ids: ['mw'] }] }],
      fields: {
        mw: {
          type: 'core.time_window',
          label: 'Maintenance window',
          description: null,
          required: true,
          multiple: false,
          default_value: null,
          config: {},
          routes_to: 'inputs',
        },
      },
    };
    const flow = createFlow({
      id: 'flow-schedule-window',
      name: 'Scheduled Window Flow',
      definition_json: createFlowDefinitionJson(),
    });
    await setupApiMocks(page, { flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });

    await page.goto('/schedules/new');
    await expect(page.getByRole('heading', { name: 'New Schedule' })).toBeVisible({
      timeout: 15000,
    });
    await page.locator('button[role="combobox"]').filter({ hasText: 'Select a flow' }).click();
    await page.getByRole('option', { name: /Scheduled Window Flow/ }).click();

    await expect(page.getByRole('note')).toContainText('The schedule stores the dates you pick');
  });

  test('create schedule uses target picker selected devices in related targets', async ({
    page,
  }) => {
    const site = createSite({ id: 'site-schedule-dc', name: 'Schedule DC' });
    const device = createDevice({
      id: 'device-schedule-router',
      name: 'schedule-router',
      mgmt_host: '192.0.2.50',
      site_id: site.id,
      tags: { role: 'edge' },
    });
    const { form, compiled_contract } = createDeviceFieldInterface({
      fieldId: 'primary',
      role: 'primary',
      label: 'Primary target',
      multiple: false,
    });
    const flow = createFlow({
      id: 'flow-schedule-target-picker',
      name: 'Scheduled Target Picker Flow',
      definition_json: createFlowDefinitionJson({ form }),
    });
    let createScheduleRequest: Record<string, unknown> | null = null;

    await setupApiMocks(page, { sites: [site], devices: [device], flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ graph: form, compiled_contract }),
      });
    });
    await page.route(/\/api\/schedules(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }
      createScheduleRequest = route.request().postDataJSON() as Record<string, unknown>;
      await route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify({ id: 'schedule-target-picker', ...createScheduleRequest }),
      });
    });

    await page.goto('/schedules/new');
    await expect(page.getByRole('heading', { name: 'New Schedule' })).toBeVisible({
      timeout: 15000,
    });

    await page.getByPlaceholder('Enter schedule name').fill('Targeted schedule');
    await page.locator('input[type="datetime-local"]').fill('2026-06-01T12:00');
    await page.locator('button[role="combobox"]').filter({ hasText: 'Select a flow' }).click();
    await page.getByRole('option', { name: /Scheduled Target Picker Flow/ }).click();

    await page.getByRole('button', { name: 'No devices selected' }).click();
    const dialog = page.getByRole('dialog', { name: /Select devices for primary/ });
    await expect(dialog).toBeVisible();
    await dialog.getByLabel('Search devices').fill('schedule-router');
    const deviceRow = dialog.getByRole('button', { name: /schedule-router/ });
    await expect(deviceRow).toBeVisible();
    await deviceRow.click();

    await expect(page.getByRole('button', { name: 'schedule-router', exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'Create Schedule' }).click();

    await expect(page).toHaveURL(/\/schedules\/schedule-target-picker$/);
    // Device-target fields submit through params (keyed by field id); the
    // backend splits them into related_targets at schedule creation.
    expect(createScheduleRequest).toMatchObject({
      flow_id: 'flow-schedule-target-picker',
      params: { primary: ['device-schedule-router'] },
    });
  });

  test('a refused save turns a missing flow parameter into an error', async ({ page }) => {
    const compiled_contract = {
      sections: [
        { id: 'main', title: 'Inputs', description: null, rows: [{ field_ids: ['ticket'] }] },
      ],
      fields: {
        ticket: {
          type: 'core.text',
          label: 'Ticket',
          description: null,
          required: true,
          multiple: false,
          default_value: null,
          config: {},
          routes_to: 'inputs',
        },
      },
    };
    const flow = createFlow({
      id: 'flow-schedule-required',
      name: 'Scheduled Required Flow',
      definition_json: createFlowDefinitionJson(),
    });
    await setupApiMocks(page, { flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });

    await page.goto('/schedules/new');
    await expect(page.getByRole('heading', { name: 'New Schedule' })).toBeVisible({
      timeout: 15000,
    });
    await page.locator('input[type="datetime-local"]').fill('2026-06-01T12:00');
    await page.locator('button[role="combobox"]').filter({ hasText: 'Select a flow' }).click();
    await page.getByRole('option', { name: /Scheduled Required Flow/ }).click();
    const ticketField = page.locator('[data-field-id="ticket"]');
    await expect(ticketField).toHaveAttribute('data-field-state', 'none');

    // The schedule name is empty, so the browser itself stops the save and
    // keeps the cursor there; the missing parameter still shows as an error.
    const name = page.getByPlaceholder('Enter schedule name');
    await page.getByRole('button', { name: 'Create Schedule' }).click();
    await expect(ticketField.getByRole('alert')).toHaveText('Error: Ticket is required.');
    await expect(name).toBeFocused();

    // With the name filled, the save reaches the form's own check.
    await name.fill('Nightly');
    await page.getByRole('button', { name: 'Create Schedule' }).click();
    await expect(ticketField).toHaveAttribute('data-field-state', 'error');
    await expect(page).toHaveURL(/\/schedules\/new$/);
  });

  test('a template default nobody changed is not saved with the schedule', async ({ page }) => {
    const compiled_contract = {
      sections: [
        { id: 'where', title: 'Where', description: null, rows: [{ field_ids: ['region'] }] },
      ],
      fields: {
        region: {
          type: 'core.enum',
          label: 'Region',
          description: null,
          required: false,
          multiple: false,
          default_value: '{{ vars.REGION }}',
          config: {},
          option_source: {
            kind: 'core.static',
            static_options: [
              { value: 'emea', label: 'EMEA' },
              { value: 'amer', label: 'AMER' },
            ],
            filters: null,
            config: null,
          },
          routes_to: 'inputs',
        },
      },
    };
    const flow = createFlow({
      id: 'flow-schedule-template-default',
      name: 'Scheduled Template Default Flow',
      definition_json: createFlowDefinitionJson(),
    });
    let createScheduleRequest: Record<string, unknown> | null = null;

    await setupApiMocks(page, { flows: [flow] });
    await page.route(/\/api\/flows\/[^/]+\/interface(\?.*)?$/, async (route) => {
      await route.fulfill({
        status: 200,
        json: { graph: { nodes: [], edges: [] }, compiled_contract },
      });
    });
    await page.route(/\/api\/schedules(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'POST') {
        await route.fallback();
        return;
      }
      createScheduleRequest = route.request().postDataJSON() as Record<string, unknown>;
      await route.fulfill({
        status: 201,
        json: { id: 'schedule-template-default', ...createScheduleRequest },
      });
    });

    await page.goto('/schedules/new');
    await expect(page.getByRole('heading', { name: 'New Schedule' })).toBeVisible({
      timeout: 15000,
    });
    await page.getByPlaceholder('Enter schedule name').fill('Nightly');
    await page.locator('input[type="datetime-local"]').fill('2026-06-01T12:00');
    await page.locator('button[role="combobox"]').filter({ hasText: 'Select a flow' }).click();
    await page.getByRole('option', { name: /Scheduled Template Default Flow/ }).click();
    await expect(page.getByText('Region', { exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'Create Schedule' }).click();

    // Each firing then applies the flow's own default.
    await expect(page).toHaveURL(/\/schedules\/schedule-template-default$/);
    expect((createScheduleRequest as { params?: object } | null)?.params).toEqual({});
  });

  test('schedule detail shows target device names instead of raw IDs', async ({ page }) => {
    const device = createDevice({
      id: 'device-schedule-detail-router',
      name: 'schedule-detail-router',
      display_name: 'Schedule Detail Router',
      mgmt_host: '192.0.2.51',
    });
    const flow = createFlow({
      id: 'flow-schedule-detail-targets',
      name: 'Scheduled Detail Target Flow',
      definition_json: createFlowDefinitionJson(),
    });
    const schedule = {
      ...createSchedule({
        id: 'a0000000-0000-4000-8000-000000000105',
        name: 'Targeted Detail Schedule',
        flow_id: flow.id,
        flow_name: flow.name,
        schedule_type: 'one_time',
        status: 'active',
        run_at: '2026-06-01T12:00:00Z',
        next_run_at: '2026-06-01T12:00:00Z',
      }),
      related_targets_json: { primary: [device.id] },
      params_json: {},
      updated_at: null,
    };

    await setupApiMocks(page, { devices: [device], flows: [flow], schedules: [schedule] });
    await page.goto(`/schedules/${schedule.id}`);

    await expect(page.getByText('Targeted Detail Schedule')).toBeVisible({ timeout: 15000 });
    await expect(page.getByText('Target Devices', { exact: true })).toBeVisible();
    await expect(page.getByText('Schedule Detail Router')).toBeVisible();
    await expect(page.getByText('device-s...')).not.toBeVisible();
  });

  test('schedule type selector shows one-time and recurring options', async ({ page }) => {
    // Navigate to new schedule form
    await waitForSchedulesPage(page);
    await page.getByRole('button', { name: 'New Schedule' }).click();
    await page.waitForURL('**/schedules/new');

    // Find the schedule type dropdown in the "Schedule Timing" card
    const timingCard = page.locator('div').filter({ hasText: 'Schedule Timing' }).first();
    await timingCard.scrollIntoViewIfNeeded();

    // Click schedule type dropdown
    const scheduleTypeSelect = page.locator('button[role="combobox"]').nth(1); // Second combobox
    await scheduleTypeSelect.click();

    // Should show both types
    await expect(page.getByRole('option', { name: 'One-time' })).toBeVisible();
    await expect(page.getByRole('option', { name: 'Recurring' })).toBeVisible();
  });

  test('shows cadence inputs for recurring schedules', async ({ page }) => {
    // Navigate to new schedule form
    await waitForSchedulesPage(page);
    await page.getByRole('button', { name: 'New Schedule' }).click();
    await page.waitForURL('**/schedules/new');
    // Wait for the form to mount: the schedules list behind the
    // navigation now renders its own [role="combobox"] filter triggers,
    // so positional selectors must not run during the route transition.
    await expect(page.getByText('Schedule Timing')).toBeVisible();

    // Click schedule type dropdown and select Recurring
    const scheduleTypeSelect = page.locator('button[role="combobox"]').nth(1);
    await scheduleTypeSelect.click();
    await page.getByRole('option', { name: 'Recurring' }).click();

    // Should show cadence type selector
    await expect(page.getByText('Cadence type')).toBeVisible();

    // Click cadence dropdown
    const cadenceSelect = page.locator('button[role="combobox"]').nth(2);
    await cadenceSelect.click();

    // Should show interval and cron options
    await expect(page.getByRole('option', { name: 'Interval' })).toBeVisible();
    await expect(page.getByRole('option', { name: 'Cron expression' })).toBeVisible();
  });

  test('shows cron explanation for valid expression', async ({ page }) => {
    // Navigate to new schedule form
    await waitForSchedulesPage(page);
    await page.getByRole('button', { name: 'New Schedule' }).click();
    await page.waitForURL('**/schedules/new');
    // Wait for the form to mount: the schedules list behind the
    // navigation now renders its own [role="combobox"] filter triggers,
    // so positional selectors must not run during the route transition.
    await expect(page.getByText('Schedule Timing')).toBeVisible();

    // Select Recurring schedule type
    const scheduleTypeSelect = page.locator('button[role="combobox"]').nth(1);
    await scheduleTypeSelect.click();
    await page.getByRole('option', { name: 'Recurring' }).click();

    // Select Cron expression cadence type
    const cadenceSelect = page.locator('button[role="combobox"]').nth(2);
    await cadenceSelect.click();
    await page.getByRole('option', { name: 'Cron expression' }).click();

    // Clear and type a cron expression
    const cronInput = page.getByPlaceholder('0 * * * *');
    await cronInput.clear();
    await cronInput.fill('0 9 * * 1-5');

    // Should show human-readable explanation
    await expect(page.getByText(/At 09:00.*Monday through Friday.*UTC/i)).toBeVisible();
  });

  test('shows cron explanation for @daily shortcut', async ({ page }) => {
    // Navigate to new schedule form
    await waitForSchedulesPage(page);
    await page.getByRole('button', { name: 'New Schedule' }).click();
    await page.waitForURL('**/schedules/new');
    // Wait for the form to mount: the schedules list behind the
    // navigation now renders its own [role="combobox"] filter triggers,
    // so positional selectors must not run during the route transition.
    await expect(page.getByText('Schedule Timing')).toBeVisible();

    // Select Recurring schedule type
    const scheduleTypeSelect = page.locator('button[role="combobox"]').nth(1);
    await scheduleTypeSelect.click();
    await page.getByRole('option', { name: 'Recurring' }).click();

    // Select Cron expression cadence type
    const cadenceSelect = page.locator('button[role="combobox"]').nth(2);
    await cadenceSelect.click();
    await page.getByRole('option', { name: 'Cron expression' }).click();

    // Type @daily shortcut
    const cronInput = page.getByPlaceholder('0 * * * *');
    await cronInput.clear();
    await cronInput.fill('@daily');

    // Should show explanation for daily (At 00:00)
    await expect(page.getByText(/At 00:00.*UTC/i)).toBeVisible();
  });

  test('shows error for @reboot shortcut', async ({ page }) => {
    // Navigate to new schedule form
    await waitForSchedulesPage(page);
    await page.getByRole('button', { name: 'New Schedule' }).click();
    await page.waitForURL('**/schedules/new');
    // Wait for the form to mount: the schedules list behind the
    // navigation now renders its own [role="combobox"] filter triggers,
    // so positional selectors must not run during the route transition.
    await expect(page.getByText('Schedule Timing')).toBeVisible();

    // Select Recurring schedule type
    const scheduleTypeSelect = page.locator('button[role="combobox"]').nth(1);
    await scheduleTypeSelect.click();
    await page.getByRole('option', { name: 'Recurring' }).click();

    // Select Cron expression cadence type
    const cadenceSelect = page.locator('button[role="combobox"]').nth(2);
    await cadenceSelect.click();
    await page.getByRole('option', { name: 'Cron expression' }).click();

    // Type @reboot (unsupported)
    const cronInput = page.getByPlaceholder('0 * * * *');
    await cronInput.clear();
    await cronInput.fill('@reboot');

    // Should NOT show explanation banner (valid cron shows info banner)
    await expect(page.locator('.bg-primary\\/10')).not.toBeVisible();
  });

  test('shows error for 6-field cron expression', async ({ page }) => {
    // Navigate to new schedule form
    await waitForSchedulesPage(page);
    await page.getByRole('button', { name: 'New Schedule' }).click();
    await page.waitForURL('**/schedules/new');
    await expect(page.getByRole('heading', { name: 'New Schedule' })).toBeVisible({
      timeout: 15000,
    });

    // Select Recurring schedule type
    const scheduleTypeSelect = page.locator('button[role="combobox"]').nth(1);
    await scheduleTypeSelect.click();
    await page.getByRole('option', { name: 'Recurring' }).click();

    // Select Cron expression cadence type
    const cadenceSelect = page.locator('button[role="combobox"]').nth(2);
    await cadenceSelect.click();
    await page.getByRole('option', { name: 'Cron expression' }).click();

    // Type 6-field expression (with seconds)
    const cronInput = page.getByPlaceholder('0 * * * *');
    await cronInput.clear();
    await cronInput.fill('*/10 * * * * *');

    // Should NOT show explanation banner (indicates invalid)
    await expect(page.locator('.bg-primary\\/10')).not.toBeVisible();
  });

  test('shows error for question mark in cron expression', async ({ page }) => {
    // Navigate to new schedule form
    await waitForSchedulesPage(page);
    await page.getByRole('button', { name: 'New Schedule' }).click();
    await page.waitForURL('**/schedules/new');
    await expect(page.getByRole('heading', { name: 'New Schedule' })).toBeVisible({
      timeout: 15000,
    });

    // Select Recurring schedule type
    const scheduleTypeSelect = page.locator('button[role="combobox"]').nth(1);
    await scheduleTypeSelect.click();
    await page.getByRole('option', { name: 'Recurring' }).click();

    // Select Cron expression cadence type
    const cadenceSelect = page.locator('button[role="combobox"]').nth(2);
    await cadenceSelect.click();
    await page.getByRole('option', { name: 'Cron expression' }).click();

    // Type expression with ? (cronstrue accepts but cronsim does not)
    const cronInput = page.getByPlaceholder('0 * * * *');
    await cronInput.clear();
    await cronInput.fill('0 0 1 * ?');

    // Should NOT show explanation banner (indicates invalid)
    await expect(page.locator('.bg-primary\\/10')).not.toBeVisible();
  });

  test('shows error state when API fails to load schedules', async ({ page }) => {
    // Override the schedules endpoint to return 500 error
    await page.route('**/api/schedules**', async (route) => {
      await route.fulfill({
        status: 500,
        json: { detail: 'Internal server error' },
      });
    });

    // Navigate with a fresh URL to avoid stale query cache and ensure failed request path is hit.
    await page.goto(`/schedules?_cacheBust=${Date.now()}`);

    // Should show error state message (normalized or raw API error text)
    await expect(page.getByText(/failed to load schedules|api error:\s*500/i)).toBeVisible({
      timeout: 15000,
    });
  });
});

test.describe('Rate-limited queries', () => {
  for (const [retryAfter, retried] of [
    ['3', true],
    ['3600', false],
    ['9'.repeat(400), false], // too long for a number
  ] as const) {
    test(`a 429 with Retry-After ${retryAfter.slice(0, 8)} is ${retried ? 'retried after the wait' : 'not retried'}`, async ({
      page,
    }) => {
      await setupApiMocks(page);
      const calls: number[] = [];
      await page.route(/\/api\/schedules(\?.*)?$/, async (route) => {
        if (route.request().url().includes('deleted')) return route.fallback();
        calls.push(Date.now());
        if (calls.length > 1) return route.fallback();
        await route.fulfill({
          status: 429,
          headers: { 'Retry-After': retryAfter },
          json: { detail: 'Rate limit exceeded' },
        });
      });
      await page.goto('/triggers/schedules');

      if (retried) {
        await expect.poll(() => calls.length, { timeout: 15000 }).toBeGreaterThan(1);
        expect(calls[1] - calls[0]).toBeGreaterThanOrEqual(2900);
      } else {
        await expect(page.getByText(/Rate limit exceeded/).first()).toBeVisible({ timeout: 15000 });
        await page.waitForTimeout(2000); // past the usual 1 s backoff
        expect(calls).toHaveLength(1);
      }
    });
  }
});
