// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The registry extension's pages, drawn from its real declaration.
 *
 * The fixture is what GET /api/extensions serves for the registry
 * (extensions/registry/src/hegemony_registry/pages.py); a Python test keeps it
 * current. The API answers below have the shapes the registry's routes return.
 */

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import registry from './fixtures/registry-extension.json' with { type: 'json' };
import { setupApiMocks } from './mocks/api';

const NET = 'orgs/default/tools/net';
const DIGEST = `sha256:${'2'.repeat(64)}`;
const KEY_TAG = `sha256_${'c'.repeat(64)}`;

interface Calls {
  deletes: string[];
  uploads: { query: Record<string, string>; body: string }[];
  retention: { method: string; body: unknown }[];
}

function retention(rules: Record<string, number>) {
  return {
    ...rules,
    scope: 'platform',
    saved: false,
    cached_copies:
      "A copy nobody pulled or pushed for 30 days is deleted. Each image's newest copy always stays.",
    build_tags:
      "Run tags (run-…) pushed more than 30 days ago are deleted, and an image with them once it has no other tag. Each image's newest 10 run tags always stay. Tags people set are never deleted.",
    other_images:
      'Organization and global images are never deleted automatically; delete them on their repository pages.',
    rules_source: 'Defaults (no platform admin saved rules yet)',
    updated_at: null,
    updated_by: null,
    last_cleanup: 'Succeeded',
    last_cleanup_started_at: '2026-10-09T03:00:00Z',
    last_cleanup_finished_at: '2026-10-09T03:00:05Z',
    last_removed_images: 3,
    last_removed_tags: 5,
    last_freed_bytes: 9000,
    last_failed_deletes: 0,
    last_kept_for_runs: 1,
    last_kept_recently_pulled: 0,
    schedule: 'Daily, at the first maintenance tick a day after the last cleanup finished',
    next_cleanup_at: '2026-10-10T03:00:05Z',
    run_requested_at: null,
    can_manage: true,
  };
}

const namespaces = {
  registry_host: 'registry.hegemony.internal',
  namespaces: [
    {
      namespace: 'orgs/default',
      kind: 'organization',
      label: 'Default',
      repository_count: 1,
      size_bytes: 5000,
      can_manage: true,
    },
    {
      namespace: 'global',
      kind: 'global',
      label: 'Global',
      repository_count: 1,
      size_bytes: 3000000,
      can_manage: false,
    },
  ],
};

function repositories(namespace: string) {
  const own = namespace === 'orgs/default';
  const name = own ? NET : 'global/docker.io/library/alpine';
  const path = name.slice(namespace.length + 1);
  return {
    namespace,
    kind: own ? 'organization' : 'global',
    label: own ? 'Default' : 'Global',
    can_manage: own,
    items: [
      {
        name,
        namespace,
        path,
        origin: own
          ? { kind: 'image', upstream: null }
          : { kind: 'cache', upstream: 'docker.io/library/alpine' },
        tag_count: 1,
        size_bytes: own ? 5000 : 3000000,
        last_updated: '2026-10-01T10:00:00Z',
        pull_count: 2,
      },
    ],
  };
}

function tag(tagName: string) {
  return {
    repository: NET,
    namespace: 'orgs/default',
    can_manage: true,
    tag: tagName,
    digest: DIGEST,
    media_type: 'application/vnd.oci.image.manifest.v1+json',
    size_bytes: 5000,
    platforms: ['linux/amd64'],
    pushed_at: '2026-10-01T09:00:00Z',
    last_pulled_at: null,
    pull_count: 2,
    is_cache_key: false,
  };
}

