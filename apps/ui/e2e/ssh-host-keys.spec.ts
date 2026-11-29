// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks, type MockApiOptions } from './mocks/api';
import {
  createDevice,
  createFlow,
  createSshHostKey,
  createSshHostKeyRefusal,
} from './mocks/factories';

const SETTINGS_PATH = '/settings/ssh-host-keys';
const NEW_KEY = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPinnedKeyFromTheConsole0123456789abcdef';

/** Fresh fixtures per test: the mocks mutate the arrays they are given. */
function keysFixture() {
  return [
    createSshHostKey({
      id: 'key-r1',
      host: 'r1.example.net',
      port: 22,
      fingerprint: 'SHA256:r1LearnedFingerprint',
      learned_run_id: 'run-7',
    }),
    createSshHostKey({
      id: 'key-bastion',
      host: 'bastion.example.net',
      port: 2222,
      key_type: 'ecdsa-sha2-nistp256',
      fingerprint: 'SHA256:bastionPinnedFingerprint',
      source: 'pinned',
      learned_run_id: null,
      created_by: 'admin@example.com',
      comment: 'Checked on the console',
    }),
  ];
}

async function openSettings(page: Page, options: MockApiOptions = {}) {
  await setupApiMocks(page, { sshHostKeys: keysFixture(), ...options });
  await page.goto(SETTINGS_PATH);
  await page.waitForURL(`**${SETTINGS_PATH}`);
  await expect(page.getByRole('heading', { name: 'SSH Host Keys', exact: true })).toBeVisible({
    timeout: 15000,
  });
}

function keyRow(page: Page, fingerprint: string) {
  return page.getByRole('row').filter({ hasText: fingerprint });
}

test.describe('SSH host keys settings page @smoke', () => {
  test('the Settings tile leads to the trusted keys and the mode', async ({ page }) => {
    await setupApiMocks(page, { sshHostKeys: keysFixture() });
    await page.goto('/settings');
    await page.waitForURL('**/settings');
    await page
      .getByRole('main')
      .getByRole('link', { name: /^SSH Host Keys\b/ })
      .click();
    await page.waitForURL(`**${SETTINGS_PATH}`);

    await expect(keyRow(page, 'SHA256:r1LearnedFingerprint')).toContainText('r1.example.net');
    await expect(keyRow(page, 'SHA256:r1LearnedFingerprint')).toContainText('Learned');
    await expect(
      keyRow(page, 'SHA256:r1LearnedFingerprint').getByRole('link', { name: 'run' }),
    ).toHaveAttribute('href', '/runs/run-7');
    await expect(keyRow(page, 'SHA256:bastionPinnedFingerprint')).toContainText('2222');
    await expect(keyRow(page, 'SHA256:bastionPinnedFingerprint')).toContainText('Pinned');
    await expect(keyRow(page, 'SHA256:bastionPinnedFingerprint')).toContainText(
      'Checked on the console',
    );
    await expect(page.getByRole('combobox', { name: 'Host key checking mode' })).toHaveText(
      'Learn on first contact (default)',
    );
  });

  test('pinning a key adds it, and the same key twice is refused', async ({ page }) => {
    await openSettings(page);

    await page.getByRole('button', { name: 'Pin Key' }).click();
    const dialog = page.getByRole('dialog', { name: 'Pin SSH Host Key' });
    await dialog.getByLabel(/^Host/).fill('R2.Example.net');
    await dialog.getByLabel('Port').fill('830');
    await dialog.getByLabel(/^Public key/).fill(`${NEW_KEY} root@r2`);
    await dialog.getByLabel('Comment').fill('Read from the console');
    await dialog.getByRole('button', { name: 'Pin Key' }).click();
    await expect(dialog).toHaveCount(0);

    const row = page.getByRole('row').filter({ hasText: 'r2.example.net' });
    await expect(row).toContainText('830');
    await expect(row).toContainText('Pinned');
    await expect(row).toContainText('Read from the console');

    await page.getByRole('button', { name: 'Pin Key' }).click();
    await dialog.getByLabel(/^Host/).fill('r2.example.net');
    await dialog.getByLabel('Port').fill('830');
    await dialog.getByLabel(/^Public key/).fill(NEW_KEY);
    await dialog.getByRole('button', { name: 'Pin Key' }).click();
    await expect(dialog.getByRole('alert')).toContainText(
      'r2.example.net:830 already trusts this key',
    );
  });

  test('forgetting a key asks first and says what the next connection does', async ({ page }) => {
    await openSettings(page);

    await keyRow(page, 'SHA256:r1LearnedFingerprint')
      .getByRole('button', { name: /^Forget/ })
      .click();
    const confirm = page.getByRole('dialog', { name: 'Forget Host Key' });
    await expect(confirm).toContainText('SHA256:r1LearnedFingerprint for r1.example.net:22');
    await expect(confirm).toContainText('The next step that connects trusts whatever key');
    await confirm.getByRole('button', { name: 'Forget' }).click();

    await expect(keyRow(page, 'SHA256:r1LearnedFingerprint')).toHaveCount(0);
    await expect(keyRow(page, 'SHA256:bastionPinnedFingerprint')).toHaveCount(1);
  });

  test('the mode changes to strict, and switching checks off needs a confirmation', async ({
    page,
  }) => {
    await openSettings(page);
    const mode = page.getByRole('combobox', { name: 'Host key checking mode' });
    const save = page.getByRole('button', { name: 'Save Mode' });
    await expect(save).toBeDisabled();

    await mode.click();
    await page.getByRole('option', { name: 'Stored keys only' }).click();
    await expect(page.getByText('Pin a host’s key before its first run.')).toBeVisible();
    await save.click();
    await expect(save).toBeDisabled();
    await expect(mode).toHaveText('Stored keys only');

    await mode.click();
    await page.getByRole('option', { name: 'Off (no check)' }).click();
    await save.click();
    const confirm = page.getByRole('dialog', { name: 'Switch Host Key Checks Off' });
    await expect(confirm).toContainText('Steps will accept any SSH host key');
    await confirm.getByRole('button', { name: 'Switch Off' }).click();
    await expect(page.getByRole('status')).toContainText('Host key checks are off');
  });

  test('a strict organization without keys says steps are refused', async ({ page }) => {
    await openSettings(page, { sshHostKeys: [], sshHostKeyMode: 'strict' });
    await expect(page.getByText('No trusted host keys')).toBeVisible();
    await expect(
      page.getByText('Steps are refused for every host until you pin its key.'),
    ).toBeVisible();
  });
});

