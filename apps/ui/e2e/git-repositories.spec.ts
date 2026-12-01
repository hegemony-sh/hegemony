// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import type { CapabilityItem } from '../src/api/contract';

async function openGitRepositoriesPage(page: Page) {
  await page.goto('/git-repositories');
  await page.waitForURL('**/git-repositories');
  await expect(page.getByRole('heading', { name: 'Git Repositories', level: 1 })).toBeVisible({
    timeout: 15000,
  });
}

test.describe('Git Repositories Page @smoke', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('highlights only Git Repositories in the sidebar', async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await openGitRepositoriesPage(page);

    await expect(page.getByRole('link', { name: /^Git Repositories\b/ })).toHaveAttribute(
      'aria-current',
      'page',
    );
    await expect(page.getByRole('link', { name: /^Settings\b/ })).not.toHaveAttribute(
      'aria-current',
      'page',
    );
  });

  test('sidebar keeps Git Repositories directly after File Repositories', async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await openGitRepositoriesPage(page);

    const fileReposLink = page.getByRole('link', { name: /^File Repositories\b/ });
    const gitReposLink = page.getByRole('link', { name: /^Git Repositories\b/ });

    await expect(fileReposLink).toBeVisible();
    await expect(gitReposLink).toBeVisible();

    // Assert true adjacency in the navigation list — not just relative vertical
    // position — so a regression that inserts an unrelated nav item between
    // them will fail the test.
    const navLabels = await page
      .getByRole('navigation')
      .getByRole('link')
      .evaluateAll((links) => links.map((link) => link.textContent?.trim() ?? ''));

    const fileReposIndex = navLabels.findIndex((label) => label.startsWith('File Repositories'));
    const gitReposIndex = navLabels.findIndex((label) => label.startsWith('Git Repositories'));

    expect(fileReposIndex).toBeGreaterThanOrEqual(0);
    expect(gitReposIndex).toBe(fileReposIndex + 1);
  });

  test('displays git repositories list', async ({ page }) => {
    await openGitRepositoriesPage(page);
    await expect(page.getByText('Infra Configs')).toBeVisible();
    await expect(page.getByText('Lab Backups')).toBeVisible();
  });

  test('shows repository URLs', async ({ page }) => {
    await openGitRepositoriesPage(page);
    await expect(page.getByText('git@github.com:org/infra-configs.git')).toBeVisible();
    await expect(page.getByText('https://github.com/org/lab-backups.git')).toBeVisible();
  });

  test('shows branch information', async ({ page }) => {
    await openGitRepositoriesPage(page);
    await expect(page.getByText('main')).toBeVisible();
    await expect(page.getByText('develop')).toBeVisible();
  });

  test('can open add repository dialog', async ({ page }) => {
    await openGitRepositoriesPage(page);

    await page.getByRole('button', { name: /Add/i }).click();

    // Dialog should be visible with form fields
    await expect(page.getByLabel(/Name/)).toBeVisible();
    await expect(page.getByLabel(/URL/i)).toBeVisible();
  });

  test('shows secrets in git auth variable picker', async ({ page }) => {
    await openGitRepositoriesPage(page);

    await page.getByRole('button', { name: /Add/i }).click();
    await page.waitForURL('**/git-repositories/new');

    await page.getByRole('combobox', { name: 'Authentication' }).click();
    await page.getByRole('option', { name: 'HTTPS token' }).click();
    await expect(page.getByLabel('Auth Secret Reference')).toBeVisible();

    await page.getByLabel('Insert variable').click();

    const picker = page.locator('[data-slot="sheet-content"]');
    await expect(picker.getByText('Secrets')).toBeVisible({ timeout: 5000 });
    await picker.getByText('Secrets').click();
    await expect(picker.getByText('device_ssh')).toBeVisible();
    await picker.getByText('device_ssh').click();

    const usernameSecret = page.getByRole('option', {
      name: /secret\('vault:\/\/ssh\/admin\/username'\)/,
    });
    await expect(usernameSecret).toBeVisible();
    await usernameSecret.click();

    await expect(page.getByLabel('Auth Secret Reference')).toHaveValue(
      "{{ secret('vault://ssh/admin/username') }}",
    );
  });

  test('shows empty state when no repositories', async ({ page }) => {
    await setupApiMocks(page, { gitRepositories: [] });
    await openGitRepositoriesPage(page);

    await expect(page.getByText(/No Git repositories/i)).toBeVisible();
  });

  test('browse Refresh asks the server to fetch the branch again', async ({ page }) => {
    const treeRequests: URL[] = [];
    page.on('request', (request) => {
      if (/\/api\/git-repositories\/[^/?]+\/tree/.test(request.url())) {
        treeRequests.push(new URL(request.url()));
      }
    });

    await page.goto('/git-repositories/gitrepo-1/browse');
    await expect(page.getByText('README.md')).toBeVisible({ timeout: 15000 });
    expect(treeRequests.every((url) => !url.searchParams.has('refresh'))).toBe(true);

    await page.getByRole('button', { name: 'Refresh' }).click();

    await expect
      .poll(() => treeRequests.some((url) => url.searchParams.get('refresh') === 'true'))
      .toBe(true);
    await expect(page.getByText('README.md')).toBeVisible();
  });

  test('a slow Refresh reply does not overwrite a folder opened meanwhile', async ({ page }) => {
    let releaseRefresh: () => void = () => {};
    const refreshHeld = new Promise<void>((resolve) => {
      releaseRefresh = resolve;
    });
    await page.route(/\/api\/git-repositories\/[^/?]+\/tree\?.*refresh=true/, async (route) => {
      await refreshHeld;
      await route.fulfill({
        status: 200,
        json: {
          path: '',
          entries: [{ name: 'README.md', path: 'README.md', type: 'file', size_bytes: 128 }],
        },
      });
    });

    await page.goto('/git-repositories/gitrepo-1/browse');
    await expect(page.getByText('README.md')).toBeVisible({ timeout: 15000 });

    const refreshReply = page.waitForResponse((r) => r.url().includes('refresh=true'));
    await page.getByRole('button', { name: 'Refresh' }).click();
    await page.getByRole('button', { name: 'flows' }).click();
    await expect(page.getByText('example.yaml')).toBeVisible();

    releaseRefresh();
    await refreshReply;

    await expect(page.getByText('example.yaml')).toBeVisible();
    await expect(page.getByText('README.md')).toHaveCount(0);
  });
});

