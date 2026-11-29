// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks, type MockApiOptions } from './mocks/api';
import { createRegistryCredential } from './mocks/factories';

const LIST_PATH = '/settings/registry-credentials';

/** Fresh fixture set per test — factory singletons are shared per worker. */
function credentialsFixture() {
  return [
    createRegistryCredential({
      id: 'cred-ghcr',
      host: 'ghcr.io',
      username: 'robot',
      description: 'CI robot account',
    }),
    createRegistryCredential({
      id: 'cred-hub',
      host: 'docker.io',
      username: 'acme-ci',
      password_ref: "{{ secret('vault://orgs/default/secrets/hub/token') }}",
      last_connected_at: '2026-02-01T09:00:00Z',
    }),
    createRegistryCredential({
      id: 'cred-shared-quay',
      host: 'quay.io',
      username: 'shared-robot',
      password_ref: null,
      password_ref_set: true,
      shared: true,
    }),
  ];
}

async function openList(page: Page, options: MockApiOptions = {}) {
  await setupApiMocks(page, { registryCredentials: credentialsFixture(), ...options });
  await page.goto(LIST_PATH);
  await page.waitForURL(`**${LIST_PATH}`);
  await expect(
    page.getByRole('heading', { name: 'Registry Credentials', exact: true }),
  ).toBeVisible({ timeout: 15000 });
}

/** The "Last tested OK" value on the detail page ("-" until a test succeeds). */
function lastTested(page: Page) {
  return page.getByText('Last tested OK', { exact: true }).locator('xpath=following-sibling::p[1]');
}

async function openDetail(page: Page, host: string, id: string) {
  await page.getByRole('table').getByText(host, { exact: true }).click();
  await page.waitForURL(`**${LIST_PATH}/${id}`);
  // Lazy route transitions briefly keep the list mounted; wait for it to
  // unmount so text assertions cannot double-match.
  await expect(page.getByRole('table')).toHaveCount(0);
}

