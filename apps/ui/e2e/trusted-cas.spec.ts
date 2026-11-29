// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks, type MockApiOptions } from './mocks/api';
import { createTrustedCa } from './mocks/factories';

const PAGE_PATH = '/settings/trusted-cas';
const PEM = '-----BEGIN CERTIFICATE-----\nMIIBnew\n-----END CERTIFICATE-----\n';

/** Fresh fixture set per test — factory singletons are shared per worker. */
function casFixture() {
  return [
    createTrustedCa({ id: 'ca-lab', name: 'Lab PKI root' }),
    createTrustedCa({
      id: 'ca-old',
      name: 'Retired root',
      subject: 'CN=Retired Root,O=Acme',
      fingerprint_sha256: 'ab'.repeat(32),
      not_after: '2020-01-01T00:00:00Z',
    }),
  ];
}

async function openPage(page: Page, options: MockApiOptions = {}) {
  await setupApiMocks(page, { trustedCas: casFixture(), ...options });
  await page.goto(PAGE_PATH);
  await page.waitForURL(`**${PAGE_PATH}`);
  await expect(page.getByRole('heading', { name: 'Trusted CAs', exact: true })).toBeVisible({
    timeout: 15000,
  });
}

test.describe('Trusted CAs settings page @smoke', () => {
  test('the Settings tile leads to the list of the organization’s CAs', async ({ page }) => {
    await setupApiMocks(page, { trustedCas: casFixture() });
    await page.goto('/settings');
    await page.waitForURL('**/settings');
    await page
      .getByRole('main')
      .getByRole('link', { name: /^Trusted CAs\b/ })
      .click();
    await page.waitForURL(`**${PAGE_PATH}`);

    const table = page.getByRole('table');
    const lab = table.getByRole('row', { name: /Lab PKI root/ });
    await expect(lab).toContainText('CN=Lab Root CA,O=Lab');
    // The fingerprint reads as OpenSSL prints it.
    await expect(lab).toContainText('01:23:45:67:89:AB:CD:EF:01:23');
    await expect(lab.getByText('Expired')).toHaveCount(0);
    await expect(
      table.getByRole('row', { name: /Retired root/ }).getByText('Expired'),
    ).toBeVisible();
  });

  test('an admin adds a CA and sees it listed', async ({ page }) => {
    await openPage(page, { trustedCas: [] });
    await expect(page.getByText('No trusted CAs')).toBeVisible();

    await page.getByRole('button', { name: 'Add CA' }).click();
    const dialog = page.getByRole('dialog', { name: 'Add Trusted CA' });
    await dialog.getByLabel('Name').fill('Demo lab CA');
    await dialog.getByLabel('Certificate (PEM)').fill(PEM);
    await dialog.getByRole('button', { name: 'Add CA' }).click();

    await expect(dialog).toHaveCount(0);
    await expect(page.getByText('Demo lab CA is trusted')).toBeVisible();
    await expect(page.getByRole('table').getByText('Demo lab CA', { exact: true })).toBeVisible();
  });

  test('the API’s refusal is shown in the dialog', async ({ page }) => {
    await openPage(page);
    await page.getByRole('button', { name: 'Add CA' }).click();
    const dialog = page.getByRole('dialog', { name: 'Add Trusted CA' });

    await dialog.getByLabel('Name').fill('Not a cert');
    await dialog.getByLabel('Certificate (PEM)').fill('hello');
    await dialog.getByRole('button', { name: 'Add CA' }).click();
    await expect(dialog.getByRole('alert')).toContainText('valid PEM-encoded certificate');

    // The mock gives every added PEM the retired root's fingerprint: a duplicate.
    await dialog.getByLabel('Certificate (PEM)').fill(PEM);
    await dialog.getByRole('button', { name: 'Add CA' }).click();
    await expect(dialog.getByRole('alert')).toContainText("trusted already as 'Retired root'");
  });

  test('a CA is renamed and deleted', async ({ page }) => {
    await openPage(page);
    await page.getByRole('button', { name: 'Rename Lab PKI root' }).click();
    const rename = page.getByRole('dialog', { name: 'Rename Trusted CA' });
    await rename.getByLabel('Name').fill('Lab issuing root');
    await rename.getByRole('button', { name: 'Save' }).click();
    await expect(page.getByRole('table').getByText('Lab issuing root')).toBeVisible();

    await page.getByRole('button', { name: 'Delete Retired root' }).click();
    await page.getByRole('dialog').getByRole('button', { name: 'Delete' }).click();
    await expect(page.getByText('Retired root is no longer trusted')).toBeVisible();
    await expect(page.getByRole('table').getByText('Retired root')).toHaveCount(0);
  });

  test('a viewer sees the list without the buttons that change it', async ({ page }) => {
    await setupApiMocks(page, { trustedCas: casFixture() });
    await page.route('**/api/auth/capabilities', async (route) => {
      const denied = (method: string, path: string) => ({
        method,
        path,
        policy: 'admin',
        allowed: false,
        scope: 'org',
      });
      await route.fulfill({
        status: 200,
        json: {
          items: [
            denied('POST', '/trusted-cas'),
            denied('PATCH', '/trusted-cas/{ca_id}'),
            denied('DELETE', '/trusted-cas/{ca_id}'),
          ],
        },
      });
    });
    await page.goto(PAGE_PATH);
    await expect(page.getByRole('table').getByText('Lab PKI root')).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('button', { name: 'Add CA' })).toBeDisabled();
    await expect(page.getByRole('button', { name: 'Delete Lab PKI root' })).toBeDisabled();
  });
});