test.describe('A changed SSH host key', () => {
  function refusalFixture() {
    return [
      createSshHostKeyRefusal({
        id: 'refused-r1',
        host: 'r1.example.net',
        port: 22,
        fingerprint: 'SHA256:r1RebuiltFingerprint',
        run_id: 'run-9',
        step_id: 'collect',
      }),
    ];
  }

  test('a member accepts the key a host was refused for', async ({ page }) => {
    await openSettings(page, { sshHostKeyRefusals: refusalFixture() });

    const refused = page.getByRole('row').filter({ hasText: 'SHA256:r1RebuiltFingerprint' });
    await expect(refused).toContainText('r1.example.net:22');
    await expect(refused.getByRole('link', { name: /run/ })).toHaveAttribute('href', '/runs/run-9');

    await refused
      .getByRole('button', { name: 'Accept the new host key of r1.example.net:22' })
      .click();
    const confirm = page.getByRole('dialog', { name: 'Accept New Host Key' });
    await expect(confirm).toContainText(
      'Trust SHA256:r1RebuiltFingerprint for r1.example.net:22 in place of SHA256:r1LearnedFingerprint',
    );
    await confirm.getByRole('button', { name: 'Accept Key' }).click();

    await expect(page.getByRole('heading', { name: 'Refused Keys' })).toHaveCount(0);
    await expect(keyRow(page, 'SHA256:r1LearnedFingerprint')).toHaveCount(0);
    await expect(keyRow(page, 'SHA256:r1RebuiltFingerprint')).toContainText('Accepted');
  });

  test('in strict mode, a member who may not pin keys cannot accept one', async ({ page }) => {
    await setupApiMocks(page, {
      sshHostKeys: keysFixture(),
      sshHostKeyMode: 'strict',
      sshHostKeyRefusals: refusalFixture(),
    });
    await page.route('**/api/auth/capabilities', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          items: [
            {
              method: 'POST',
              path: '/ssh-host-keys',
              policy: 'admin',
              allowed: false,
              scope: 'org',
            },
          ],
        },
      });
    });
    await page.goto(SETTINGS_PATH);

    const refused = page.getByRole('row').filter({ hasText: 'SHA256:r1RebuiltFingerprint' });
    await expect(
      refused.getByRole('button', { name: 'Accept the new host key of r1.example.net:22' }),
    ).toBeDisabled({ timeout: 15000 });
  });

  test('an admin exempts a host from its trusted key, and removes the exemption', async ({
    page,
  }) => {
    await openSettings(page);
    await expect(page.getByText('No host is exempt.')).toBeVisible();

    await keyRow(page, 'SHA256:r1LearnedFingerprint')
      .getByRole('button', { name: 'Exempt r1.example.net:22 from the host key check' })
      .click();
    const confirm = page.getByRole('dialog', { name: 'Exempt Host from the Key Check' });
    await expect(confirm).toContainText(
      'Steps will accept whatever key r1.example.net:22 presents',
    );
    await confirm.getByRole('button', { name: 'Exempt Host' }).click();

    await expect(keyRow(page, 'SHA256:r1LearnedFingerprint')).toContainText('Exempt');
    await expect(
      keyRow(page, 'SHA256:r1LearnedFingerprint').getByRole('button', { name: /^Exempt / }),
    ).toHaveCount(0);
    const exempt = page.getByRole('row').filter({ hasText: 'r1.example.net:22' });
    await exempt.getByRole('button', { name: 'Remove the exemption of r1.example.net:22' }).click();
    await page
      .getByRole('dialog', { name: 'Remove Exemption' })
      .getByRole('button', { name: 'Remove' })
      .click();
    await expect(page.getByText('No host is exempt.')).toBeVisible();
  });

  test('the run event of a refused host offers to accept its new key', async ({ page }) => {
    const runId = '99999999-9999-9999-9999-999999999999';
    const flowId = 'flow-host-keys';
    const event = {
      id: 'evt-refused',
      run_id: runId,
      step_run_id: 'sr-collect',
      step_id: 'collect',
      phase: 'IMPLEMENTATION',
      kind: 'progress',
      target_role: null,
      device_id: null,
      ts: '2026-10-16T14:57:11Z',
      seq: 1,
      message:
        'SSH host key check refused r1.example.net:22 (4 connections): The SSH host key of r1.example.net:22 does not match.',
      attrs: {
        milestone: 'host_key_refused',
        host: 'r1.example.net',
        port: 22,
        connections: 4,
        trusted_fingerprints: ['SHA256:r1LearnedFingerprint'],
        presented_fingerprint: 'SHA256:r1RebuiltFingerprint',
      },
    };
    await setupApiMocks(page, {
      flows: [createFlow({ id: flowId, name: 'Collect OSPF neighbors' })],
      sshHostKeys: keysFixture(),
      sshHostKeyRefusals: refusalFixture(),
    });
    await page.route(/\/api\/bff\/runs\/.*\/events\/stream/, (route) =>
      route.fulfill({
        status: 200,
        contentType: 'text/event-stream',
        body: `event: connected\ndata: ${JSON.stringify({ run_id: runId })}\n\n`,
      }),
    );
    await page.route('**/api/auth/bff/ticket', (route) =>
      route.fulfill({ status: 200, json: { ticket: 'e2e-test-ticket', expires_in: 30 } }),
    );
    await page.route(`**/api/runs/${runId}`, (route) =>
      route.fulfill({
        status: 200,
        json: {
          run: {
            id: runId,
            name: 'host-key-run',
            status: 'FAILED',
            flow_id: flowId,
            flow_name: 'Collect OSPF neighbors',
            flow_definition_version: 1,
            flow_definition_id: flowId,
            display_targets_json: { primary: ['r1'] },
            params_json: null,
            related_targets_json: null,
            started_at: '2026-10-16T14:57:10Z',
            finished_at: '2026-10-16T14:57:12Z',
            duration: 2,
            created_at: '2026-10-16T14:57:10Z',
            updated_at: '2026-10-16T14:57:12Z',
          },
          step_runs: [
            {
              id: 'sr-collect',
              run_id: runId,
              step_id: 'collect',
              name: 'Collect OSPF neighbors',
              tags: { phase: 'IMPLEMENTATION' },
              handler: 'netcli.collect_evidence',
              sequence: 1,
              status: 'FAILED',
              started_at: '2026-10-16T14:57:11Z',
              finished_at: '2026-10-16T14:57:12Z',
              attempt: 1,
              max_attempts: 1,
              error: 'Failed on: r1',
              result_json: null,
            },
          ],
          events: [event],
          artifacts: [],
          approvals: [],
        },
      }),
    );
    await page.route(`**/api/runs/${runId}/events*`, (route) =>
      route.fulfill({
        status: 200,
        json: {
          events:
            new URL(route.request().url()).searchParams.get('output') === 'only' ? [] : [event],
          next_seq: null,
          has_more: false,
        },
      }),
    );
    await page.route(`**/api/runs/${runId}/monitors`, (route) =>
      route.fulfill({ status: 200, json: { monitors: [], total: 0 } }),
    );
    await page.route(`**/api/runs/${runId}/approvals`, (route) =>
      route.fulfill({ status: 200, json: [] }),
    );

    await page.goto(`/runs/${runId}`);
    await expect(page.getByText('host-key-run')).toBeVisible({ timeout: 15000 });
    await page.getByRole('tab', { name: /events/i }).click();
    await page
      .getByRole('button', { name: 'Accept the new host key of r1.example.net:22' })
      .click();
    const confirm = page.getByRole('dialog', { name: 'Accept New Host Key' });
    await expect(confirm).toContainText('in place of SHA256:r1LearnedFingerprint');
    await confirm.getByRole('button', { name: 'Accept Key' }).click();
    await expect(
      page.getByText('Trusting SHA256:r1RebuiltFingerprint for r1.example.net:22'),
    ).toBeVisible();
  });
});