test.describe('Registry credential settings pages @smoke', () => {
  test('the Settings tile leads to the list, which opens the routed detail page', async ({
    page,
  }) => {
    await setupApiMocks(page, { registryCredentials: credentialsFixture() });
    await page.goto('/settings');
    await page.waitForURL('**/settings');
    await page
      .getByRole('main')
      .getByRole('link', { name: /^Registry Credentials\b/ })
      .click();
    await page.waitForURL(`**${LIST_PATH}`);
    await expect(
      page.getByRole('heading', { name: 'Registry Credentials', exact: true }),
    ).toBeVisible();

    await openDetail(page, 'ghcr.io', 'cred-ghcr');
    await expect(page.getByText('Login Details')).toBeVisible();
    await expect(page.getByText('robot', { exact: true })).toBeVisible();
    await expect(
      page.getByText("{{ secret('vault://orgs/default/secrets/ghcr/token') }}"),
    ).toBeVisible();
    await expect(page.getByText('CI robot account')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Test login' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Edit', exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Delete', exact: true })).toBeVisible();
  });

  test('a successful login test shows a banner and stamps the last tested time', async ({
    page,
  }) => {
    await openList(page);
    await openDetail(page, 'ghcr.io', 'cred-ghcr');

    await expect(lastTested(page)).toHaveText('-');
    await page.getByRole('button', { name: 'Test login' }).click();
    await expect(page.getByText('Login to ghcr.io succeeded.')).toBeVisible();
    await expect(lastTested(page)).not.toHaveText('-');
  });

  test('a rejected login reports the registry error without a value', async ({ page }) => {
    await openList(page, {
      registryCredentialTestResult: {
        ok: false,
        host: 'ghcr.io',
        message: 'ghcr.io rejected the login (HTTP 401)',
        error_kind: 'auth',
      },
    });
    await openDetail(page, 'ghcr.io', 'cred-ghcr');

    await page.getByRole('button', { name: 'Test login' }).click();
    await expect(page.getByText('ghcr.io rejected the login (HTTP 401)')).toBeVisible();
  });

  test('create round-trips to the detail page and refuses a duplicate host', async ({ page }) => {
    await openList(page);

    await page.getByRole('button', { name: 'Add Credential' }).click();
    await page.waitForURL(`**${LIST_PATH}/new`);

    await page.getByLabel(/^Registry host/).fill('Registry.Example.com:5000');
    await page.getByLabel(/^Username/).fill('deploy');
    await page
      .getByLabel('Password reference')
      .fill("{{ secret('vault://orgs/default/secrets/registry/deploy') }}");
    await page.getByLabel('Description').fill('Internal images');
    await page.getByRole('button', { name: 'Create Credential' }).click();
    await page.waitForURL(/\/settings\/registry-credentials\/registry-credential-\d+$/);
    await expect(page.getByRole('button', { name: 'Create Credential' })).toHaveCount(0);

    // The API normalizes the host; the detail page shows the stored form.
    await expect(
      page.getByText('Registry host', { exact: true }).locator('xpath=following-sibling::p[1]'),
    ).toHaveText('registry.example.com:5000');
    await expect(page.getByText('deploy', { exact: true })).toBeVisible();
    await expect(page.getByText('Internal images')).toBeVisible();

    // A second login for a host that already has one is refused by the API.
    await page.goto(`${LIST_PATH}/new`);
    await page.getByLabel(/^Registry host/).fill('ghcr.io');
    await page.getByLabel(/^Username/).fill('other');
    await page
      .getByLabel('Password reference')
      .fill("{{ secret('vault://orgs/default/secrets/ghcr/other') }}");
    await page.getByRole('button', { name: 'Create Credential' }).click();
    await expect(page.getByText('A credential for ghcr.io already exists')).toBeVisible();
    await expect(page).toHaveURL(/\/settings\/registry-credentials\/new$/);
  });

  test('edit prefills the saved login and a changed username clears the tested marker', async ({
    page,
  }) => {
    await openList(page);
    await openDetail(page, 'docker.io', 'cred-hub');
    await expect(lastTested(page)).not.toHaveText('-');

    await page.getByRole('button', { name: 'Edit', exact: true }).click();
    await page.waitForURL(`**${LIST_PATH}/cred-hub/edit`);
    await expect(page.getByLabel(/^Registry host/)).toHaveValue('docker.io');
    await expect(page.getByLabel(/^Username/)).toHaveValue('acme-ci');
    await expect(page.getByLabel('Password reference')).toHaveValue(
      "{{ secret('vault://orgs/default/secrets/hub/token') }}",
    );

    await page.getByLabel(/^Username/).fill('acme-release');
    await page.getByRole('button', { name: 'Save Changes' }).click();
    await page.waitForURL(`**${LIST_PATH}/cred-hub`);
    await expect(page.getByText('acme-release', { exact: true })).toBeVisible();
    await expect(lastTested(page)).toHaveText('-');
  });

  test('a shared credential is read-only, hides its reference and cannot be probed', async ({
    page,
  }) => {
    await openList(page);
    await expect(page.getByTitle(/Belongs to the shared organization/)).toBeVisible();

    await openDetail(page, 'quay.io', 'cred-shared-quay');
    await expect(page.getByText('Set (hidden for shared-organization credentials)')).toBeVisible();
    await expect(page.getByText(/Steps in this organization do not use it/)).toBeVisible();
    await expect(page.getByRole('button', { name: 'Edit', exact: true })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Test login' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Delete', exact: true })).toHaveCount(0);
  });

  test('delete asks for confirmation and returns to a list without the row', async ({ page }) => {
    await openList(page);
    await openDetail(page, 'ghcr.io', 'cred-ghcr');

    await page.getByRole('button', { name: 'Delete', exact: true }).click();
    await expect(page.getByRole('dialog')).toContainText('Delete the login for "ghcr.io"?');
    await page.getByRole('dialog').getByRole('button', { name: 'Delete' }).click();

    await page.waitForURL(`**${LIST_PATH}`);
    await expect(page.getByRole('table')).toBeVisible();
    await expect(page.getByRole('table').getByText('ghcr.io', { exact: true })).toHaveCount(0);
    await expect(page.getByRole('table').getByText('docker.io', { exact: true })).toBeVisible();
  });
});