async function mockRegistry(page: Page): Promise<Calls> {
  await setupApiMocks(page);
  const calls: Calls = { deletes: [], uploads: [], retention: [] };
  let rules: Record<string, number> = {
    cache_unused_days: 30,
    cache_keep_newest: 1,
    run_tags_max_age_days: 30,
    run_tags_keep_newest: 10,
  };
  const tags = ['1.0', '1.1'];
  // Registered after setupApiMocks, so these win.
  await page.route('**/api/extensions', (route) => route.fulfill({ json: { items: [registry] } }));
  await page.route('**/api/images/namespaces', (route) => route.fulfill({ json: namespaces }));
  await page.route('**/api/images/repositories?*', (route) => {
    const namespace = new URL(route.request().url()).searchParams.get('namespace')!;
    return route.fulfill({ json: repositories(namespace) });
  });
  await page.route('**/api/images/repository?*', (route) =>
    route.fulfill({
      json: {
        name: NET,
        namespace: 'orgs/default',
        path: 'tools/net',
        origin: { kind: 'image', upstream: null },
        size_bytes: 5000,
        last_updated: '2026-10-01T10:00:00Z',
        pull_count: 2,
        can_manage: true,
        tags: tags.map(tag),
      },
    }),
  );
  await page.route('**/api/images/repository/tag?*', async (route) => {
    const params = new URL(route.request().url()).searchParams;
    expect(route.request().method()).toBe('DELETE');
    expect(params.get('name')).toBe(NET);
    calls.deletes.push(params.get('tag')!);
    tags.splice(tags.indexOf(params.get('tag')!), 1);
    await route.fulfill({ status: 204 });
  });
  await page.route('**/api/images/transfers/upload?*', async (route) => {
    const request = route.request();
    calls.uploads.push({
      query: Object.fromEntries(new URL(request.url()).searchParams),
      body: request.postDataBuffer()?.toString() ?? '',
    });
    await route.fulfill({ status: 202, json: { id: 'transfer-1', status: 'queued' } });
  });
  await page.route('**/api/images/transfers', (route) =>
    route.fulfill({
      json: [
        {
          id: 'transfer-1',
          status: 'running',
          namespace: 'orgs/default',
          repository: NET,
          tag: '2.0',
          archive_name: 'net.tar',
          archive_bytes: 4096,
          digest: null,
          media_type: null,
          bytes_total: 4000,
          bytes_done: 1000,
          blobs_total: 3,
          blobs_done: 1,
          blobs_skipped: 0,
          percent: 25,
          notes: [],
          error: null,
          created_by: 'admin',
          created_at: '2026-10-07T08:00:00Z',
          started_at: '2026-10-07T08:00:01Z',
          finished_at: null,
        },
      ],
    }),
  );
  await page.route('**/api/images/retention', (route) => route.fulfill({ json: retention(rules) }));
  await page.route('**/api/platform/images/retention', async (route) => {
    const body = route.request().postDataJSON();
    calls.retention.push({ method: route.request().method(), body });
    rules = body;
    await route.fulfill({ json: { ...retention(rules), saved: true } });
  });
  await page.route('**/api/platform/images/retention/preview', (route) =>
    route.fulfill({
      json: {
        images: 1,
        tags: 2,
        frees_bytes: 3000000,
        repositories_scanned: 2,
        kept_for_runs: 0,
        kept_recently_pulled: 0,
        kept_without_times: 0,
        truncated: false,
        items: [
          {
            repository: 'orgs/default/docker.io/library/alpine',
            reference: DIGEST,
            digest: DIGEST,
            tags: `3.18, ${KEY_TAG}`,
            rule: 'cached copy',
            deletes: 'image',
            last_used_at: '2026-08-21T09:14:00Z',
            frees_bytes: 3000000,
          },
        ],
      },
    }),
  );
  await page.route('**/api/platform/images/retention/run', async (route) => {
    calls.retention.push({ method: route.request().method(), body: null });
    await route.fulfill({
      json: { ...retention(rules), run_requested_at: '2026-10-09T12:00:00Z' },
    });
  });
  return calls;
}

/** Records what a Copy button writes, without OS clipboard access. */
async function stubClipboard(page: Page): Promise<void> {
  await page.addInitScript(() => {
    Object.defineProperty(window, 'isSecureContext', { configurable: true, value: true });
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: async (text: string) => {
          (window as typeof window & { __copiedText?: string }).__copiedText = text;
        },
      },
    });
  });
}

function copiedText(page: Page) {
  return page.evaluate(() => (window as typeof window & { __copiedText?: string }).__copiedText);
}

