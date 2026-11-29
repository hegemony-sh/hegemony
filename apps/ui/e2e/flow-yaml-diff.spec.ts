// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { Page } from '@playwright/test';
import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';

/**
 * The YAML tab of the flow editor marks what the saved draft changes compared
 * with the last committed version, and stops marking once they are the same.
 */

const COMMITTED_YAML = `schema_version: 4
flows:
  - name: Pre-change checks
    description: Verify device health before a change window
    concurrency: 5
    on_failure: stop
    nodes:
      - id: start
        type: start
      - id: collect_facts
        type: step
        name: Collect facts
        handler: ansible.playbook
        params:
          playbook: facts.yml
          timeout_seconds: 300
      - id: check_bgp
        type: step
        name: Check BGP sessions
        handler: netmiko.command
        params:
          command: show bgp summary
          expect: Established
          retries: 1
      - id: done
        type: terminal
        status: success
    edges:
      - from: start
        to: collect_facts
      - from: collect_facts
        to: check_bgp
      - from: check_bgp
        to: done
`;

// Two changed places: one line replaced, and one line replaced plus one added.
const DRAFT_YAML = COMMITTED_YAML.replace('timeout_seconds: 300', 'timeout_seconds: 600').replace(
  '          retries: 1\n',
  '          retries: 3\n          delay_seconds: 10\n',
);

async function openYamlTab(page: Page, draftYaml: string) {
  await setupApiMocks(page);
  await page.route('**/api/flows/*/versioning-info', (route) =>
    route.fulfill({
      status: 200,
      json: {
        committed_version: 3,
        draft_hash: draftYaml === COMMITTED_YAML ? 'committed-hash' : 'draft-hash',
        committed_hash: 'committed-hash',
        draft_updated_at: '2026-01-15T10:30:00Z',
        is_dirty: draftYaml !== COMMITTED_YAML,
      },
    }),
  );
  await page.route('**/api/flows/*/yaml-preview*', (route) => {
    const version = new URL(route.request().url()).searchParams.get('version');
    return route.fulfill({
      status: 200,
      contentType: 'application/x-yaml',
      body: version === '3' ? COMMITTED_YAML : draftYaml,
    });
  });

  await page.goto(`/flows/${mockData.flows.preChangeChecks.id}/edit`);
  await page.getByRole('tab', { name: 'YAML' }).click();
}

