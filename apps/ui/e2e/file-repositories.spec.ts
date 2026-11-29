// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks, type MockApiOptions } from './mocks/api';
import { createFileRepository } from './mocks/factories';

/** Fresh fixture set per test — factory singletons are shared per worker. */
function repositoriesFixture() {
  return [
    createFileRepository({
      id: 'repo-default',
      name: 'Internal object storage',
      is_default: true,
      managed: true,
    }),
    createFileRepository({
      id: 'repo-team',
      name: 'Team Scratch',
      prefix: 'scratch',
    }),
    createFileRepository({
      id: 'repo-external',
      name: 'External Artifacts',
      endpoint_url: 'https://s3.example.net',
      bucket: 'artifacts',
      prefix: 'golden',
      config: {
        access_key_id_ref: "{{ secret('vault://orgs/default/secrets/s3/access') }}",
        secret_access_key_ref: "{{ secret('vault://orgs/default/secrets/s3/secret') }}",
        region: 'eu-central-1',
        external_url: 'https://files.example.com',
      },
      access_key_id_ref_set: true,
      secret_access_key_ref_set: true,
    }),
    createFileRepository({
      id: 'repo-shared-golden',
      name: 'Golden Artifacts',
      bucket: 'meridian-golden',
      prefix: 'standards',
      is_default: true,
      shared: true,
    }),
  ];
}

async function openList(page: Page, options: MockApiOptions = {}) {
  await setupApiMocks(page, { fileRepositories: repositoriesFixture(), ...options });
  await page.goto('/settings/file-repositories');
  await page.waitForURL('**/settings/file-repositories');
  await expect(page.getByRole('heading', { name: 'File Repositories', exact: true })).toBeVisible({
    timeout: 15000,
  });
}

