// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The user menu shows which Hegemony release the API runs
 * (GET /system/version), and warns when this UI bundle is from another one.
 */

import { expect, test } from './fixtures/base';
import type { Page } from '@playwright/test';
import { E2E_DEV_USER, E2E_UI_VERSION, setupApiMocks } from './mocks/api';

async function openUserMenu(page: Page) {
  await page.goto('/home');
  await page
    .getByRole('button', { name: E2E_DEV_USER.username, exact: true })
    .filter({ visible: true })
    .click();
}

test.describe('Version in the user menu @smoke', () => {
  test('shows the release and build the API runs', async ({ page }) => {
    await setupApiMocks(page);
    await page.route('**/api/system/version', (route) =>
      route.fulfill({
        status: 200,
        json: {
          version: E2E_UI_VERSION,
          commit: '0123456789abcdef0123456789abcdef01234567',
          build_date: '2026-11-18T10:00:00Z',
        },
      }),
    );

    await openUserMenu(page);

    const version = page.getByTestId('hegemony-version');
    await expect(version).toContainText(`Hegemony v${E2E_UI_VERSION}`);
    await expect(version).toContainText('Build 0123456789ab');
    await expect(page.getByRole('menuitem', { name: 'Reload page' })).toHaveCount(0);
  });

  test('warns when the page is from another release', async ({ page }) => {
    await setupApiMocks(page);
    await page.route('**/api/system/version', (route) =>
      route.fulfill({
        status: 200,
        json: { version: '999.0.0', commit: 'unknown', build_date: 'unknown' },
      }),
    );

    await openUserMenu(page);

    await expect(page.getByTestId('hegemony-version')).toContainText('Hegemony v999.0.0');
    await expect(page.getByText(`This page is from v${E2E_UI_VERSION}`)).toBeVisible();
    await expect(page.getByRole('menuitem', { name: 'Reload page' })).toBeVisible();
  });
});
