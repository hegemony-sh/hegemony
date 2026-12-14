// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { createStoredFile, getAllStoredFiles } from './mocks/factories';

async function waitForFileRepositoriesPage(page: import('@playwright/test').Page) {
  await page.waitForFunction(() => window.location.pathname === '/file-repositories');
  await expect(page.getByRole('heading', { name: 'File Repositories', exact: true })).toBeVisible({
    timeout: 30000,
  });
  await expect(page.getByText('File Repository:')).toBeVisible({
    timeout: 30000,
  });
  await expect(page.getByRole('button', { name: 'Import from URL' })).toBeVisible({
    timeout: 30000,
  });
  await expect(page.getByRole('button', { name: 'Upload' })).toBeVisible({
    timeout: 30000,
  });
}

test.describe('File Repositories Page', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('displays page header and action buttons @smoke', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
  });

  test('shows management shortcut instead of in-page repository tab', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await expect(page.getByRole('button', { name: 'Manage Repositories' })).toBeVisible();
    await expect(page.getByRole('tab')).toHaveCount(0);
  });

  test('displays files in table', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    // Table headers
    await expect(page.getByRole('columnheader', { name: 'Name' })).toBeVisible();
    await expect(page.getByRole('columnheader', { name: 'Size' })).toBeVisible();
    await expect(page.getByRole('columnheader', { name: 'SHA-256' })).toBeVisible();
    await expect(page.getByRole('columnheader', { name: 'Source' })).toBeVisible();
    await expect(page.getByRole('columnheader', { name: 'Created' })).toBeVisible();

    // Data from mocks (matches factories.ts)
    await expect(page.getByText('cat9k_iosxe.17.09.04.SPA.bin')).toBeVisible();
    await expect(page.getByText('1 GB')).toBeVisible();
    await expect(page.getByText('nxos64.10.2.3.M.bin')).toBeVisible();
  });

  test('shows file repository selector dropdown', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    // File repository selector label
    await expect(page.getByText('File Repository:')).toBeVisible();

    // Click to open dropdown - use filter to select file repository combobox (not pagination)
    await page
      .getByRole('combobox')
      .filter({ hasText: /Internal object storage/ })
      .click();
    await expect(page.getByRole('option', { name: /Internal object storage/ })).toBeVisible();
    await expect(page.getByRole('option', { name: /Golden Artifacts.*\(shared\)/ })).toBeVisible();
  });

  test('auto-selects the own-org default over a shared default and hides writes on shared repos @smoke', async ({
    page,
  }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    // Both the own repo and the shared repo carry is_default (per-org flags);
    // the own-org one must win the auto-select.
    const combobox = page.getByRole('combobox').filter({ hasText: /Internal object storage/ });
    await expect(combobox).toContainText('(default)');
    await expect(page.getByRole('button', { name: 'Upload' })).toBeVisible();

    // Switching to the shared repository hides every mutating affordance.
    await combobox.click();
    await page.getByRole('option', { name: /Golden Artifacts/ }).click();
    await expect(page.getByRole('button', { name: 'Upload' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Import from URL' })).toHaveCount(0);
    await expect(page.getByTitle('Create Folder')).toHaveCount(0);
  });

  test('?repo= deep link selects the repository and selection updates the URL', async ({
    page,
  }) => {
    // The linked (shared) repository wins over the own-org default auto-select.
    await page.goto('/file-repositories?repo=repo-shared-golden');
    await page.waitForFunction(() => window.location.pathname === '/file-repositories');
    await expect(page.getByRole('heading', { name: 'File Repositories', exact: true })).toBeVisible(
      { timeout: 30000 },
    );
    const sharedCombobox = page.getByRole('combobox').filter({ hasText: /Golden Artifacts/ });
    await expect(sharedCombobox).toBeVisible({ timeout: 15000 });

    // Selection changes are mirrored back into the URL (shareable links).
    await sharedCombobox.click();
    await page.getByRole('option', { name: /Internal object storage/ }).click();
    await page.waitForFunction(() => window.location.search.includes('repo=repo-default'));
  });

  test('in-app navigation and browser back sync the selection from the URL', async ({ page }) => {
    await page.goto('/file-repositories?repo=repo-shared-golden');
    await page.waitForFunction(() => window.location.pathname === '/file-repositories');
    await expect(page.getByRole('combobox').filter({ hasText: /Golden Artifacts/ })).toBeVisible({
      timeout: 30000,
    });

    // A client-side PUSH to the bare route (sidebar link) while the page stays
    // mounted must reset the selection to the default repository.
    await page.getByRole('link', { name: 'File Repositories' }).click();
    await expect(
      page.getByRole('combobox').filter({ hasText: /Internal object storage/ }),
    ).toBeVisible({
      timeout: 15000,
    });

    // Browser back POPs to the deep link; the selection must follow the URL.
    await page.goBack();
    await expect(page.getByRole('combobox').filter({ hasText: /Golden Artifacts/ })).toBeVisible({
      timeout: 15000,
    });
  });

  test('unknown ?repo= deep link falls back to the own-org default', async ({ page }) => {
    await page.goto('/file-repositories?repo=repo-nonexistent');
    await waitForFileRepositoriesPage(page);

    await expect(
      page.getByRole('combobox').filter({ hasText: /Internal object storage/ }),
    ).toContainText('(default)');
    await page.waitForFunction(() => window.location.search.includes('repo=repo-default'));
  });

  test('can open upload modal', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page.getByRole('button', { name: 'Upload' }).click();

    // Modal content
    const uploadDialog = page.getByRole('dialog', { name: 'Upload File' });
    await expect(uploadDialog).toBeVisible();
    await expect(uploadDialog.getByLabel('File')).toBeVisible();
    await expect(uploadDialog.getByRole('button', { name: 'Cancel' })).toBeVisible();
    // There are two Upload buttons - one in header and one in modal
    await expect(uploadDialog.getByRole('button', { name: 'Upload' })).toBeVisible();
  });

  test('can close upload modal with cancel', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page.getByRole('button', { name: 'Upload' }).click();
    const uploadDialog = page.getByRole('dialog', { name: 'Upload File' });
    await expect(uploadDialog).toBeVisible();

    await uploadDialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(uploadDialog).not.toBeVisible();
  });

  test('can open import from URL modal', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page.getByRole('button', { name: 'Import from URL' }).click();

    // Modal content
    const importDialog = page.getByRole('dialog', { name: 'Import from URL' });
    await expect(importDialog).toBeVisible();
    await expect(importDialog.getByLabel(/^URL/)).toBeVisible();
    await expect(importDialog.getByLabel(/Expected SHA-256/)).toBeVisible();
    await expect(importDialog.getByLabel(/Filename/)).toBeVisible();
  });

  test('can submit import form', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page.getByRole('button', { name: 'Import from URL' }).click();
    const importDialog = page.getByRole('dialog', { name: 'Import from URL' });
    await expect(importDialog).toBeVisible();

    // Fill form using labels
    await importDialog.getByLabel(/^URL/).fill('https://cisco.com/iosxe.bin');
    await importDialog.getByLabel(/Expected SHA-256/).fill('abc123def456');
    await importDialog.getByLabel(/Filename/).fill('test-image.bin');

    // Submit
    await importDialog.getByRole('button', { name: 'Import' }).click();

    // Modal should close after successful import
    await expect(importDialog).not.toBeVisible();
  });

  test('can navigate to repository settings from management shortcut', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page.getByRole('button', { name: 'Manage Repositories' }).click();

    await page.waitForURL('**/settings/file-repositories');
    await expect(
      page.getByRole('heading', { name: 'File Repositories', exact: true }),
    ).toBeVisible();
    await expect(page.getByText(/Repository configuration lives in Settings/)).toBeVisible();
  });

  test('shows action buttons for each file row @smoke', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    // Find first file row (matches factories.ts)
    const fileRow = page.locator('tr').filter({ hasText: 'cat9k_iosxe.17.09.04.SPA.bin' }).first();

    // Should have copy, download, delete buttons (as icons with title attribute)
    await expect(fileRow.getByRole('button', { name: 'Copy File ID' })).toBeVisible();
    await expect(fileRow.getByRole('button', { name: 'Download' })).toBeVisible();
    await expect(fileRow.getByRole('button', { name: 'Delete' })).toBeVisible();
  });

  test('can open delete confirmation dialog', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    // Find first file row and click delete
    const fileRow = page.locator('tr').filter({ hasText: 'cat9k_iosxe.17.09.04.SPA.bin' }).first();
    await fileRow.getByRole('button', { name: 'Delete' }).click();

    // Confirmation dialog should appear (ConfirmDialog uses Dialog)
    // Wait for the second dialog to appear
    await expect(page.locator('[role="dialog"]').last()).toBeVisible();
    await expect(page.getByText('Are you sure you want to delete')).toBeVisible();
  });

  test('can cancel delete operation', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    const fileRow = page.locator('tr').filter({ hasText: 'cat9k_iosxe.17.09.04.SPA.bin' }).first();
    await fileRow.getByRole('button', { name: 'Delete' }).click();

    // ConfirmDialog uses Dialog role
    const confirmDialog = page.getByRole('dialog', { name: /Delete File/ });
    await expect(confirmDialog).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(confirmDialog).toBeHidden();

    // File should still be visible
    const fileRowAfterCancel = page
      .locator('tr')
      .filter({ hasText: 'cat9k_iosxe.17.09.04.SPA.bin' })
      .first();
    await expect(fileRowAfterCancel).toBeVisible();
  });

  test('can confirm delete operation', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    // Target a specific file for deletion
    const fileRow = page.locator('tr').filter({ hasText: 'nxos64.10.2.3.M.bin' }).first();
    await fileRow.locator('button[title="Delete"]').click();

    // Wait for dialog to appear (use last dialog as it mounts in portal)
    const confirmDialog = page.locator('[role="dialog"]').last();
    await expect(confirmDialog).toBeVisible();
    await expect(page.getByText('Are you sure you want to delete')).toBeVisible();

    // Use keyboard to quickly click delete - Tab to Delete button, then Enter
    await page.keyboard.press('Tab');
    await page.keyboard.press('Enter');

    // Dialog should close
    await expect(confirmDialog).toBeHidden();

    // File should be removed from table (or table shows fewer files)
    await expect(page.getByText('nxos64.10.2.3.M.bin')).not.toBeVisible();
  });

  test('displays file source type (upload/import)', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    // Source column should show upload/import values
    const table = page.getByRole('table');
    await expect(table.getByText(/upload/i).first()).toBeVisible();
  });

  test('file repository info remains available through the repository selector', async ({
    page,
  }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page
      .getByRole('combobox')
      .filter({ hasText: /Internal object storage/ })
      .click();
    await expect(page.getByRole('option', { name: /Internal object storage/ })).toBeVisible();
  });

  test('a search can look through the whole repository and opens the folder it found', async ({
    page,
  }) => {
    await setupApiMocks(page, {
      storedFiles: [
        ...getAllStoredFiles(),
        createStoredFile({
          id: 'file-golden',
          filename: 'core-switch.golden.cfg',
          folder_path: 'configs/golden',
          size_bytes: 4800,
        }),
      ],
    });
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    // The folder exists only because a file sits in it, and still shows.
    await expect(page.getByRole('cell', { name: 'configs' })).toBeVisible();

    const search = page.getByRole('searchbox', { name: 'Search file names' });
    await search.fill('golden');
    // This folder (the root) holds no such file.
    await expect(page.getByText(/No files match “golden” in this folder/)).toBeVisible();

    await page.getByRole('combobox', { name: 'Search in' }).click();
    await page.getByRole('option', { name: 'Whole repository' }).click();
    await expect(page.getByText('core-switch.golden.cfg')).toBeVisible();
    await expect(page.getByText('cat9k_iosxe.17.09.04.SPA.bin')).toBeHidden();

    await page.getByRole('button', { name: 'configs/golden' }).click();
    await expect(page).toHaveURL(/folder=configs%2Fgolden/);
    await expect(search).toHaveValue('');
    await expect(page.getByText('core-switch.golden.cfg')).toBeVisible();
  });

  test('a file deleted on its own page is gone from the list on return', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
    await page.getByText('nxos64.10.2.3.M.bin').click();
    await expect(page).toHaveURL(/\/file-repositories\/files\//);
    // The list stays on screen until the detail page has loaded.
    await expect(page.getByRole('heading', { name: 'File', exact: true })).toBeVisible();

    await page.getByRole('button', { name: 'Delete', exact: true }).click();
    await page.getByRole('dialog').getByRole('button', { name: 'Delete', exact: true }).click();

    await expect(page).toHaveURL(/\/file-repositories$/);
    await expect(page.getByText('cat9k_iosxe.17.09.04.SPA.bin')).toBeVisible();
    await expect(page.getByText('nxos64.10.2.3.M.bin')).toBeHidden();
  });

  test('a folder with more files than one page offers to load the rest', async ({ page }) => {
    const many = Array.from({ length: 205 }, (_, index) =>
      createStoredFile({
        id: `bulk-${index}`,
        filename: `backup-${String(index).padStart(3, '0')}.cfg`,
        folder_path: 'configs/backups',
        // Newest first: backup-204 is the newest, backup-000 the oldest.
        created_at: new Date(Date.UTC(2026, 0, 1, 0, index)).toISOString(),
      }),
    );
    await setupApiMocks(page, { storedFiles: many });
    await page.goto('/file-repositories?repo=repo-default&folder=configs%2Fbackups');
    await expect(page.getByText('200 files loaded, more on the server')).toBeVisible({
      timeout: 30000,
    });

    await page.getByRole('button', { name: 'Load more files' }).click();
    await expect(page.getByText('205 files loaded')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Load more files' })).toHaveCount(0);

    // The oldest file came with the second page.
    await page.getByPlaceholder('Filter').first().fill('backup-000');
    await expect(page.getByText('backup-000.cfg')).toBeVisible();
  });

  test('more files cannot be loaded while the list is refreshing', async ({ page }) => {
    const many = Array.from({ length: 205 }, (_, index) =>
      createStoredFile({
        id: `bulk-${index}`,
        filename: `backup-${String(index).padStart(3, '0')}.cfg`,
        folder_path: 'configs/backups',
        created_at: new Date(Date.UTC(2026, 0, 1, 0, index)).toISOString(),
      }),
    );
    await setupApiMocks(page, { storedFiles: many });
    // Once armed, the refresh of the first page waits until released.
    let hold = false;
    let release = () => {};
    const released = new Promise<void>((resolve) => {
      release = resolve;
    });
    await page.route(/\/api\/files\?/, async (route) => {
      const offset = new URL(route.request().url()).searchParams.get('offset') ?? '0';
      if (hold && route.request().method() === 'GET' && offset === '0') await released;
      await route.fallback();
    });
    await page.goto('/file-repositories?repo=repo-default&folder=configs%2Fbackups');
    const loadMore = page.getByRole('button', {
      name: /Load more files|Loading/,
    });
    await expect(loadMore).toBeEnabled({ timeout: 30000 });

    hold = true;
    const row = page.locator('tr').filter({ hasText: 'backup-204.cfg' });
    await row.locator('button[title="Delete"]').click();
    await page.getByRole('dialog').getByRole('button', { name: 'Delete', exact: true }).click();
    // A next page now would cancel the refresh and keep the deleted file.
    await expect(loadMore).toBeDisabled();

    release();
    await expect(loadMore).toBeEnabled();
    await loadMore.click();
    await expect(page.getByText('204 files loaded')).toBeVisible();
    await expect(page.getByText('backup-204.cfg')).toHaveCount(0);
  });

  test('a search with no match inside a folder says so', async ({ page }) => {
    await setupApiMocks(page, {
      storedFiles: [
        createStoredFile({
          id: 'cfg-1',
          filename: 'edge.cfg',
          folder_path: 'configs/golden',
        }),
      ],
    });
    await page.goto('/file-repositories?repo=repo-default&folder=configs%2Fgolden');
    await expect(page.getByText('edge.cfg')).toBeVisible();

    await page.getByRole('searchbox', { name: 'Search file names' }).fill('core');
    await expect(page.getByText(/No files match “core” in this folder/)).toBeVisible();
    // The way up stays.
    await expect(page.getByRole('cell', { name: '..' })).toBeVisible();
  });
});