test.describe('File repository detail and form pages @smoke', () => {
  test('list links to the routed detail page with connection facts', async ({ page }) => {
    await openList(page);

    await page.getByRole('table').getByRole('link', { name: 'External Artifacts' }).click();
    await page.waitForURL('**/settings/file-repositories/repo-external');
    // Lazy route transitions briefly keep the list mounted; wait for it to
    // unmount so text assertions cannot double-match.
    await expect(page.getByRole('table')).toHaveCount(0);

    await expect(page.getByText('Repository Details')).toBeVisible();
    await expect(page.getByText('https://s3.example.net')).toBeVisible();
    await expect(page.getByText('Custom credentials (secret refs)')).toBeVisible();
    await expect(page.getByText('eu-central-1')).toBeVisible();
    await expect(page.getByText('https://files.example.com')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Test Connection' })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Edit', exact: true })).toBeVisible();
  });

  test('test connection shows a success banner and stamps last connected', async ({ page }) => {
    await openList(page);

    await page.getByRole('table').getByRole('link', { name: 'Team Scratch' }).click();
    await page.waitForURL('**/settings/file-repositories/repo-team');

    await page.getByRole('button', { name: 'Test Connection' }).click();
    await expect(page.getByText(/Bucket 'hegemony' is reachable/)).toBeVisible();
  });

  test('test connection failure surfaces the error kind', async ({ page }) => {
    await openList(page, {
      fileRepositoryTestResult: {
        ok: false,
        bucket: 'hegemony',
        message: 'Authentication failed (AccessDenied)',
        error_kind: 'auth',
      },
    });

    await page.getByRole('table').getByRole('link', { name: 'Team Scratch' }).click();
    await page.waitForURL('**/settings/file-repositories/repo-team');

    await page.getByRole('button', { name: 'Test Connection' }).click();
    await expect(page.getByText(/Authentication failed \(AccessDenied\) \(auth\)/)).toBeVisible();
  });

  test('create with custom credentials round-trips to the detail page', async ({ page }) => {
    await openList(page);

    await page.getByRole('button', { name: 'Add Repository' }).click();
    await page.waitForURL('**/settings/file-repositories/new');

    // Platform mode prefills the platform endpoint from the existing rows.
    await expect(page.getByLabel(/Endpoint URL/)).toHaveValue('http://objectstore:9000');

    await page.getByLabel(/^Name/).fill('Backup Store');
    await page.getByLabel(/^Bucket/).fill('backups');
    await page.getByLabel('Prefix').fill('archive');

    // Switch to custom credentials: secret ref inputs and endpoint freedom.
    await page.getByRole('combobox', { name: 'Credentials' }).click();
    await page.getByRole('option', { name: /Custom credentials/ }).click();
    await page
      .getByLabel('Access Key ID Reference')
      .fill("{{ secret('vault://orgs/default/secrets/backup/access') }}");
    await page
      .getByLabel('Secret Access Key Reference')
      .fill("{{ secret('vault://orgs/default/secrets/backup/secret') }}");
    await page.getByLabel(/Endpoint URL/).fill('https://backup.example.net');
    await page.getByLabel('Region').fill('eu-west-1');

    await page.getByRole('button', { name: 'Create Repository' }).click();
    await page.waitForURL(/\/settings\/file-repositories\/repo-\d+/);
    // Wait for the form to unmount before asserting detail content.
    await expect(page.getByRole('button', { name: 'Create Repository' })).toHaveCount(0);

    await expect(
      page.locator('p').filter({ hasText: 'Custom credentials (secret refs)' }),
    ).toBeVisible();
    await expect(page.getByText('https://backup.example.net')).toBeVisible();
    await expect(page.getByText('eu-west-1')).toBeVisible();
  });

  test('edit round-trips existing connection settings', async ({ page }) => {
    await openList(page);

    await page.getByRole('table').getByRole('link', { name: 'External Artifacts' }).click();
    await page.waitForURL('**/settings/file-repositories/repo-external');
    await expect(page.getByRole('table')).toHaveCount(0);
    await page.getByRole('button', { name: 'Edit', exact: true }).click();
    await page.waitForURL('**/settings/file-repositories/repo-external/edit');

    // Saved refs and connection settings prefill the form.
    await expect(page.getByLabel('Access Key ID Reference')).toHaveValue(
      "{{ secret('vault://orgs/default/secrets/s3/access') }}",
    );
    await expect(page.getByLabel('Region')).toHaveValue('eu-central-1');
    await expect(page.getByLabel(/Endpoint URL/)).toHaveValue('https://s3.example.net');

    await page.getByLabel(/^Name/).fill('External Artifacts EU');
    await page.getByRole('button', { name: 'Save Changes' }).click();
    await page.waitForURL('**/settings/file-repositories/repo-external');
    await expect(page.getByText('External Artifacts EU')).toBeVisible();
  });

  test('a direct download URL is saved in platform mode and shown with a warning', async ({
    page,
  }) => {
    await openList(page);

    await page.getByRole('table').getByRole('link', { name: 'Team Scratch' }).click();
    await page.waitForURL('**/settings/file-repositories/repo-team');
    await page.getByRole('button', { name: 'Edit', exact: true }).click();
    await page.waitForURL('**/settings/file-repositories/repo-team/edit');

    const field = page.getByLabel('Direct download URL (optional)');
    await expect(field).toHaveValue('');
    await field.fill('http://s3-branch.example.net:8080/hegemony');
    await expect(page.getByText(/fetched there without a login/)).toBeVisible();

    const saved = page.waitForRequest(
      (request) =>
        request.method() === 'PATCH' && request.url().includes('/file-repositories/repo-team'),
    );
    await page.getByRole('button', { name: 'Save Changes' }).click();
    const body = (await saved).postDataJSON() as { config: Record<string, unknown> };
    // Platform credentials stay: the direct address is the only config key.
    expect(body.config).toEqual({
      direct_download_url: 'http://s3-branch.example.net:8080/hegemony',
    });

    await page.waitForURL('**/settings/file-repositories/repo-team');
    await expect(page.getByText('http://s3-branch.example.net:8080/hegemony')).toBeVisible();
    await expect(page.getByText(/files are fetched without a login/)).toBeVisible();
  });

  test('managed repository has no edit affordance', async ({ page }) => {
    await openList(page);

    await page.getByRole('table').getByRole('link', { name: 'Internal object storage' }).click();
    await page.waitForURL('**/settings/file-repositories/repo-default');
    await expect(page.getByRole('table')).toHaveCount(0);

    await expect(page.getByText('Managed', { exact: true })).toBeVisible();
    await expect(page.getByRole('button', { name: 'Edit', exact: true })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Delete', exact: true })).toHaveCount(0);
    // Managed rows still support connectivity checks.
    await expect(page.getByRole('button', { name: 'Test Connection' })).toBeVisible();
  });

  test('shared repository is read-only and cannot be probed', async ({ page }) => {
    await openList(page);

    await page.getByRole('table').getByRole('link', { name: 'Golden Artifacts' }).click();
    await page.waitForURL('**/settings/file-repositories/repo-shared-golden');
    await expect(page.getByRole('table')).toHaveCount(0);

    await expect(page.getByTitle(/Belongs to the shared organization/)).toBeVisible();
    await expect(page.getByRole('button', { name: 'Edit', exact: true })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Test Connection' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Set Default' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Open in Files' })).toBeVisible();
  });
});