test.describe('Registry extension pages', () => {
  // The sidebar collapses into a sheet below the desktop breakpoint.
  test.use({ viewport: { width: 1280, height: 900 } });

  test('Artifacts → Container Images leads from namespaces to tags', async ({ page }) => {
    await mockRegistry(page);
    await page.goto('/home');
    const nav = page.getByRole('navigation');
    await nav.getByRole('button', { name: /^Artifacts\b/ }).click();
    await nav.getByRole('link', { name: /^Container Images\b/ }).click();
    await page.waitForURL('**/x/registry/images');
    const main = page.getByRole('main');
    await expect(main.getByRole('heading', { name: 'Container Images', exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(main.getByRole('row', { name: /Global/ })).toBeVisible();

    await main.getByRole('cell', { name: 'Default', exact: true }).click();
    await page.waitForURL('**/x/registry/repositories?namespace=orgs%2Fdefault');
    // The organization's admin imports here; the global namespace is not theirs.
    await expect(main.getByRole('button', { name: 'Import image' })).toBeVisible();
    await expect(main.getByRole('button', { name: 'Imports' })).toBeVisible();
    await main
      .getByRole('row', { name: /tools\/net/ })
      .getByText('tools/net')
      .click();
    await page.waitForURL(`**/x/registry/repository?name=${encodeURIComponent(NET)}`);
    const row = main.getByRole('row', { name: /1\.0/ });
    await expect(row.getByRole('button', { name: 'Download' })).toBeVisible();
    await expect(row.getByRole('button', { name: 'Delete tag' })).toBeVisible();
    await expect(main.getByRole('button', { name: 'Delete repository' })).toBeVisible();

    await page.goto('/x/registry/repositories?namespace=global');
    await expect(main.getByRole('row', { name: /alpine/ })).toBeVisible({ timeout: 15000 });
    await expect(main.getByRole('button', { name: 'Import image' })).toHaveCount(0);
  });

  test('deleting a tag asks first and calls the organization route', async ({ page }) => {
    const calls = await mockRegistry(page);
    await page.goto(`/x/registry/repository?name=${encodeURIComponent(NET)}`);
    const row = page.getByRole('main').getByRole('row', { name: /1\.1/ });
    await row.getByRole('button', { name: 'Delete tag' }).click({ timeout: 15000 });
    const dialog = page.getByRole('alertdialog').or(page.getByRole('dialog'));
    await expect(dialog.getByText('Delete this tag?')).toBeVisible();
    await dialog.getByRole('button', { name: 'Delete tag', exact: true }).click();
    await expect(row).toHaveCount(0);
    expect(calls.deletes).toEqual(['1.1']);
  });

  test('a digest shows short in a table, whole on hover, and copies whole', async ({ page }) => {
    await stubClipboard(page);
    await mockRegistry(page);
    await page.goto(`/x/registry/repository?name=${encodeURIComponent(NET)}`);
    const row = page.getByRole('main').getByRole('row', { name: /1\.0/ });
    const short = row.getByText('sha256:222222222222…2222', { exact: true });
    await expect(short).toBeVisible({ timeout: 15000 });
    await expect(short).toHaveAttribute('title', DIGEST);
    await expect(row.getByText(DIGEST)).toHaveCount(0);
    await row.getByRole('button', { name: `Copy ${DIGEST}` }).click();
    await expect.poll(() => copiedText(page)).toBe(DIGEST);
  });

  test('the retention preview shortens key tags only', async ({ page }) => {
    await stubClipboard(page);
    await mockRegistry(page);
    await page.goto('/x/registry/retention-preview');
    const row = page.getByRole('main').getByRole('row', { name: /alpine/ });
    const tags = row.getByRole('cell').nth(1);
    await expect(tags).toContainText(`3.18, sha256_cccccccccccc…cccc`, { timeout: 15000 });
    await expect(tags.getByRole('button')).toHaveCount(1);
    await tags.getByRole('button', { name: `Copy ${KEY_TAG}` }).click();
    await expect.poll(() => copiedText(page)).toBe(KEY_TAG);
    // Paths are left whole.
    await expect(row.getByText('orgs/default/docker.io/library/alpine')).toBeVisible();
  });

  test('the retention rules open in their form, save, and the cleanup runs now', async ({
    page,
  }) => {
    const calls = await mockRegistry(page);
    await page.goto('/x/registry/images');
    const main = page.getByRole('main');
    await main.getByRole('button', { name: 'Retention' }).click({ timeout: 15000 });
    await page.waitForURL('**/x/registry/retention');
    await expect(main.getByText('A copy nobody pulled or pushed for 30 days')).toBeVisible();
    await expect(main.getByText('Succeeded')).toBeVisible();

    // The form opens with the rules in force.
    await main.getByRole('button', { name: 'Edit rules' }).click();
    await page.waitForURL('**/x/registry/retention-edit?*');
    const days = page.getByRole('spinbutton', {
      name: /^Delete a cached copy nobody used for/,
    });
    await expect(days).toHaveValue('30');
    await expect(
      page.getByRole('spinbutton', {
        name: /^Always keep the newest run tags/,
      }),
    ).toHaveValue('10');
    await days.fill('60');
    await page.getByRole('button', { name: 'Save' }).click();
    await page.waitForURL('**/x/registry/retention?*');
    expect(calls.retention[0]).toEqual({
      method: 'PUT',
      body: {
        cache_unused_days: 60,
        cache_keep_newest: 1,
        run_tags_max_age_days: 30,
        run_tags_keep_newest: 10,
      },
    });

    // Run now asks first, then asks the next maintenance tick.
    await main.getByRole('button', { name: 'Run now' }).click({ timeout: 15000 });
    const dialog = page.getByRole('alertdialog').or(page.getByRole('dialog'));
    await expect(dialog.getByText(/Run the cleanup now\?/)).toBeVisible();
    await dialog.getByRole('button', { name: 'Run now', exact: true }).click();
    await expect.poll(() => calls.retention.map((call) => call.method)).toEqual(['PUT', 'POST']);
  });

  test('an import uploads the archive and opens the imports', async ({ page }) => {
    const calls = await mockRegistry(page);
    await page.goto('/x/registry/import?namespace=orgs%2Fdefault');
    await page.getByRole('textbox', { name: /^Name/ }).fill('tools/net', { timeout: 15000 });
    await page.getByRole('textbox', { name: /^Tag/ }).fill('2.0');
    await page.getByLabel(/^Archive/).setInputFiles({
      name: 'net.tar',
      mimeType: 'application/x-tar',
      buffer: Buffer.from('tar bytes'),
    });
    await page.getByRole('button', { name: 'Import' }).click();
    await page.waitForURL('**/x/registry/transfers?*');
    expect(calls.uploads).toEqual([
      { query: { path: 'tools/net', tag: '2.0', filename: 'net.tar' }, body: 'tar bytes' },
    ]);
    const running = page.getByRole('main').getByRole('row', { name: /tools\/net/ });
    await expect(running.getByText('running')).toBeVisible();
    await expect(running.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '25');
  });
});
