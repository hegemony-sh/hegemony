// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { writeFile } from 'node:fs/promises';

import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import {
  createFileRepository,
  createStoredFile,
  getAllFileRepositories,
  getAllStoredFiles,
} from './mocks/factories';

/** Whether *req* starts a resumable upload (tus creation). */
function isUploadStart(req: import('@playwright/test').Request): boolean {
  return req.method() === 'POST' && /\/api\/file-repositories\/[^/]+\/uploads$/.test(req.url());
}

/** The fields a resumable upload was started with (its Upload-Metadata). */
function uploadMetadata(req: import('@playwright/test').Request): Record<string, string> {
  const metadata: Record<string, string> = {};
  for (const pair of (req.headers()['upload-metadata'] ?? '').split(',')) {
    const [key, value = ''] = pair.trim().split(' ');
    if (key) metadata[key] = Buffer.from(value, 'base64').toString('utf-8');
  }
  return metadata;
}

const UPLOAD_START = '**/api/file-repositories/*/uploads';

async function waitForFileRepositoriesPage(page: import('@playwright/test').Page) {
  await page.waitForFunction(() => window.location.pathname === '/file-repositories');
  await expect(page.getByRole('heading', { name: 'File Repositories', exact: true })).toBeVisible({
    timeout: 30000,
  });
  await expect(page.getByRole('combobox', { name: 'File repository' })).toBeVisible({
    timeout: 30000,
  });
  await expect(page.getByRole('button', { name: 'Import from URL' })).toBeVisible({
    timeout: 30000,
  });
  await expect(page.getByRole('button', { name: 'Upload' })).toBeVisible({ timeout: 30000 });
}

/** A file as the browser hands it to a drop; *path* keeps a dropped folder's structure. */
interface DropFile {
  name: string;
  content: string;
  path?: string;
}

