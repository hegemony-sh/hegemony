// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';

const SOURCES = [
  {
    id: 'source-1',
    kind: 'git',
    repository: 'Infra Configs',
    ref: 'main',
    path: 'ansible',
    resolved_ref: 'refs/heads/main',
    commit_sha: '4f9c2a17be0d3e5a8c61f0b2d47e9a13c5b8d260',
    size_bytes: 18432,
    sha256: 'a'.repeat(64),
    file_count: 12,
    archived: true,
    files: [],
  },
  {
    id: 'source-2',
    kind: 'git',
    repository: 'Lab Backups',
    ref: '',
    path: '',
    resolved_ref: 'refs/heads/main',
    commit_sha: '9d0e7b3c41a25f86e0c9d1b7a3f4e2c58b6a9071',
    size_bytes: 512,
    sha256: 'b'.repeat(64),
    file_count: 1,
    archived: true,
    files: [],
  },
];

const FILE_SOURCES = [
  {
    id: 'source-3',
    kind: 'file',
    repository: 'Firmware',
    ref: '',
    path: 'ios-xe/17.9',
    resolved_ref: '',
    commit_sha: '',
    size_bytes: 1_200_000_000,
    sha256: '',
    file_count: 2,
    archived: false,
    files: [],
  },
];

async function serveSources(page: Page, respond: () => { status: number; json: unknown }) {
  await page.route(/\/api\/runs\/run-1\/sources(\?.*)?$/, (route) => route.fulfill(respond()));
}

test.describe('Run sources', () => {
  test('the run page lists each pinned source with its commit', async ({ page }) => {
    await setupApiMocks(page);
    await serveSources(page, () => ({ status: 200, json: SOURCES }));
    await page.goto('/runs/run-1');

    const toggle = page.getByRole('button', { name: /^Sources \(2\)/ });
    await toggle.click();
    await expect(toggle).toHaveAttribute('aria-expanded', 'true');
    const first = page.getByRole('listitem').filter({ hasText: 'Infra Configs' });
    await expect(first.getByText('4f9c2a17be0d', { exact: true })).toBeVisible();
    await expect(first.getByText('ansible', { exact: true })).toBeVisible();
    await expect(first.getByText('12 files')).toBeVisible();
    // A source with no ref followed the repository's own branch.
    const second = page.getByRole('listitem').filter({ hasText: 'Lab Backups' });
    await expect(second.getByText('repository branch →')).toBeVisible();
    await expect(second.getByText('1 file', { exact: true })).toBeVisible();
  });

  test('a file-repository source shows its folder, how it is taken and its files', async ({
    page,
  }) => {
    await setupApiMocks(page);
    await serveSources(page, () => ({ status: 200, json: FILE_SOURCES }));
    await page.goto('/runs/run-1');

    await page.getByRole('button', { name: /^Sources \(1\)/ }).click({ timeout: 30000 });
    const item = page.getByRole('listitem').filter({ hasText: 'Firmware' });
    await expect(item.getByText('ios-xe/17.9', { exact: true })).toBeVisible();
    await expect(item.getByText('file repository, by link')).toBeVisible();
    await expect(item.getByText('2 files')).toBeVisible();
    // A file repository has no branch or commit.
    await expect(item.getByText('repository branch →')).toHaveCount(0);
  });

  test('a run without sources shows no Sources section', async ({ page }) => {
    await setupApiMocks(page);
    await page.goto('/runs/run-1');
    await expect(page.getByRole('heading').first()).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole('button', { name: /^Sources \(/ })).toHaveCount(0);
  });

  test('a failed read shows the section with a retry', async ({ page }) => {
    await setupApiMocks(page);
    let fail = true;
    await serveSources(page, () =>
      fail ? { status: 500, json: { detail: 'boom' } } : { status: 200, json: SOURCES },
    );
    await page.goto('/runs/run-1');

    await page.getByRole('button', { name: /^Sources \(!\)/ }).click({ timeout: 30000 });
    await expect(page.getByText("Could not load the run's sources.")).toBeVisible();
    fail = false;
    await page.getByRole('button', { name: 'Retry' }).click();
    await expect(page.getByText('4f9c2a17be0d', { exact: true })).toBeVisible();
  });
});