test.describe('Flow editor YAML tab: changes since the last commit', () => {
  test('marks removed and added lines inline while the draft is not committed', async ({
    page,
  }) => {
    await openYamlTab(page, DRAFT_YAML);

    await expect(page.getByText('Draft · not committed')).toBeVisible();
    await expect(page.getByTestId('yaml-change-summary')).toHaveText('2 changes since v3+3−2');

    // Old values stay readable next to the new ones.
    const removed = page.locator('.cm-deletedChunk');
    await expect(removed).toHaveCount(2);
    await expect(removed.first()).toContainText('timeout_seconds: 300');
    await expect(page.locator('.cm-changedLine')).toHaveCount(3);
    await expect(page.locator('.cm-changedLine').first()).toContainText('timeout_seconds: 600');
  });

  test('can hide the marks and show the plain draft', async ({ page }) => {
    await openYamlTab(page, DRAFT_YAML);
    await expect(page.locator('.cm-deletedChunk')).toHaveCount(2);

    await page.getByLabel('Show changes').click();

    await expect(page.locator('.cm-deletedChunk')).toHaveCount(0);
    await expect(page.locator('.cm-changedLine')).toHaveCount(0);
    await expect(page.locator('.cm-content')).toContainText('timeout_seconds: 600');
    await expect(page.getByLabel('Changed parts only')).toBeDisabled();
  });

  test('can fold away the parts that did not change', async ({ page }) => {
    await openYamlTab(page, DRAFT_YAML);
    await expect(page.locator('.cm-collapsedLines')).toHaveCount(0);

    await page.getByLabel('Changed parts only').click();

    await expect(page.locator('.cm-collapsedLines').first()).toContainText('unchanged lines');
    await expect(page.locator('.cm-deletedChunk')).toHaveCount(2);
    await expect(page.locator('.cm-content')).not.toContainText('schema_version');
  });

  test('shows no marks once the draft equals the committed version', async ({ page }) => {
    await openYamlTab(page, COMMITTED_YAML);

    await expect(page.getByText('Same as committed v3')).toBeVisible();
    await expect(page.getByText('Draft · not committed')).toHaveCount(0);
    await expect(page.getByLabel('Show changes')).toHaveCount(0);
    await expect(page.locator('.cm-deletedChunk')).toHaveCount(0);
    await expect(page.locator('.cm-changedLine')).toHaveCount(0);
  });

  test('does not show a rename as a change waiting to be committed', async ({ page }) => {
    // The name is not part of a commit: both previews carry the current one.
    // Every save gives the two texts a new, shared first line.
    let saves = 0;
    await setupApiMocks(page);
    await page.route('**/api/flows/*', async (route) => {
      if (route.request().method() === 'PUT') saves += 1;
      await route.fallback();
    });
    await page.route('**/api/flows/*/versioning-info', (route) =>
      route.fulfill({
        status: 200,
        json: {
          committed_version: 3,
          draft_hash: 'committed-hash',
          committed_hash: 'committed-hash',
          draft_updated_at: `2026-01-15T10:30:0${saves}Z`,
          is_dirty: false,
        },
      }),
    );
    await page.route('**/api/flows/*/yaml-preview*', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/x-yaml',
        body: `# name after ${saves} saves\n${COMMITTED_YAML}`,
      }),
    );

    await page.goto(`/flows/${mockData.flows.preChangeChecks.id}/edit`);
    await page.getByRole('tab', { name: 'YAML' }).click();
    await expect(page.locator('.cm-content')).toContainText('name after 0 saves');

    await page.getByRole('button', { name: 'Edit flow name' }).click();
    await page.getByRole('textbox', { name: 'Flow name' }).fill('Renamed checks');
    await page.getByRole('button', { name: 'Save name' }).click();
    await page.getByRole('button', { name: 'Save Draft' }).click();

    await expect(page.locator('.cm-content')).toContainText('name after 1 saves');
    await expect(page.getByText('Same as committed v3')).toBeVisible();
    await expect(page.locator('.cm-deletedChunk')).toHaveCount(0);
  });

  test('keeps the marks right when a rename is saved on top of real changes', async ({ page }) => {
    // Both texts get a new first line on every save, and the draft also has
    // two real changes. The marks must follow the new committed text: an old
    // baseline would show the first line as a third change.
    let saves = 0;
    await setupApiMocks(page);
    await page.route('**/api/flows/*', async (route) => {
      if (route.request().method() === 'PUT') saves += 1;
      await route.fallback();
    });
    await page.route('**/api/flows/*/versioning-info', (route) =>
      route.fulfill({
        status: 200,
        json: {
          committed_version: 3,
          draft_hash: 'draft-hash',
          committed_hash: 'committed-hash',
          draft_updated_at: `2026-01-15T10:30:0${saves}Z`,
          is_dirty: true,
        },
      }),
    );
    await page.route('**/api/flows/*/yaml-preview*', (route) => {
      const version = new URL(route.request().url()).searchParams.get('version');
      return route.fulfill({
        status: 200,
        contentType: 'application/x-yaml',
        body: `# name after ${saves} saves\n${version === '3' ? COMMITTED_YAML : DRAFT_YAML}`,
      });
    });

    await page.goto(`/flows/${mockData.flows.preChangeChecks.id}/edit`);
    await page.getByRole('tab', { name: 'YAML' }).click();
    await expect(page.locator('.cm-deletedChunk')).toHaveCount(2);

    await page.getByRole('button', { name: 'Edit flow name' }).click();
    await page.getByRole('textbox', { name: 'Flow name' }).fill('Renamed checks');
    await page.getByRole('button', { name: 'Save name' }).click();
    await page.getByRole('button', { name: 'Save Draft' }).click();

    await expect(page.locator('.cm-content')).toContainText('name after 1 saves');
    await expect(page.getByTestId('yaml-change-summary')).toHaveText('2 changes since v3+3−2');
    await expect(page.locator('.cm-deletedChunk')).toHaveCount(2);
    await expect(page.locator('.cm-changedLine')).toHaveCount(3);
  });

  test('keeps many small changes in a large file apart', async ({ page }) => {
    // About 30 000 characters with a change every 25 lines: the size where a
    // character-by-character diff gives up and marks one huge block.
    const blocks = Array.from(
      { length: 28 },
      (_, i) =>
        `      - id: node_${i}\n        type: step\n        handler: netcli.execute\n` +
        Array.from(
          { length: 21 },
          (_, j) => `        param_${j}: value number ${j} of node ${i}\n`,
        ).join('') +
        `        position_x: ${i * 100}\n`,
    );
    const committed = `nodes:\n${blocks.join('')}`;
    const draft = committed.replace(/position_x: (\d+)\n/g, 'position_x: $1.0\n');

    await setupApiMocks(page);
    await page.route('**/api/flows/*/versioning-info', (route) =>
      route.fulfill({
        status: 200,
        json: {
          committed_version: 3,
          draft_hash: 'draft-hash',
          committed_hash: 'committed-hash',
          draft_updated_at: '2026-01-15T10:30:00Z',
          is_dirty: true,
        },
      }),
    );
    await page.route('**/api/flows/*/yaml-preview*', (route) => {
      const version = new URL(route.request().url()).searchParams.get('version');
      return route.fulfill({
        status: 200,
        contentType: 'application/x-yaml',
        body: version === '3' ? committed : draft,
      });
    });

    await page.goto(`/flows/${mockData.flows.preChangeChecks.id}/edit`);
    await page.getByRole('tab', { name: 'YAML' }).click();

    await expect(page.getByTestId('yaml-change-summary')).toHaveText('28 changes since v3+28−28');
    await page.getByLabel('Changed parts only').click();
    // The editor draws only what is on screen: every block drawn is one line.
    const removed = page.locator('.cm-deletedChunk');
    await expect(removed.first()).toHaveText('        position_x: 0');
    const drawn = await removed.count();
    expect(drawn).toBeGreaterThan(1);
    await expect(page.locator('.cm-deletedChunk .cm-deletedLine')).toHaveCount(drawn);
  });

  test('the flow detail page shows the YAML without a commit status', async ({ page }) => {
    await setupApiMocks(page);

    await page.goto(`/flows/${mockData.flows.preChangeChecks.id}`);
    await page.getByRole('tab', { name: 'YAML' }).click();

    await expect(page.locator('.cm-content')).toContainText('name: Mock Flow');
    await expect(page.getByText('Not committed yet')).toHaveCount(0);
    await expect(page.getByText('Draft · not committed')).toHaveCount(0);
  });
});