test.describe('SSH host keys on the device page', () => {
  function deviceBehindBastion() {
    return createDevice({
      id: 'r1',
      name: 'r1',
      mgmt_host: 'R1.example.net',
      mgmt_port: 22,
      access_config: {
        ssh: { username_ref: 'user', password_ref: 'pass' },
        jump_host: { host: 'bastion.example.net', port: 22, username_ref: 'jump' },
      },
    });
  }

  test('both hops show their keys, and a key is pinned for the hop', async ({ page }) => {
    await setupApiMocks(page, { devices: [deviceBehindBastion()], sshHostKeys: keysFixture() });
    await page.goto('/devices/r1');
    const card = page.getByTestId('device-host-keys-card');
    await expect(card).toBeVisible({ timeout: 15000 });

    // The device's stored key; the host matches whatever case the device uses.
    const device = card.getByRole('region', { name: 'Device host keys' });
    await expect(device).toContainText('R1.example.net:22');
    await expect(device).toContainText('SHA256:r1LearnedFingerprint');
    await expect(device).toContainText('Learned');

    // The bastion's pinned key is for port 2222; the device dials it on 22.
    const jump = card.getByRole('region', { name: 'Jump host host keys' });
    await expect(jump).toContainText('bastion.example.net:22');
    await expect(jump).not.toContainText('SHA256:bastionPinnedFingerprint');
    await expect(jump).toContainText('No key is stored yet.');

    await jump.getByRole('button', { name: 'Pin Key' }).click();
    const dialog = page.getByRole('dialog', { name: 'Pin SSH Host Key' });
    await expect(dialog.getByLabel(/^Host/)).toHaveValue('bastion.example.net');
    await expect(dialog.getByLabel(/^Host/)).toBeDisabled();
    await expect(dialog.getByLabel('Port')).toHaveValue('22');
    await dialog.getByLabel(/^Public key/).fill(NEW_KEY);
    await dialog.getByRole('button', { name: 'Pin Key' }).click();
    await expect(dialog).toHaveCount(0);
    await expect(jump).toContainText('Pinned');
    await expect(jump).not.toContainText('No key is stored yet.');
  });

  test('forgetting the device key leaves the hop to learn again', async ({ page }) => {
    await setupApiMocks(page, { devices: [deviceBehindBastion()], sshHostKeys: keysFixture() });
    await page.goto('/devices/r1');
    const device = page.getByRole('region', { name: 'Device host keys' });
    await expect(device).toContainText('SHA256:r1LearnedFingerprint', { timeout: 15000 });

    await device.getByRole('button', { name: /^Forget/ }).click();
    await page
      .getByRole('dialog', { name: 'Forget Host Key' })
      .getByRole('button', { name: 'Forget' })
      .click();
    await expect(device).toContainText('No key is stored yet.');
  });

  test('the card is hidden from users who may not list host keys', async ({ page }) => {
    await setupApiMocks(page, { devices: [deviceBehindBastion()], sshHostKeys: keysFixture() });
    await page.route('**/api/auth/capabilities', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          items: [
            {
              method: 'GET',
              path: '/ssh-host-keys',
              policy: 'viewer',
              allowed: false,
              scope: 'org',
            },
          ],
        },
      });
    });
    await page.goto('/devices/r1');
    await expect(page.getByText('Connection', { exact: true })).toBeVisible({ timeout: 15000 });
    await expect(page.getByTestId('device-host-keys-card')).toHaveCount(0);
  });
});
