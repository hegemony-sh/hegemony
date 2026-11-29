// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Merged "Triggers" navigation destination: /triggers hosts the existing
 * Schedules and Webhooks list pages as URL-addressed tabs, the old list
 * routes redirect into it, and detail routes keep the sidebar entry active.
 */
import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { createWebhookEndpoint } from './mocks/factories';

test.describe('Triggers Page', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page, {
      webhooks: [
        createWebhookEndpoint({
          id: 'webhook-1',
          name: 'Deploy Hook',
          flow_id: 'flow-1',
          flow_name: 'Pre-Change Checks',
        }),
      ],
    });
  });

  test('/triggers redirects to the schedules tab', async ({ page }) => {
    await page.goto('/triggers');

    await expect(page).toHaveURL(/\/triggers\/schedules$/);
    await expect(page.getByRole('heading', { name: 'Triggers', exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('tab', { name: 'Schedules', exact: true })).toHaveAttribute(
      'aria-selected',
      'true',
    );
    // The schedules list content renders inside the tab.
    await expect(page.getByText('Daily Health Checks')).toBeVisible({ timeout: 15000 });
  });

  test('tab clicks switch between schedules and webhooks URLs', async ({ page }) => {
    await page.goto('/triggers/schedules');
    await expect(page.getByRole('heading', { name: 'Triggers', exact: true })).toBeVisible({
      timeout: 15000,
    });

    await page.getByRole('tab', { name: 'Webhooks', exact: true }).click();
    await expect(page).toHaveURL(/\/triggers\/webhooks$/);
    await expect(page.getByRole('tab', { name: 'Webhooks', exact: true })).toHaveAttribute(
      'aria-selected',
      'true',
    );
    // The webhooks list content (with its own inner tabs) renders here.
    await expect(page.getByText('Deploy Hook')).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole('tab', { name: /Active/ })).toBeVisible();

    await page.getByRole('tab', { name: 'Schedules', exact: true }).click();
    await expect(page).toHaveURL(/\/triggers\/schedules$/);
    await expect(page.getByRole('tab', { name: 'Schedules', exact: true })).toHaveAttribute(
      'aria-selected',
      'true',
    );
    await expect(page.getByText('Daily Health Checks')).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole('tab', { name: /Upcoming/ })).toBeVisible();
  });

  test('old list URLs redirect into the Triggers page', async ({ page }) => {
    await page.goto('/schedules');
    await expect(page).toHaveURL(/\/triggers\/schedules$/);
    await expect(page.getByRole('heading', { name: 'Triggers', exact: true })).toBeVisible({
      timeout: 15000,
    });

    await page.goto('/webhooks');
    await expect(page).toHaveURL(/\/triggers\/webhooks$/);
    await expect(page.getByRole('heading', { name: 'Triggers', exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('tab', { name: 'Webhooks', exact: true })).toHaveAttribute(
      'aria-selected',
      'true',
    );
  });

  test('New Schedule button still navigates to the schedule form', async ({ page }) => {
    await page.goto('/triggers/schedules');
    await expect(page.getByRole('button', { name: 'New Schedule' })).toBeVisible({
      timeout: 15000,
    });

    await page.getByRole('button', { name: 'New Schedule' }).click();

    await page.waitForURL('**/schedules/new');
    await expect(page.getByRole('heading', { name: 'New Schedule' })).toBeVisible({
      timeout: 15000,
    });
  });

  test('+ Add Webhook button still navigates to the webhook form', async ({ page }) => {
    await page.goto('/triggers/webhooks');
    await expect(page.getByRole('button', { name: '+ Add Webhook' })).toBeVisible({
      timeout: 15000,
    });

    await page.getByRole('button', { name: '+ Add Webhook' }).click();

    await page.waitForURL('**/webhooks/new');
    await expect(page.getByRole('heading', { name: /webhook/i })).toBeVisible({ timeout: 15000 });
  });

  test('a failed webhook list shows the error and no stale rows', async ({ page }) => {
    // Registered after setupApiMocks so it wins: Playwright checks newest-first.
    await page.route(/\/api\/webhooks(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({ status: 503, json: { detail: 'Webhook store unavailable' } });
    });

    await page.goto('/triggers/webhooks');

    await expect(page.getByText(/Webhook store unavailable|Failed to load webhooks/)).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('cell', { name: 'Deploy Hook' })).toHaveCount(0);
  });

  test('a failed schedule list shows the error and no stale rows', async ({ page }) => {
    await page.route(/\/api\/schedules(\?.*)?$/, async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({ status: 503, json: { detail: 'Schedule store unavailable' } });
    });

    await page.goto('/triggers/schedules');

    await expect(page.getByText(/Schedule store unavailable|Failed to load schedules/)).toBeVisible(
      {
        timeout: 15000,
      },
    );
    await expect(page.getByRole('cell', { name: 'Daily Health Checks' })).toHaveCount(0);
  });

  test('sidebar Triggers entry stays highlighted on a schedule detail page', async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto('/schedules/a0000000-0000-4000-8000-000000000001');

    await expect(page.getByText('Daily Health Checks').first()).toBeVisible({ timeout: 15000 });

    // Active nav entries are marked with the accent background classes.
    const triggersLink = page.locator('aside nav a[href="/triggers"]');
    await expect(triggersLink).toBeVisible();
    await expect(triggersLink).toHaveClass(/bg-accent/);
    await expect(page.locator('aside nav a[href="/flows"]')).not.toHaveClass(/bg-accent/);
  });
});
