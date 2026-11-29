// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { createStoredFile } from './mocks/factories';

function firmware() {
  return createStoredFile({
    id: 'file-edit',
    filename: 'cat9k.bin',
    folder_path: 'firmware/iosxe',
    tags: { role: 'firmware', stage: 'test' },
    attributes: { platform: 'IOS-XE', notes: 'old' },
  });
}

test.describe('File detail: tags and attributes', () => {
  test('shows the folder, tags and attributes @smoke', async ({ page }) => {
    await setupApiMocks(page, { storedFiles: [firmware()] });
    await page.goto('/file-repositories/files/file-edit');

    await expect(page.getByText('firmware/iosxe')).toBeVisible();
    const card = page.getByRole('region', { name: 'Tags and Attributes' });
    await expect(card.locator('[data-tag="role=firmware"]')).toBeVisible();
    await expect(card.locator('[data-tag="stage=test"]')).toBeVisible();
    await expect(card.getByText('platform')).toBeVisible();
    await expect(card.getByText('IOS-XE')).toBeVisible();
  });

  test('an edit sends only the keys that changed', async ({ page }) => {
    await setupApiMocks(page, { storedFiles: [firmware()] });
    await page.goto('/file-repositories/files/file-edit');

    const patch = page.waitForRequest(
      (request) => request.method() === 'PATCH' && request.url().endsWith('/files/file-edit'),
    );

    await page.getByRole('button', { name: 'Edit' }).click();
    // Drop one tag and add another.
    await page.getByRole('button', { name: /Remove stage=test/ }).click();
    const tagInput = page.locator('#file-tags');
    await tagInput.fill('owner=noc');
    await tagInput.press('Enter');
    // Change one attribute and remove another.
    await page.getByLabel('Attribute 1 value').fill('NX-OS');
    await page.getByRole('button', { name: 'Remove attribute 2' }).click();
    await page.getByRole('button', { name: 'Save' }).click();

    expect((await patch).postDataJSON()).toEqual({
      tags: { owner: 'noc' },
      remove_tags: ['stage'],
      attributes: { platform: 'NX-OS' },
      remove_attributes: ['notes'],
    });
    const card = page.getByRole('region', { name: 'Tags and Attributes' });
    await expect(card.locator('[data-tag="owner=noc"]')).toBeVisible();
    await expect(card.locator('[data-tag="stage=test"]')).toHaveCount(0);
    await expect(card.getByText('NX-OS')).toBeVisible();
    await expect(card.getByText('notes')).toHaveCount(0);
  });

  test('a duplicate attribute name is refused before anything is sent', async ({ page }) => {
    await setupApiMocks(page, { storedFiles: [firmware()] });
    await page.goto('/file-repositories/files/file-edit');
    let patched = false;
    page.on('request', (request) => {
      if (request.method() === 'PATCH') patched = true;
    });

    await page.getByRole('button', { name: 'Edit' }).click();
    await page.getByLabel('Attribute 2 name').fill('platform');
    await page.getByRole('button', { name: 'Save' }).click();

    await expect(page.getByRole('alert')).toContainText('nonempty and unique');
    expect(patched).toBe(false);
  });
});

test.describe('File detail: edits made elsewhere', () => {
  test("a refetch while editing does not undo someone else's change", async ({ page }) => {
    const file = firmware();
    await page.clock.install();
    await setupApiMocks(page, { storedFiles: [file] });
    await page.goto('/file-repositories/files/file-edit');
    await page.getByRole('button', { name: 'Edit' }).click();

    // Someone else adds a tag. Once the cached file is stale, the tab
    // regaining focus refetches it (refetchOnWindowFocus) under the open editor.
    file.tags = { ...file.tags, owner: 'alice' };
    await page.clock.fastForward(6000);
    const refetch = page.waitForResponse(
      (response) =>
        response.request().method() === 'GET' && response.url().endsWith('/files/file-edit'),
    );
    await page.evaluate(() => window.dispatchEvent(new Event('visibilitychange')));
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    await refetch;

    const patch = page.waitForRequest((request) => request.method() === 'PATCH');
    await page.getByLabel('Attribute 1 value').fill('NX-OS');
    await page.getByRole('button', { name: 'Save' }).click();

    // Only the attribute this user changed is sent; alice's tag is not removed.
    expect((await patch).postDataJSON()).toEqual({ attributes: { platform: 'NX-OS' } });
  });
});

test.describe('File detail: unusual attribute names', () => {
  test('an attribute named like a built-in property can be removed', async ({ page }) => {
    const file = createStoredFile({
      id: 'file-ctor',
      filename: 'odd.bin',
      attributes: { constructor: 'x' },
    });
    await setupApiMocks(page, { storedFiles: [file] });
    await page.goto('/file-repositories/files/file-ctor');

    const patch = page.waitForRequest((request) => request.method() === 'PATCH');
    await page.getByRole('button', { name: 'Edit' }).click();
    await page.getByRole('button', { name: 'Remove attribute 1' }).click();
    await page.getByRole('button', { name: 'Save' }).click();

    expect((await patch).postDataJSON()).toEqual({ remove_attributes: ['constructor'] });
  });
});