test.describe('Git Repositories in the sidebar follows the right to add one', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
    await page.setViewportSize({ width: 1280, height: 900 });
  });

  /** The sidebar once the File Repositories entry, which every member sees, is in. */
  async function openSidebar(page: Page) {
    await page.goto('/home');
    const nav = page.getByRole('navigation');
    await expect(nav.getByRole('link', { name: /^File Repositories\b/ })).toBeVisible({
      timeout: 15000,
    });
    return nav;
  }

  test('an editor or admin, who may add a repository, sees it', async ({ page }) => {
    // The default capabilities mock allows every route.
    const nav = await openSidebar(page);
    await expect(nav.getByRole('link', { name: /^Git Repositories\b/ })).toHaveCount(1);
  });

  test('an operator, who may not, does not see it', async ({ page }) => {
    const denied: CapabilityItem[] = [
      { method: 'POST', path: '/git-repositories', policy: 'editor', allowed: false, scope: 'org' },
    ];
    await page.route('**/api/auth/capabilities', async (route) => {
      if (route.request().method() !== 'GET') {
        await route.fallback();
        return;
      }
      await route.fulfill({ status: 200, json: { items: denied } });
    });
    const nav = await openSidebar(page);
    await expect(nav.getByRole('link', { name: /^Git Repositories\b/ })).toHaveCount(0);
  });
});
