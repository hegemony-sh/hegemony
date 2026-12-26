// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Secret backends and file repositories show the outcome of their last
 * connection test: which ones fail and why, in the list and on the detail page.
 */

import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { createFileRepository } from './mocks/factories';
import type { SecretBackendInfo } from '../src/api/contract';

const NOW = new Date('2026-12-26T12:00:00Z');
const RECENT = '2026-12-26T11:50:00Z';

function backend(name: string, overrides: Partial<SecretBackendInfo>): SecretBackendInfo {
  return {
    id: `backend-${name}`,
    tag: name,
    scheme: name,
    name: `Backend ${name}`,
    type: 'vault_kv2',
    schema_type: 'vault_token',
    is_default: false,
    enabled: true,
    read_only: false,
    last_tested_at: RECENT,
    last_test_ok: true,
    last_test_error: null,
    ...overrides,
  };
}

test.describe('Connection health @smoke', () => {
  test.beforeEach(async ({ page }) => {
    await page.clock.setFixedTime(NOW);
  });

  test('secret backends show which ones fail and why', async ({ page }) => {
    await setupApiMocks(page, {
      secretBackends: [
        backend('works', { is_default: true }),
        backend('broken', { last_test_ok: false, last_test_error: 'permission denied' }),
        backend('stopped', { enabled: false, last_test_ok: false, last_test_error: 'gone' }),
        backend('added', { last_tested_at: null, last_test_ok: null }),
        backend('forgotten', { last_tested_at: '2026-12-20T12:00:00Z' }),
      ],
    });
    await page.goto('/settings/backends');

    const row = (name: string) => page.getByRole('row', { name: `Backend ${name}` });
    await expect(row('works')).toContainText('Healthy');
    await expect(row('works')).toContainText('Tested 10 min ago');
    await expect(row('broken')).toContainText('Failing');
    await expect(row('broken')).toContainText('permission denied');
    await expect(row('stopped')).toContainText('Disabled');
    await expect(row('stopped')).not.toContainText('gone');
    await expect(row('added')).toContainText('Not checked');
    await expect(row('forgotten').getByText('Tested 6d ago')).toHaveClass(/text-warning/);
    await expect(page.getByText('1 not checked · 1 disabled')).toBeVisible();

    await row('broken').click();
    await page.waitForURL('**/settings/backends/backend-broken');
    await expect(page.getByText('Failing', { exact: true })).toBeVisible();
    await expect(page.getByText('permission denied')).toBeVisible();
  });

  test('a manual test of a file repository updates its health', async ({ page }) => {
    await setupApiMocks(page, {
      fileRepositories: [
        createFileRepository({
          id: 'repo-team',
          name: 'Team Scratch',
          last_tested_at: RECENT,
          last_test_ok: false,
          last_test_error: 'Authentication failed (InvalidAccessKeyId)',
        }),
      ],
    });
    await page.goto('/settings/file-repositories');

    const row = page.getByRole('row', { name: 'Team Scratch' });
    await expect(row).toContainText('Failing');
    await expect(row).toContainText('Authentication failed (InvalidAccessKeyId)');

    await row.getByRole('link', { name: 'Team Scratch' }).click();
    await page.waitForURL('**/settings/file-repositories/repo-team');
    await expect(page.getByText('Failing', { exact: true })).toBeVisible();

    await page.getByRole('button', { name: 'Test Connection' }).click();
    await expect(page.getByText('Healthy', { exact: true })).toBeVisible();
    await expect(page.getByText('Authentication failed')).toHaveCount(0);
  });
});