/** Drop files from the computer onto *target*, as the browser does. */
async function dropFromComputer(target: import('@playwright/test').Locator, files: DropFile[]) {
  await target.evaluate((element, dropped) => {
    const dataTransfer = new DataTransfer();
    for (const { name, content, path } of dropped) {
      const file = new File([content], name, { type: 'application/octet-stream' });
      if (path) Object.defineProperty(file, 'webkitRelativePath', { value: path });
      dataTransfer.items.add(file);
    }
    for (const type of ['dragenter', 'dragover', 'drop']) {
      element.dispatchEvent(new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer }));
    }
  }, files);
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
    await expect(page.getByRole('columnheader', { name: 'Tags' })).toBeVisible();
    await expect(page.getByRole('columnheader', { name: 'Created' })).toBeVisible();
    // The hash and the source are on the file's own page, not in the list.
    await expect(page.getByRole('columnheader', { name: 'SHA-256' })).toHaveCount(0);
    await expect(page.getByRole('columnheader', { name: 'Source' })).toHaveCount(0);

    // Data from mocks (matches factories.ts)
    await expect(page.getByText('cat9k_iosxe.17.09.04.SPA.bin')).toBeVisible();
    await expect(page.getByText('1 GB')).toBeVisible();
    await expect(page.getByText('nxos64.10.2.3.M.bin')).toBeVisible();
  });

  test('shows file repository selector dropdown', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    // The repository selector sits in the page header.
    await expect(page.getByRole('combobox', { name: 'File repository' })).toBeVisible();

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
    await expect(page.getByRole('button', { name: 'New folder' })).toHaveCount(0);
  });

  test('a shared repository offers only reading actions on its files', async ({ page }) => {
    await setupApiMocks(page, {
      storedFiles: [
        createStoredFile({
          id: 'golden-1',
          filename: 'golden.bin',
          file_repository_id: 'repo-shared-golden',
        }),
      ],
    });
    await page.goto('/file-repositories?repo=repo-shared-golden');
    const row = page.locator('tr').filter({ hasText: 'golden.bin' });
    await expect(row).toBeVisible({ timeout: 30000 });

    // No ticking or dragging files to change them, and only reading actions in the row menu.
    await expect(page.getByRole('checkbox')).toHaveCount(0);
    await expect(row).not.toHaveAttribute('draggable', 'true');
    await row.getByRole('button', { name: 'Open menu' }).click();
    await expect(page.getByRole('menuitem')).toHaveText([
      'Details',
      'Download',
      'Copy file reference',
      'Copy file ID',
    ]);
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
    const uploadDialog = page.getByRole('dialog', { name: 'Upload files' });
    await expect(uploadDialog).toBeVisible();
    await expect(uploadDialog.getByLabel('Files')).toBeVisible();
    await expect(uploadDialog.getByRole('button', { name: 'Cancel' })).toBeVisible();
    // There are two Upload buttons - one in header and one in modal
    await expect(uploadDialog.getByRole('button', { name: 'Upload' })).toBeVisible();
  });

  test('can close upload modal with cancel', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page.getByRole('button', { name: 'Upload' }).click();
    const uploadDialog = page.getByRole('dialog', { name: 'Upload files' });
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

  test('a file row menu offers the file actions @smoke', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    const fileRow = page.locator('tr').filter({ hasText: 'cat9k_iosxe.17.09.04.SPA.bin' }).first();
    await fileRow.getByRole('button', { name: 'Open menu' }).click();
    await expect(page.getByRole('menuitem')).toHaveText([
      'Details',
      'Download',
      'Copy file reference',
      'Copy file ID',
      'Rename…',
      'Edit tags…',
      'Move…',
      'Delete',
    ]);
  });

  test('Details in the row menu opens the file page', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page
      .locator('tr')
      .filter({ hasText: 'nxos64.10.2.3.M.bin' })
      .getByRole('button', { name: 'Open menu' })
      .click();
    await page.getByRole('menuitem', { name: 'Details' }).click();
    await expect(page).toHaveURL(/\/file-repositories\/files\/file-3$/);
  });

  test('right-clicking a file row opens the same menu', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page
      .getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true })
      .click({ button: 'right' });
    await expect(page.getByRole('menuitem', { name: 'Move…' })).toBeVisible();
    await page.getByRole('menuitem', { name: 'Delete' }).click();
    await expect(page.getByRole('dialog', { name: 'Delete file' })).toContainText(
      'Delete nxos64.10.2.3.M.bin?',
    );
  });

  test('copying a file reference says so', async ({ page, context }) => {
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    const fileRow = page.locator('tr').filter({ hasText: 'nxos64.10.2.3.M.bin' });
    await fileRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Copy file reference' }).click();
    await expect(page.getByText('File reference copied')).toBeVisible();
    // The JSON form a flow field takes.
    expect(JSON.parse(await page.evaluate(() => navigator.clipboard.readText()))).toEqual({
      repository: 'Internal object storage',
      path: 'nxos64.10.2.3.M.bin',
    });
  });

  test('can cancel delete operation', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    const fileRow = page.locator('tr').filter({ hasText: 'cat9k_iosxe.17.09.04.SPA.bin' }).first();
    await fileRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Delete' }).click();

    const confirmDialog = page.getByRole('dialog', { name: 'Delete file' });
    await expect(confirmDialog).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(confirmDialog).toBeHidden();
    await expect(fileRow).toBeVisible();
  });

  test('can confirm delete operation', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    const fileRow = page.locator('tr').filter({ hasText: 'nxos64.10.2.3.M.bin' }).first();
    await fileRow.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Delete' }).click();
    const confirmDialog = page.getByRole('dialog', { name: 'Delete file' });
    await confirmDialog.getByRole('button', { name: 'Delete', exact: true }).click();

    await expect(confirmDialog).toBeHidden();
    await expect(page.getByText('nxos64.10.2.3.M.bin deleted')).toBeVisible();
    await expect(page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true })).toHaveCount(
      0,
    );
  });

  test('the folder tree opens a folder and marks it', async ({ page }) => {
    await setupApiMocks(page, {
      storedFiles: [
        ...getAllStoredFiles(),
        createStoredFile({ id: 'cfg-1', filename: 'edge.cfg', folder_path: 'configs/golden' }),
      ],
    });
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    const tree = page.getByRole('navigation', { name: 'Folders' });
    await tree.getByRole('button', { name: 'Expand configs' }).click();
    await tree.getByRole('button', { name: /^golden/ }).click();
    await expect(page).toHaveURL(/folder=configs%2Fgolden/);
    await expect(page.getByRole('cell', { name: 'edge.cfg', exact: true })).toBeVisible();
    await expect(tree.getByRole('button', { name: /^golden/ })).toHaveAttribute(
      'aria-current',
      'true',
    );

    await tree.getByRole('button', { name: 'Root' }).click();
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();
  });

  test('ticked files move together to a folder picked in the tree', async ({ page }) => {
    await setupApiMocks(page, {
      storedFiles: [
        // Copies: a move changes the file it is given.
        ...getAllStoredFiles().map((file) => ({ ...file })),
        createStoredFile({ id: 'cfg-1', filename: 'edge.cfg', folder_path: 'archive' }),
      ],
    });
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page.getByRole('checkbox', { name: 'Select cat9k_iosxe.17.09.04.SPA.bin' }).check();
    await page.getByRole('checkbox', { name: 'Select cat9k_iosxe.17.06.01.SPA.bin' }).check();
    const bar = page.getByRole('region', { name: 'Bulk actions' });
    await expect(bar).toContainText('2 files selected');
    await bar.getByRole('button', { name: 'Move…' }).click();

    const dialog = page.getByRole('dialog', { name: 'Move 2 files' });
    await dialog.getByRole('button', { name: /^archive/ }).click();
    await dialog.getByRole('button', { name: 'Move to archive' }).click();

    await expect(page.getByText('2 files moved')).toBeVisible();
    await expect(page.getByRole('cell', { name: /cat9k_iosxe/ })).toHaveCount(0);
    await expect(bar).toBeHidden();
  });

  test('a file can be renamed from its row menu', async ({ page }) => {
    await setupApiMocks(page, {
      storedFiles: getAllStoredFiles().map((file) => ({ ...file })),
    });
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page
      .locator('tr')
      .filter({ hasText: 'nxos64.10.2.3.M.bin' })
      .getByRole('button', { name: 'Open menu' })
      .click();
    await page.getByRole('menuitem', { name: 'Rename…' }).click();

    const dialog = page.getByRole('dialog', { name: 'Rename file' });
    const name = dialog.getByLabel('New name');
    await expect(name).toHaveValue('nxos64.10.2.3.M.bin');
    await name.fill('archive/nxos.bin');
    await expect(dialog.getByText('The name cannot contain "/" or "\\".')).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Rename' })).toBeDisabled();

    const request = page.waitForRequest(
      (req) => req.method() === 'PATCH' && /\/api\/files\/[\w-]+$/.test(req.url()),
    );
    await name.fill('nxos64-golden.bin');
    await dialog.getByRole('button', { name: 'Rename' }).click();
    expect((await request).postDataJSON()).toEqual({ filename: 'nxos64-golden.bin' });

    await expect(page.getByText('nxos64.10.2.3.M.bin renamed to nxos64-golden.bin')).toBeVisible();
    await expect(page.getByRole('cell', { name: 'nxos64-golden.bin', exact: true })).toBeVisible();
  });

  test('a rename to a name the folder has says why it failed', async ({ page }) => {
    await setupApiMocks(page, {
      storedFiles: getAllStoredFiles().map((file) => ({ ...file })),
    });
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page
      .locator('tr')
      .filter({ hasText: 'nxos64.10.2.3.M.bin' })
      .getByRole('button', { name: 'Open menu' })
      .click();
    await page.getByRole('menuitem', { name: 'Rename…' }).click();
    const dialog = page.getByRole('dialog', { name: 'Rename file' });
    await dialog.getByLabel('New name').fill('cat9k_iosxe.17.09.04.SPA.bin');
    await dialog.getByRole('button', { name: 'Rename' }).click();

    await expect(page.getByRole('alert')).toContainText(
      'A file named cat9k_iosxe.17.09.04.SPA.bin already exists in this folder',
    );
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();
  });

  test('a file dragged onto a folder in the tree moves there', async ({ page }) => {
    await setupApiMocks(page, {
      storedFiles: [
        ...getAllStoredFiles().map((file) => ({ ...file })),
        createStoredFile({ id: 'cfg-1', filename: 'edge.cfg', folder_path: 'archive' }),
      ],
    });
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    const moves: string[] = [];
    page.on('request', (req) => {
      if (req.method() === 'POST' && req.url().endsWith('/move')) moves.push(req.url());
    });
    const tree = page.getByRole('navigation', { name: 'Folders' });
    await page
      .getByRole('row', { name: /nxos64\.10\.2\.3\.M\.bin/ })
      .dragTo(tree.getByRole('button', { name: /^archive/ }));

    await expect(page.getByText('nxos64.10.2.3.M.bin moved')).toBeVisible();
    await expect(page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true })).toHaveCount(
      0,
    );
    expect(moves).toHaveLength(1);
  });

  test('dragging a ticked file moves every ticked file onto a folder row', async ({ page }) => {
    await setupApiMocks(page, {
      storedFiles: [
        ...getAllStoredFiles().map((file) => ({ ...file })),
        createStoredFile({ id: 'cfg-1', filename: 'edge.cfg', folder_path: 'archive' }),
      ],
    });
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page.getByRole('checkbox', { name: 'Select cat9k_iosxe.17.09.04.SPA.bin' }).check();
    await page.getByRole('checkbox', { name: 'Select cat9k_iosxe.17.06.01.SPA.bin' }).check();
    await page
      .getByRole('row', { name: /cat9k_iosxe\.17\.09\.04/ })
      .dragTo(page.getByRole('row', { name: /^archive/ }));

    await expect(page.getByText('2 files moved')).toBeVisible();
    await expect(page.getByRole('cell', { name: /cat9k_iosxe/ })).toHaveCount(0);
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();
  });

  test('a bulk delete that fails for some files keeps those ticked and says which', async ({
    page,
  }) => {
    await page.route(/\/api\/files\/file-2$/, async (route) => {
      if (route.request().method() !== 'DELETE') return route.fallback();
      await route.fulfill({ status: 409, json: { detail: 'File is used by a flow' } });
    });
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page.getByRole('checkbox', { name: 'Select all files shown' }).check();
    const bar = page.getByRole('region', { name: 'Bulk actions' });
    await expect(bar).toContainText('3 files selected');
    await bar.getByRole('button', { name: 'Delete' }).click();
    await page
      .getByRole('dialog', { name: 'Delete 3 files' })
      .getByRole('button', { name: 'Delete', exact: true })
      .click();

    await expect(page.getByRole('alert')).toContainText(
      'Could not delete 1 of 3 files (cat9k_iosxe.17.06.01.SPA.bin): File is used by a flow',
    );
    await expect(page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true })).toHaveCount(
      0,
    );
    await expect(bar).toContainText('1 file selected');
    await expect(
      page.getByRole('checkbox', { name: 'Select cat9k_iosxe.17.06.01.SPA.bin' }),
    ).toBeChecked();
  });

  test('a row action on another file keeps the ticked files ticked', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page.getByRole('checkbox', { name: 'Select cat9k_iosxe.17.09.04.SPA.bin' }).check();
    await page.getByRole('checkbox', { name: 'Select cat9k_iosxe.17.06.01.SPA.bin' }).check();
    await page
      .locator('tr')
      .filter({ hasText: 'nxos64.10.2.3.M.bin' })
      .getByRole('button', { name: 'Open menu' })
      .click();
    await page.getByRole('menuitem', { name: 'Delete' }).click();
    await page
      .getByRole('dialog', { name: 'Delete file' })
      .getByRole('button', { name: 'Delete', exact: true })
      .click();

    await expect(page.getByText('nxos64.10.2.3.M.bin deleted')).toBeVisible();
    await expect(page.getByRole('region', { name: 'Bulk actions' })).toContainText(
      '2 files selected',
    );
  });

  test('tags can be added to and removed from several files at once', async ({ page }) => {
    await setupApiMocks(page, {
      storedFiles: [
        createStoredFile({ id: 'a', filename: 'a.cfg', tags: { site: 'brno' } }),
        createStoredFile({ id: 'b', filename: 'b.cfg', tags: { site: 'brno', role: 'core' } }),
      ],
    });
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page.getByRole('checkbox', { name: 'Select all files shown' }).check();
    await page
      .getByRole('region', { name: 'Bulk actions' })
      .getByRole('button', { name: 'Edit tags…' })
      .click();
    const dialog = page.getByRole('dialog', { name: 'Edit tags of 2 files' });
    await dialog.getByRole('checkbox', { name: /role=core/ }).check();
    const add = dialog.getByLabel('Add or change');
    await add.fill('env=lab');
    await add.press('Enter');
    await dialog.getByRole('button', { name: 'Save' }).click();

    await expect(page.getByText('2 files updated')).toBeVisible();
    const rowB = page.locator('tr').filter({ hasText: 'b.cfg' });
    await expect(rowB.getByRole('cell', { name: 'site brno env lab', exact: true })).toBeVisible();
  });

  test('a tag named like a built-in property can be removed', async ({ page }) => {
    await setupApiMocks(page, {
      storedFiles: [createStoredFile({ id: 'a', filename: 'a.cfg', tags: { constructor: 'x' } })],
    });
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    const row = page.locator('tr').filter({ hasText: 'a.cfg' });
    await row.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Edit tags…' }).click();
    const dialog = page.getByRole('dialog', { name: 'Edit tags of a.cfg' });
    await dialog.getByRole('checkbox', { name: /constructor=x/ }).check();
    await dialog.getByRole('button', { name: 'Save' }).click();

    await expect(page.getByText('a.cfg updated')).toBeVisible();
    await expect(row).not.toContainText('constructor');
  });

  test('the tag editor stays on screen with many tags', async ({ page }) => {
    const tags = Object.fromEntries(Array.from({ length: 64 }, (_, index) => [`key${index}`, 'v']));
    await setupApiMocks(page, {
      storedFiles: [createStoredFile({ id: 'a', filename: 'a.cfg', tags })],
    });
    await page.setViewportSize({ width: 1280, height: 720 });
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    await page
      .locator('tr')
      .filter({ hasText: 'a.cfg' })
      .getByRole('button', { name: 'Open menu' })
      .click();
    await page.getByRole('menuitem', { name: 'Edit tags…' }).click();
    const dialog = page.getByRole('dialog', { name: 'Edit tags of a.cfg' });
    await expect(dialog.getByRole('button', { name: 'Save' })).toBeInViewport();
    await expect(dialog.getByLabel('Add or change')).toBeInViewport();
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

    // Back to the repository the file was in.
    await expect(page).toHaveURL(/\/file-repositories\?repo=repo-default$/);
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
    await expect(
      page.getByText('Showing 200 files in configs/backups, more on the server'),
    ).toBeVisible({
      timeout: 30000,
    });

    await page.getByRole('button', { name: 'Load more files' }).click();
    await expect(page.getByText('Showing 205 files in configs/backups')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Load more files' })).toHaveCount(0);

    // The oldest file came with the second batch, and every loaded file is
    // listed: no table pages, no filter boxes under the column headers.
    await expect(page.getByRole('cell', { name: 'backup-000.cfg', exact: true })).toBeVisible();
    await expect(page.getByRole('row')).toHaveCount(1 + 1 + 205); // header, "..", files
    await expect(page.getByPlaceholder('Filter')).toHaveCount(0);
    await expect(page.getByText(/^Page \d+ of \d+$/)).toHaveCount(0);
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
    await row.getByRole('button', { name: 'Open menu' }).click();
    await page.getByRole('menuitem', { name: 'Delete' }).click();
    await page.getByRole('dialog').getByRole('button', { name: 'Delete', exact: true }).click();
    // A next page now would cancel the refresh and keep the deleted file.
    await expect(loadMore).toBeDisabled();

    release();
    await expect(loadMore).toBeEnabled();
    await loadMore.click();
    await expect(page.getByText('Showing 204 files in configs/backups')).toBeVisible();
    await expect(page.getByRole('cell', { name: 'backup-204.cfg', exact: true })).toHaveCount(0);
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

  test('files dropped on the list upload into the open folder, with progress', async ({ page }) => {
    await setupApiMocks(page, {
      storedFiles: [
        createStoredFile({ id: 'cfg-1', filename: 'edge.cfg', folder_path: 'configs' }),
      ],
    });
    await page.goto('/file-repositories?repo=repo-default&folder=configs');
    await expect(page.getByRole('cell', { name: 'edge.cfg', exact: true })).toBeVisible();

    const folders: string[] = [];
    page.on('request', (req) => {
      if (isUploadStart(req)) folders.push(uploadMetadata(req).folder_path ?? '(none)');
    });
    await dropFromComputer(page.getByRole('region', { name: 'File upload drop zone' }), [
      { name: 'core.cfg', content: 'hostname core' },
      { name: 'leaf.cfg', content: 'hostname leaf', path: 'fabric/leaf.cfg' },
    ]);

    const panel = page.getByRole('region', { name: 'Uploads' });
    await expect(panel.getByRole('heading', { name: 'Uploaded 2 of 2 files' })).toBeVisible();
    await expect(panel.getByRole('listitem', { name: 'configs/core.cfg' })).toBeVisible();
    await expect(panel.getByRole('listitem', { name: 'configs/fabric/leaf.cfg' })).toBeVisible();
    expect(folders.sort()).toEqual(['configs', 'configs/fabric']);
    await expect(page.getByRole('cell', { name: 'core.cfg', exact: true })).toBeVisible();

    await panel.getByRole('button', { name: 'Close uploads' }).click();
    await expect(panel).toHaveCount(0);
  });

  test('a file dropped on a tree folder uploads into that folder', async ({ page }) => {
    await setupApiMocks(page, {
      storedFiles: [
        createStoredFile({ id: 'cfg-1', filename: 'edge.cfg', folder_path: 'archive' }),
      ],
    });
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    const tree = page.getByRole('navigation', { name: 'Folders' });
    const upload = page.waitForRequest(isUploadStart);
    await dropFromComputer(tree.getByRole('button', { name: /^archive/ }), [
      { name: 'old.bin', content: 'old' },
    ]);
    expect(uploadMetadata(await upload).folder_path).toBe('archive');
    await expect(
      page
        .getByRole('region', { name: 'Uploads' })
        .getByRole('listitem', { name: 'archive/old.bin' }),
    ).toBeVisible();
  });

  test('a failed upload says why and can be retried; one can be cancelled', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();

    // The first upload fails, the next is held so it can be cancelled.
    let calls = 0;
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    await page.route(UPLOAD_START, async (route) => {
      calls += 1;
      if (calls === 1) {
        await route.fulfill({ status: 507, json: { detail: 'The bucket is full' } });
      } else if (calls === 2) {
        await held;
        await route.abort().catch(() => {});
      } else {
        await route.fallback();
      }
    });

    await dropFromComputer(page.getByRole('region', { name: 'File upload drop zone' }), [
      { name: 'a.bin', content: 'a' },
    ]);
    const panel = page.getByRole('region', { name: 'Uploads' });
    const failed = panel.getByRole('listitem', { name: 'a.bin' });
    await expect(failed.getByText('The bucket is full')).toBeVisible();

    await dropFromComputer(page.getByRole('region', { name: 'File upload drop zone' }), [
      { name: 'b.bin', content: 'b' },
    ]);
    await expect(panel.getByRole('heading', { name: /^Uploading 2 files/ })).toBeVisible();
    await panel.getByRole('button', { name: 'Cancel b.bin' }).click();
    await expect(
      panel.getByRole('listitem', { name: 'b.bin' }).getByText('Cancelled'),
    ).toBeVisible();
    release();

    await failed.getByRole('button', { name: 'Retry a.bin' }).click();
    await expect(panel.getByRole('heading', { name: 'Uploaded 1 of 2 files' })).toBeVisible();
    await expect(page.getByRole('cell', { name: 'a.bin', exact: true })).toBeVisible();
  });

  test('a chunk lost on the way is sent again and the upload finishes', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();

    // The connection drops on the first chunk; the client asks where the
    // upload is and sends it again.
    const chunks: string[] = [];
    let dropped = false;
    await page.route('**/api/file-repositories/*/uploads/*', async (route) => {
      const request = route.request();
      if (request.method() === 'PATCH') {
        chunks.push(request.headers()['upload-offset']);
        if (!dropped) {
          dropped = true;
          await route.abort('connectionreset');
          return;
        }
      }
      await route.fallback();
    });
    const statusChecks: string[] = [];
    page.on('request', (req) => {
      if (req.method() === 'GET' && /\/uploads\/[^/]+$/.test(req.url())) {
        statusChecks.push(req.url());
      }
    });

    await dropFromComputer(page.getByRole('region', { name: 'File upload drop zone' }), [
      { name: 'flaky.bin', content: 'flaky bytes' },
    ]);
    const panel = page.getByRole('region', { name: 'Uploads' });
    await expect(panel.getByRole('heading', { name: 'Uploaded 1 of 1 file' })).toBeVisible();
    expect(chunks).toEqual(['0', '0']);
    expect(statusChecks.length).toBeGreaterThanOrEqual(1);
    await expect(page.getByRole('cell', { name: 'flaky.bin', exact: true })).toBeVisible();
  });

  test('a rate-limited chunk waits as long as asked and keeps the upload', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    const sentAt: number[] = [];
    let discarded = 0;
    await page.route('**/api/file-repositories/*/uploads/*', async (route) => {
      const method = route.request().method();
      if (method === 'DELETE') discarded += 1;
      if (method === 'PATCH') {
        sentAt.push(Date.now());
        if (sentAt.length === 1) {
          // Longer than the usual one second before the second try.
          await route.fulfill({ status: 429, headers: { 'Retry-After': '3' } });
          return;
        }
      }
      await route.fallback();
    });

    await dropFromComputer(page.getByRole('region', { name: 'File upload drop zone' }), [
      { name: 'limited.bin', content: 'limited bytes' },
    ]);
    const panel = page.getByRole('region', { name: 'Uploads' });
    await expect(panel.getByRole('heading', { name: 'Uploaded 1 of 1 file' })).toBeVisible({
      timeout: 10_000,
    });
    expect(sentAt).toHaveLength(2);
    expect(sentAt[1] - sentAt[0]).toBeGreaterThanOrEqual(2900);
    expect(discarded).toBe(0);
  });

  test('a rate-limited status check is waited out before the next chunk', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    const requests: { method: string; at: number }[] = [];
    await page.route('**/api/file-repositories/*/uploads/*', async (route) => {
      const method = route.request().method();
      requests.push({ method, at: Date.now() });
      if (requests.length === 1) {
        await route.fulfill({ status: 429, headers: { 'Retry-After': '1' } });
      } else if (requests.length === 2) {
        await route.fulfill({ status: 429, headers: { 'Retry-After': '3' } });
      } else {
        await route.fallback();
      }
    });

    await dropFromComputer(page.getByRole('region', { name: 'File upload drop zone' }), [
      { name: 'limited.bin', content: 'limited bytes' },
    ]);
    const panel = page.getByRole('region', { name: 'Uploads' });
    await expect(panel.getByRole('heading', { name: 'Uploaded 1 of 1 file' })).toBeVisible({
      timeout: 15_000,
    });
    expect(requests.slice(0, 4).map(({ method }) => method)).toEqual([
      'PATCH',
      'GET',
      'GET',
      'PATCH',
    ]);
    expect(requests[2].at - requests[1].at).toBeGreaterThanOrEqual(2900);
  });

  for (const { what, status, headers, detail } of [
    {
      what: 'a rate limit too long to wait out',
      status: 429,
      headers: { 'Retry-After': '3600' },
      detail: 'Too many requests',
    },
    { what: 'a session that ended', status: 401, headers: {}, detail: 'Token has expired' },
  ]) {
    test(`${what} ends the upload without discarding it`, async ({ page }) => {
      await page.goto('/file-repositories');
      await waitForFileRepositoriesPage(page);

      let chunks = 0;
      let discarded = 0;
      await page.route('**/api/file-repositories/*/uploads/*', async (route) => {
        const method = route.request().method();
        if (method === 'DELETE') discarded += 1;
        if (method === 'PATCH') {
          chunks += 1;
          await route.fulfill({
            status,
            headers,
            json: { detail },
          });
          return;
        }
        await route.fallback();
      });

      await dropFromComputer(page.getByRole('region', { name: 'File upload drop zone' }), [
        { name: 'limited.bin', content: 'limited bytes' },
      ]);
      await expect(page.getByRole('region', { name: 'Uploads' }).getByText(detail)).toBeVisible();
      expect(chunks).toBe(1);
      expect(discarded).toBe(0);
      // Remembered, so the same file goes on from where it stopped.
      const remembered = await page.evaluate(
        () =>
          Object.keys(localStorage).filter((key) => key.startsWith('hegemony.fileUpload:')).length,
      );
      expect(remembered).toBe(1);
    });
  }

  test('the same file with other attributes starts a new upload after a reload', async ({
    page,
  }, testInfo) => {
    // These two attribute sets once shared a short digest in the resume key.
    const first = '{"x":"SGuqhDCIjW"}';
    const second = '{"x":"uvrLQlIIml"}';
    const started: { attributes?: unknown }[] = [];
    page.on('request', (req) => {
      if (isUploadStart(req)) started.push(req.postDataJSON());
    });
    // The first upload's chunk never gets an answer, so its upload stays
    // remembered; the server still holds it, with nothing arrived yet.
    let firstUpload = '';
    await page.route('**/api/file-repositories/*/uploads/*', async (route) => {
      const request = route.request();
      const id = request.url().split('/').pop() ?? '';
      firstUpload ||= id;
      if (id !== firstUpload) {
        await route.fallback();
      } else if (request.method() === 'GET') {
        await route.fulfill({ json: { id, received: 0, length: 9, completed_at: null } });
      } else {
        // Left hanging, or (resumed by mistake) refused.
        if (request.method() === 'PATCH' && started.length > 1)
          await route.fulfill({ status: 410 });
      }
    });

    // One file on disk, picked twice: the browser sees the same modification time.
    const sameFile = testInfo.outputPath('same.bin');
    await writeFile(sameFile, 'same data');
    const upload = async (attributes: string) => {
      await page.getByRole('button', { name: 'Upload', exact: true }).click();
      const dialog = page.getByRole('dialog', { name: 'Upload files' });
      await dialog.getByLabel('Files').setInputFiles(sameFile);
      await dialog.getByLabel('Attributes (JSON, optional)').fill(attributes);
      await dialog.getByRole('button', { name: 'Upload', exact: true }).click();
    };

    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
    const firstPatch = page.waitForRequest((req) => req.method() === 'PATCH');
    await upload(first);
    await firstPatch;
    expect(started).toHaveLength(1);

    page.removeAllListeners('beforeunload');
    page.on('dialog', (dialog) => void dialog.accept());
    await page.reload();
    await waitForFileRepositoriesPage(page);
    await upload(second);
    await expect(
      page.getByRole('region', { name: 'Uploads' }).getByRole('heading', {
        name: 'Uploaded 1 of 1 file',
      }),
    ).toBeVisible();
    expect(started).toHaveLength(2);
    expect(started[1].attributes).toEqual({ x: 'uvrLQlIIml' });
  });

  test('an empty file is sent in one request', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();
    const upload = page.waitForRequest((req) => req.url().endsWith('/files/upload'));
    await dropFromComputer(page.getByRole('region', { name: 'File upload drop zone' }), [
      { name: 'empty.txt', content: '' },
    ]);
    await upload;
    await expect(
      page.getByRole('region', { name: 'Uploads' }).getByRole('heading', {
        name: 'Uploaded 1 of 1 file',
      }),
    ).toBeVisible();
  });

  test('a name the folder already has is refused with the reason', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();

    await dropFromComputer(page.getByRole('region', { name: 'File upload drop zone' }), [
      { name: 'nxos64.10.2.3.M.bin', content: 'other bytes' },
    ]);
    await expect(
      page
        .getByRole('region', { name: 'Uploads' })
        .getByText('A file named nxos64.10.2.3.M.bin already exists in the repository root'),
    ).toBeVisible();
  });

  test('the Upload dialog uploads several files into the open folder with tags', async ({
    page,
  }) => {
    await setupApiMocks(page, {
      storedFiles: [
        createStoredFile({ id: 'cfg-1', filename: 'edge.cfg', folder_path: 'configs' }),
      ],
    });
    await page.goto('/file-repositories?repo=repo-default&folder=configs');
    await expect(page.getByRole('cell', { name: 'edge.cfg', exact: true })).toBeVisible();

    const started: { metadata: Record<string, string>; body: { tags?: unknown } }[] = [];
    page.on('request', (req) => {
      if (isUploadStart(req)) {
        started.push({ metadata: uploadMetadata(req), body: req.postDataJSON() });
      }
    });
    await page.getByRole('button', { name: 'Upload', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Upload files' });
    await expect(dialog.getByText('Files upload into folder configs.')).toBeVisible();
    await dialog.getByLabel('Files').setInputFiles([
      { name: 'one.cfg', mimeType: 'text/plain', buffer: Buffer.from('one') },
      { name: 'two.cfg', mimeType: 'text/plain', buffer: Buffer.from('two') },
    ]);
    const tags = dialog.getByLabel('Tags (optional)');
    await tags.fill('role=golden');
    await tags.press('Enter');
    await dialog.getByRole('button', { name: 'Upload 2 files' }).click();

    await expect(dialog).toHaveCount(0);
    await expect(
      page.getByRole('region', { name: 'Uploads' }).getByRole('heading', {
        name: 'Uploaded 2 of 2 files',
      }),
    ).toBeVisible();
    expect(started).toHaveLength(2);
    for (const { metadata, body } of started) {
      expect(metadata.folder_path).toBe('configs');
      expect(body.tags).toEqual({ role: 'golden' });
    }
    await expect(page.getByRole('cell', { name: 'two.cfg', exact: true })).toBeVisible();
  });

  test('leaving the page while files upload asks first', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();
    await page.route(UPLOAD_START, () => {
      // Never answers: the upload stays in progress.
    });

    await dropFromComputer(page.getByRole('region', { name: 'File upload drop zone' }), [
      { name: 'slow.bin', content: 'slow' },
    ]);
    await expect(page.getByRole('heading', { name: /^Uploading 1 file/ })).toBeVisible();

    await page
      .getByRole('row', { name: /nxos64\.10\.2\.3\.M\.bin/ })
      .getByText('nxos64.10.2.3.M.bin')
      .click();
    const confirm = page.getByRole('dialog', { name: 'Stop the uploads?' });
    await expect(confirm).toBeVisible();
    await confirm.getByRole('button', { name: 'Stay on page' }).click();
    await expect(page).toHaveURL(/\/file-repositories(\?|$)/);
    await expect(page.getByRole('heading', { name: /^Uploading 1 file/ })).toBeVisible();
  });

  test('clicking a tree folder opens it and unfolds its subfolders', async ({ page }) => {
    await setupApiMocks(page, {
      storedFiles: [
        createStoredFile({ id: 'cfg-1', filename: 'edge.cfg', folder_path: 'configs/golden' }),
      ],
    });
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);

    const tree = page.getByRole('navigation', { name: 'Folders' });
    await expect(tree.getByRole('button', { name: /^golden/ })).toHaveCount(0);
    await tree.getByRole('button', { name: /^configs/ }).click();
    await expect(page).toHaveURL(/folder=configs/);
    await expect(tree.getByRole('button', { name: /^golden/ })).toBeVisible();
    // Clicking the open folder again folds it.
    await tree.getByRole('button', { name: /^configs/ }).click();
    await expect(tree.getByRole('button', { name: /^golden/ })).toHaveCount(0);
  });

  test('the file page leads back to its own repository and folder', async ({ page }) => {
    await setupApiMocks(page, {
      fileRepositories: [
        ...getAllFileRepositories(),
        createFileRepository({ id: 'repo-lab', name: 'Lab files' }),
      ],
      storedFiles: [
        ...getAllStoredFiles(),
        createStoredFile({
          id: 'lab-1',
          filename: 'lab.cfg',
          folder_path: 'lab',
          file_repository_id: 'repo-lab',
        }),
      ],
    });
    await page.goto('/file-repositories/files/lab-1');
    await page.getByRole('link', { name: 'Back to File Repositories' }).click();
    await expect(page).toHaveURL(/repo=repo-lab&folder=lab/);
  });

  test('Import from URL imports into the open folder', async ({ page }) => {
    await setupApiMocks(page, {
      storedFiles: [
        createStoredFile({ id: 'cfg-1', filename: 'edge.cfg', folder_path: 'configs' }),
      ],
    });
    await page.goto('/file-repositories?repo=repo-default&folder=configs');
    await expect(page.getByRole('cell', { name: 'edge.cfg', exact: true })).toBeVisible();

    await page.getByRole('button', { name: 'Import from URL' }).click();
    const dialog = page.getByRole('dialog', { name: 'Import from URL' });
    await expect(dialog.getByText(/into folder configs\./)).toBeVisible();
    await dialog.getByLabel(/^URL/).fill('https://example.com/core.cfg');
    const request = page.waitForRequest((req) => req.url().endsWith('/files/import'));
    await dialog.getByRole('button', { name: 'Import', exact: true }).click();
    expect((await request).postDataJSON()).toMatchObject({ folder_path: 'configs' });
  });

  test('batch tags reach files already uploaded; a failed save says so and can be retried', async ({
    page,
  }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();

    const patches: unknown[] = [];
    let failNext = true;
    await page.route(/\/api\/files\/[\w-]+$/, async (route) => {
      if (route.request().method() !== 'PATCH') return route.fallback();
      patches.push(route.request().postDataJSON());
      if (failNext) {
        failNext = false;
        await route.fulfill({ status: 503, json: { detail: 'Database is busy' } });
        return;
      }
      await route.fallback();
    });

    await dropFromComputer(page.getByRole('region', { name: 'File upload drop zone' }), [
      { name: 'a.bin', content: 'a' },
    ]);
    const panel = page.getByRole('region', { name: 'Uploads' });
    await expect(panel.getByRole('heading', { name: 'Uploaded 1 of 1 file' })).toBeVisible();

    const tags = panel.getByLabel('Tags for this batch');
    await tags.fill('role=golden');
    await tags.press('Enter');
    const item = panel.getByRole('listitem', { name: 'a.bin' });
    await expect(item.getByText('Tags not saved: Database is busy')).toBeVisible();

    await item.getByRole('button', { name: 'Save tags again on a.bin' }).click();
    await expect(item.getByText('Tags not saved')).toHaveCount(0);
    expect(patches).toEqual([
      { tags: { role: 'golden' }, remove_tags: [] },
      { tags: { role: 'golden' }, remove_tags: [] },
    ]);
  });

  test('new tags from the Upload dialog also change the files uploaded earlier in the batch', async ({
    page,
  }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();

    const patches: { url: string; body: unknown }[] = [];
    page.on('request', (req) => {
      if (req.method() === 'PATCH' && /\/api\/files\/[\w-]+$/.test(req.url())) {
        patches.push({ url: req.url(), body: req.postDataJSON() });
      }
    });
    const uploadWithTag = async (name: string, tag: string) => {
      await page.getByRole('button', { name: 'Upload', exact: true }).click();
      const dialog = page.getByRole('dialog', { name: 'Upload files' });
      await dialog
        .getByLabel('Files')
        .setInputFiles({ name, mimeType: 'text/plain', buffer: Buffer.from(name) });
      const tags = dialog.getByLabel('Tags (optional)');
      await tags.fill(tag);
      await tags.press('Enter');
      await dialog.getByRole('button', { name: 'Upload', exact: true }).click();
      await expect(dialog).toHaveCount(0);
    };

    await uploadWithTag('first.cfg', 'role=old');
    const panel = page.getByRole('region', { name: 'Uploads' });
    await expect(panel.getByRole('heading', { name: 'Uploaded 1 of 1 file' })).toBeVisible();
    await uploadWithTag('second.cfg', 'role=new');
    await expect(panel.getByRole('heading', { name: 'Uploaded 2 of 2 files' })).toBeVisible();

    // The first file moves to the batch's new tags.
    await expect
      .poll(() => patches.map((each) => each.body))
      .toEqual([{ tags: { role: 'new' }, remove_tags: [] }]);
  });

  test('a file that finishes after switching repository shows up in its own repository', async ({
    page,
  }) => {
    await setupApiMocks(page, {
      fileRepositories: [
        ...getAllFileRepositories(),
        createFileRepository({ id: 'repo-lab', name: 'Lab files' }),
      ],
    });
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();

    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    await page.route(UPLOAD_START, async (route) => {
      await held;
      await route.fallback();
    });
    await dropFromComputer(page.getByRole('region', { name: 'File upload drop zone' }), [
      { name: 'late.bin', content: 'late' },
    ]);
    const panel = page.getByRole('region', { name: 'Uploads' });
    await expect(panel.getByRole('heading', { name: /^Uploading 1 file/ })).toBeVisible();

    await page.getByRole('combobox', { name: 'File repository' }).click();
    await page.getByRole('option', { name: /Lab files/ }).click();
    await expect(page).toHaveURL(/repo=repo-lab/);
    release();
    await expect(panel.getByRole('heading', { name: 'Uploaded 1 of 1 file' })).toBeVisible();

    await page.getByRole('combobox', { name: 'File repository' }).click();
    await page.getByRole('option', { name: /Internal object storage/ }).click();
    await expect(page.getByRole('cell', { name: 'late.bin', exact: true })).toBeVisible();
  });

  test('a dropped folder the browser cannot read says so and uploads nothing', async ({ page }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();
    let uploads = 0;
    page.on('request', (req) => {
      if (isUploadStart(req) || req.url().endsWith('/files/upload')) uploads += 1;
    });

    await page.getByRole('region', { name: 'File upload drop zone' }).evaluate((element) => {
      const dataTransfer = new DataTransfer();
      dataTransfer.items.add(new File(['x'], 'x.bin'));
      // A folder whose contents the browser refuses to list.
      const folder = {
        isFile: false,
        isDirectory: true,
        name: 'private',
        createReader: () => ({
          readEntries: (_ok: unknown, fail: (error: Error) => void) =>
            fail(new Error('Permission denied')),
        }),
      };
      Object.defineProperty(dataTransfer, 'items', {
        value: [{ kind: 'file', webkitGetAsEntry: () => folder }],
      });
      for (const type of ['dragenter', 'dragover', 'drop']) {
        element.dispatchEvent(
          new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer }),
        );
      }
    });

    await expect(
      page.getByText(
        'The dropped files could not be read: Permission denied. Nothing was uploaded.',
      ),
    ).toBeVisible();
    expect(uploads).toBe(0);
  });

  test('tag saves on a file uploaded again after closing the panel keep their order', async ({
    page,
  }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();

    const saved: unknown[] = [];
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    let first = true;
    await page.route(/\/api\/files\/[\w-]+$/, async (route) => {
      if (route.request().method() !== 'PATCH') return route.fallback();
      const body = route.request().postDataJSON();
      if (first) {
        first = false;
        await held;
      }
      saved.push(body.tags);
      await route.fallback();
    });

    const zone = page.getByRole('region', { name: 'File upload drop zone' });
    const panel = page.getByRole('region', { name: 'Uploads' });
    const tagBatch = async (tag: string) => {
      const tags = panel.getByLabel('Tags for this batch');
      await tags.fill(tag);
      await tags.press('Enter');
    };

    await dropFromComputer(zone, [{ name: 'a.bin', content: 'same' }]);
    await expect(panel.getByRole('heading', { name: 'Uploaded 1 of 1 file' })).toBeVisible();
    await tagBatch('role=one');
    await panel.getByRole('button', { name: 'Close uploads' }).click();

    // The same file again: the API returns the stored file.
    await dropFromComputer(zone, [{ name: 'a.bin', content: 'same' }]);
    await expect(panel.getByRole('heading', { name: 'Uploaded 1 of 1 file' })).toBeVisible();
    await tagBatch('role=two');
    await page.waitForTimeout(300);
    release();

    await expect.poll(() => saved).toEqual([{ role: 'one' }, { role: 'two' }]);
  });

  test('a file uploaded again in its place gets the batch tags it does not hold yet', async ({
    page,
  }) => {
    await setupApiMocks(page, {
      storedFiles: [
        createStoredFile({
          id: 'cfg-1',
          filename: 'edge.cfg',
          folder_path: 'configs',
          size_bytes: 3,
          tags: { role: 'one', env: 'lab' },
        }),
      ],
    });
    await page.goto('/file-repositories?repo=repo-default&folder=configs');
    await expect(page.getByRole('cell', { name: 'edge.cfg', exact: true })).toBeVisible();

    const patches: unknown[] = [];
    await page.route(/\/api\/files\/cfg-1$/, async (route) => {
      if (route.request().method() !== 'PATCH') return route.fallback();
      patches.push(route.request().postDataJSON());
      await route.fallback();
    });

    // Same name, folder and size: the API answers with the stored file as is.
    await page.getByRole('button', { name: 'Upload', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Upload files' });
    await dialog
      .getByLabel('Files')
      .setInputFiles([{ name: 'edge.cfg', mimeType: 'text/plain', buffer: Buffer.from('one') }]);
    const tags = dialog.getByLabel('Tags (optional)');
    await tags.fill('role=two');
    await tags.press('Enter');
    await dialog.getByRole('button', { name: 'Upload', exact: true }).click();

    const item = page.getByRole('region', { name: 'Uploads' }).getByRole('listitem', {
      name: 'edge.cfg',
    });
    await expect(item).toBeVisible();
    // Only the batch tag is changed; the file's other tag stays.
    await expect.poll(() => patches).toEqual([{ tags: { role: 'two' }, remove_tags: [] }]);
    await expect(item.getByText('Tags not saved')).toHaveCount(0);
  });

  test('a tag save waiting behind another uses the tags of the batch that asked', async ({
    page,
  }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();

    const saved: { file: string; tags: unknown }[] = [];
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    let firstFile = '';
    await page.route(/\/api\/files\/[\w-]+$/, async (route) => {
      if (route.request().method() !== 'PATCH') return route.fallback();
      const body = route.request().postDataJSON();
      const file = route.request().url().split('/').pop() ?? '';
      if (!firstFile) {
        firstFile = file;
        await held;
      }
      saved.push({ file, tags: body.tags });
      await route.fallback();
    });

    const zone = page.getByRole('region', { name: 'File upload drop zone' });
    const panel = page.getByRole('region', { name: 'Uploads' });
    const tagBatch = async (tag: string) => {
      const tags = panel.getByLabel('Tags for this batch');
      await tags.fill(tag);
      await tags.press('Enter');
    };

    await dropFromComputer(zone, [{ name: 'a.bin', content: 'a' }]);
    await expect(panel.getByRole('heading', { name: 'Uploaded 1 of 1 file' })).toBeVisible();
    await tagBatch('role=one');
    await panel.getByRole('button', { name: 'Remove role=one' }).click();
    await tagBatch('role=two');
    await panel.getByRole('button', { name: 'Close uploads' }).click();

    await dropFromComputer(zone, [{ name: 'b.bin', content: 'b' }]);
    await expect(panel.getByRole('heading', { name: 'Uploaded 1 of 1 file' })).toBeVisible();
    await tagBatch('role=three');
    await page.waitForTimeout(300);
    release();

    await expect.poll(() => saved.length).toBe(4);
    expect(saved.filter((s) => s.file === firstFile).map((s) => s.tags)).toEqual([
      { role: 'one' },
      {},
      { role: 'two' },
    ]);
  });

  test('a failed tag save stops showing once the batch tags match the file again', async ({
    page,
  }) => {
    await page.goto('/file-repositories');
    await waitForFileRepositoriesPage(page);
    await expect(
      page.getByRole('cell', { name: 'nxos64.10.2.3.M.bin', exact: true }),
    ).toBeVisible();

    await page.route(/\/api\/files\/[\w-]+$/, async (route) => {
      if (route.request().method() !== 'PATCH') return route.fallback();
      await route.fulfill({ status: 503, json: { detail: 'Database is busy' } });
    });

    await dropFromComputer(page.getByRole('region', { name: 'File upload drop zone' }), [
      { name: 'a.bin', content: 'a' },
    ]);
    const panel = page.getByRole('region', { name: 'Uploads' });
    await expect(panel.getByRole('heading', { name: 'Uploaded 1 of 1 file' })).toBeVisible();
    const tags = panel.getByLabel('Tags for this batch');
    await tags.fill('role=golden');
    await tags.press('Enter');
    const item = panel.getByRole('listitem', { name: 'a.bin' });
    await expect(item.getByText('Tags not saved: Database is busy')).toBeVisible();

    await panel.getByRole('button', { name: 'Remove role=golden' }).click();
    await expect(item.getByText('Tags not saved')).toHaveCount(0);
  });
});
