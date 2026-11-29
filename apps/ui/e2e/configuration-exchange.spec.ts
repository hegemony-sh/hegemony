// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';

/**
 * Smoke coverage for the unified Configuration Exchange admin page (techspec §0).
 *
 * Backend interactions are mocked via Playwright routing (`/api/config-exchange/*`).
 */
test.describe('Configuration Exchange @smoke', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);

    // Mock the projection endpoint with a single recent operation so the
    // history table renders something.
    await page.route('**/api/config-exchange/projection*', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          items: [
            {
              correlation_id: 'cx-test-001',
              operation: 'export',
              scope: 'platform',
              layout: 'single_yaml',
              transport: 'download',
              trigger_source: 'manual',
              actor: 'dev',
              actor_kind: 'user',
              status: 'SUCCESS',
              started_at: '2026-05-01T12:00:00Z',
              finished_at: '2026-05-01T12:00:01Z',
              duration_ms: 1234,
              counts_json: {},
              git_repo_id: null,
              git_branch: null,
              git_path: null,
              source_sha: null,
              result_sha: null,
              profile_id: null,
              flow_id: null,
              native_record_kind: 'legacy',
              native_record_id: null,
            },
          ],
          next_cursor: null,
        },
      });
    });

    // Dispatch endpoint returns a tiny YAML body for export, JSON for import.
    await page.route('**/api/config-exchange/operations', async (route) => {
      const body = route.request().postDataJSON() as Record<string, unknown> | undefined;
      const operation = body?.operation;
      if (operation === 'export') {
        await route.fulfill({
          status: 200,
          contentType: 'application/x-yaml',
          body: '# mock export\nkey: value\n',
        });
      } else {
        await route.fulfill({
          status: 200,
          json: {
            plan_id: '00000000-0000-0000-0000-000000000000',
            correlation_id: 'cx-import-001',
            status: 'CONSUMED',
            counts: { created: 0, updated: 0, skipped: 0, errors: 0 },
            summary: {},
            warnings: [],
          },
        });
      }
    });
  });

  test('renders the page and shows projection rows', async ({ page }) => {
    await page.goto('/settings/configuration-exchange');

    await expect(
      page.getByRole('heading', { level: 1, name: 'Configuration Exchange' }),
    ).toBeVisible({ timeout: 15000 });

    // Tabs are present.
    await expect(page.getByRole('tab', { name: 'Platform<>YAML' })).toBeVisible();
    await expect(page.getByRole('tab', { name: 'Org→Org' })).toBeVisible();
    await expect(page.getByRole('tab', { name: 'Platform→Git' })).toBeVisible();
    await expect(page.getByRole('tab', { name: 'Flows<>Git' })).toBeVisible();
    await expect(page.getByRole('tab', { name: 'Operations History' })).toBeVisible();

    // Switch to history and verify the mocked row.
    await page.getByRole('tab', { name: 'Operations History' }).click();
    await expect(page.getByRole('cell', { name: 'cx-test-001' })).toHaveCount(0); // correlation_id not shown
    await expect(page.getByText('SUCCESS')).toBeVisible();
  });

  test('upload tab import dispatches an import', async ({ page }) => {
    await page.goto('/settings/configuration-exchange');

    await page.getByRole('tab', { name: 'Platform<>YAML' }).click();
    await page.getByRole('tab', { name: 'Upload' }).click();

    await page.getByLabel('YAML content').fill('foo: bar');

    const requestPromise = page.waitForRequest(
      (req) => req.url().includes('/api/config-exchange/operations') && req.method() === 'POST',
    );
    await page.getByRole('button', { name: 'Import' }).click();
    const request = await requestPromise;
    const payload = request.postDataJSON() as Record<string, unknown>;
    expect(payload.operation).toBe('import');
    expect(payload.transport).toBe('upload');
    expect(payload.layout).toBe('single_yaml');
    expect(payload.yaml_content).toContain('foo: bar');
  });

  test('org to org tab previews and copies the picked flows', async ({ page }) => {
    const org = (id: string, slug: string, name: string) => ({
      id,
      slug,
      name,
      description: null,
      is_active: true,
      is_shared: false,
      created_at: '2026-05-01T12:00:00Z',
      updated_at: null,
      member_count: 0,
    });
    await page.route('**/api/orgs', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          items: [
            org('00000000-0000-0000-0000-00000000000a', 'staging', 'Staging'),
            org('00000000-0000-0000-0000-00000000000b', 'production', 'Production'),
          ],
        },
      });
    });
    await page.route('**/api/config-exchange/transfer/flows*', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          organization: 'staging',
          flows: [
            { name: 'backup-configs', description: 'Nightly backup' },
            { name: 'upgrade-switch', description: null },
          ],
        },
      });
    });
    await page.route('**/api/config-exchange/transfer/bundle', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          source_organization: 'staging',
          target_organization: 'production',
          yaml_content: 'organization: production\nflows: []\n',
          items: [
            { section: 'flows', name: 'backup-configs', reason: 'selected' },
            { section: 'variables', name: 'BACKUP_PATH', reason: 'required' },
          ],
          warnings: ["Secrets are not copied. These must exist in 'production': vault://x"],
        },
      });
    });
    await page.route('**/api/config-exchange/operations', async (route) => {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      const counts = { created: 2, updated: 0, skipped: 0, errors: 0 };
      const summary = {
        flows: { created: 1, updated: 0, skipped: 0, errors: 0 },
        variables: { created: 1, updated: 0, skipped: 0, errors: 0 },
      };
      const common = {
        plan_id: '00000000-0000-0000-0000-000000000001',
        correlation_id: 'cx-transfer-001',
        counts,
        summary,
      };
      await route.fulfill({
        status: 200,
        json:
          body.operation === 'plan'
            ? {
                ...common,
                content_sha256: 'abc',
                expires_at: '2026-05-01T13:00:00Z',
                layout: 'single_yaml',
                transport: 'inline',
                scope: 'platform',
                diffs: {},
                conflicts: [],
                destructive_count: 0,
                requires_destructive_confirmation: false,
                status: 'PENDING',
              }
            : { ...common, status: 'CONSUMED', warnings: [] },
      });
    });

    await page.goto('/settings/configuration-exchange?tab=transfer');

    await page.getByLabel('Copy from').click();
    await page.getByRole('option', { name: 'Staging (staging)' }).click();
    await page.getByLabel('Copy to').click();
    // The source is not offered as its own target.
    await expect(page.getByRole('option', { name: 'Staging (staging)' })).toHaveCount(0);
    await page.getByRole('option', { name: 'Production (production)' }).click();

    await page.getByLabel(/^backup-configs/).click();

    const bundleRequest = page.waitForRequest('**/api/config-exchange/transfer/bundle');
    const planRequest = page.waitForRequest(
      (req) =>
        req.url().includes('/api/config-exchange/operations') &&
        (req.postDataJSON() as Record<string, unknown>).operation === 'plan',
    );
    await page.getByRole('button', { name: 'Preview Changes' }).click();
    expect((await bundleRequest).postDataJSON()).toEqual({
      source_organization: 'staging',
      target_organization: 'production',
      flows: ['backup-configs'],
      include_attached: false,
      include_targets: false,
    });
    expect(((await planRequest).postDataJSON() as Record<string, unknown>).yaml_content).toContain(
      'organization: production',
    );

    await expect(page.getByText('From staging to production')).toBeVisible();
    await expect(page.getByText('BACKUP_PATH')).toBeVisible();
    await expect(page.getByText(/Secrets are not copied/)).toBeVisible();

    const applyRequest = page.waitForRequest(
      (req) =>
        req.url().includes('/api/config-exchange/operations') &&
        (req.postDataJSON() as Record<string, unknown>).operation === 'apply',
    );
    await page.getByRole('button', { name: 'Copy', exact: true }).click();
    expect(((await applyRequest).postDataJSON() as Record<string, unknown>).plan_id).toBe(
      '00000000-0000-0000-0000-000000000001',
    );
    await expect(page.getByText('Import Successful')).toBeVisible();
  });
});
