// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Managed Terraform/OpenTofu states: the list shows who holds a lock and
 * imports a state file as a new state, the detail page lists versions, and
 * each action is hidden without its capability and calls its endpoint only
 * after the confirmation.
 */

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import type {
  CapabilityItem,
  TfStateEventRead,
  TfStateRead,
  TfStateVersionRead,
} from '../src/api/contract';

const RUN_ID = '3f2a9c1b-0000-4000-8000-000000000001';
const STATE_ID = 'c0ffee00-0000-4000-8000-0000000000aa';

function state(overrides: Partial<TfStateRead> = {}): TfStateRead {
  return {
    id: STATE_ID,
    name: 'network-core',
    latest_version: 3,
    serial: 12,
    lineage: 'b1c2d3e4-0000-4000-8000-00000000abcd',
    client_encrypted: false,
    size_bytes: 2048,
    created_at: '2026-09-20T08:00:00Z',
    updated_at: '2026-09-26T10:00:00Z',
    lock: null,
    ...overrides,
  };
}

function version(number: number, overrides: Partial<TfStateVersionRead> = {}): TfStateVersionRead {
  return {
    version: number,
    serial: 10 + number - 1,
    lineage: 'b1c2d3e4-0000-4000-8000-00000000abcd',
    sha256: `${number}`.repeat(64),
    size_bytes: 1024 * number,
    source: 'user',
    created_by: 'alice',
    run_id: null,
    step_id: null,
    created_at: `2026-09-2${number}T09:00:00Z`,
    updated_at: null,
    key_source: 'transit',
    ...overrides,
  };
}

function stateEvent(
  kind: TfStateEventRead['kind'],
  overrides: Partial<TfStateEventRead> = {},
): TfStateEventRead {
  return {
    id: `${kind}-${overrides.lock_id ?? 'x'}-${overrides.ts ?? ''}`,
    ts: '2026-09-27T12:00:00Z',
    kind,
    operation: 'lock',
    tool_operation: 'OperationTypeApply',
    actor: `run:${RUN_ID}/apply`,
    run_id: RUN_ID,
    step_id: 'apply',
    lock_id: 'lock-1',
    forced: false,
    status_code: null,
    reason: null,
    holder: null,
    holder_run_id: null,
    suppressed_count: 0,
    details: {},
    ...overrides,
  };
}

/** A step refused twice more, then given the lock, then done: what the activity shows. */
const ACTIVITY: TfStateEventRead[] = [
  stateEvent('released', {
    ts: '2026-09-27T12:20:00Z',
    actor: null,
    reason: "the step's container is gone",
    holder: `run:${RUN_ID}/apply`,
    holder_run_id: RUN_ID,
  }),
  stateEvent('locked', {
    ts: '2026-09-27T12:05:00Z',
    details: { hold_taken: false, refused_before: 2 },
  }),
  stateEvent('refused', {
    ts: '2026-09-27T12:00:00Z',
    lock_id: 'lock-1',
    status_code: 423,
    reason: 'The state is locked',
    holder: 'Locked in Hegemony by alice since 2026-09-27 11:58:00 UTC',
    suppressed_count: 0,
  }),
];

const LOCKED_BY_RUN = {
  id: 'lock-1',
  operation: 'OperationTypeApply',
  who: 'root@worker-7',
  created: '2026-09-27T11:59:58Z',
  locked_at: '2026-09-27T12:00:00Z',
  locked_by: `run:${RUN_ID}/apply`,
  locked_by_run_id: RUN_ID,
};

const HELD_FOR_RUN = {
  id: `hold-${RUN_ID}`,
  run_id: RUN_ID,
  step_id: 'plan',
  held_at: '2026-09-27T11:00:00Z',
};

/** Serves the tf-states API from memory and records every mutating call. */
async function mockTfStates(
  page: Page,
  options: {
    states?: TfStateRead[];
    versions?: TfStateVersionRead[];
    events?: TfStateEventRead[];
  } = {},
) {
  const states = [...(options.states ?? [state()])];
  const events = [...(options.events ?? [])];
  const versions = [
    ...(options.versions ?? [
      version(3, {
        source: 'run',
        created_by: `run:${RUN_ID}/plan`,
        run_id: RUN_ID,
        step_id: 'plan',
      }),
      version(2),
      version(1),
    ]),
  ];
  const calls: { method: string; path: string; body: unknown }[] = [];
  const eventRequests: URLSearchParams[] = [];

  await page.route(/\/api\/tf-states(\/.*)?(\?.*)?$/, async (route) => {
    const request = route.request();
    const method = request.method();
    const path = new URL(request.url()).pathname.replace(/^\/api/, '');
    const [, , name, action, versionNumber] = path.split('/');
    const current = states.find((s) => s.name === name);

    if (method === 'GET' && path === '/tf-states') {
      await route.fulfill({ status: 200, json: states });
      return;
    }
    if (method === 'POST' && action === 'import') {
      calls.push({ method, path, body: request.postDataJSON() });
      if (current) {
        await route.fulfill({
          status: 409,
          json: { detail: `A state called '${name}' already exists` },
        });
        return;
      }
      const imported = state({ name, latest_version: 1, serial: request.postDataJSON().serial });
      states.push(imported);
      await route.fulfill({ status: 201, json: imported });
      return;
    }
    if (!current) {
      await route.fulfill({ status: 404, json: { detail: 'State not found' } });
      return;
    }
    if (method !== 'GET') {
      calls.push({ method, path, body: request.postDataJSON() });
    }
    if (method === 'GET' && action === undefined) {
      await route.fulfill({ status: 200, json: current });
    } else if (method === 'GET' && action === 'events') {
      // Newest first, paged by (ts, id) like the API.
      const params = new URL(request.url()).searchParams;
      eventRequests.push(params);
      const limit = Number(params.get('limit') ?? 100);
      const before = params.get('before');
      const beforeId = params.get('before_id');
      const older = events.filter(
        (e) => !before || e.ts < before || (e.ts === before && !!beforeId && e.id < beforeId),
      );
      await route.fulfill({ status: 200, json: older.slice(0, limit) });
    } else if (method === 'GET' && action === 'versions' && versionNumber === undefined) {
      await route.fulfill({ status: 200, json: versions });
    } else if (method === 'GET' && action === 'versions') {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        headers: {
          'Content-Disposition': `attachment; filename="${name}.v${versionNumber}.tfstate"`,
        },
        body: JSON.stringify({ version: 4, serial: 11 }),
      });
    } else if (method === 'POST' && action === 'rollback') {
      const restored = versions.find((v) => v.version === request.postDataJSON().version)!;
      const created = version(current.latest_version + 1, {
        serial: restored.serial,
        source: 'rollback',
        created_by: 'admin',
      });
      versions.unshift(created);
      current.latest_version = created.version;
      current.serial = created.serial;
      await route.fulfill({ status: 200, json: created });
    } else if (method === 'POST' && action === 'force-unlock') {
      current.lock = null;
      current.hold = null;
      await route.fulfill({ status: 200, json: current });
    } else if (method === 'DELETE' && action === undefined) {
      states.splice(states.indexOf(current), 1);
      await route.fulfill({ status: 204, body: '' });
    } else {
      await route.fulfill({ status: 405, json: { detail: 'Method Not Allowed' } });
    }
  });

  return { calls, eventRequests };
}

/** A caller the capability map denies every tf-state action but viewing. */
async function denyStateActions(page: Page) {
  const denied: CapabilityItem[] = [
    { method: 'GET', path: '/tf-states/{name}/versions/{version}/content', policy: 'editor' },
    { method: 'POST', path: '/tf-states/{name}/rollback', policy: 'editor' },
    { method: 'POST', path: '/tf-states/{name}/import', policy: 'editor' },
    { method: 'POST', path: '/tf-states/{name}/force-unlock', policy: 'admin' },
    { method: 'DELETE', path: '/tf-states/{name}', policy: 'admin' },
  ].map((item) => ({ ...item, allowed: false, scope: 'org' as const }));
  await page.route('**/api/auth/capabilities', async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fallback();
      return;
    }
    await route.fulfill({ status: 200, json: { items: denied } });
  });
}

/** The versions table's body rows (its header has a second row, for filters). */
function versionRows(page: Page) {
  return page.getByRole('rowgroup').last().getByRole('row');
}

/** Open a version row's action menu; the version cell may also say "current". */
async function openVersionMenu(page: Page, versionNumber: number) {
  const cell = page.getByRole('cell', { name: new RegExp(`^${versionNumber}\\s*(current)?$`) });
  await page
    .getByRole('row')
    .filter({ has: cell })
    .getByRole('button', { name: 'Open menu' })
    .click();
}

test.describe('Terraform States', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('list shows each state, its lock holder, and the OpenTofu-encrypted mark', async ({
    page,
  }) => {
    await mockTfStates(page, {
      states: [
        state({ lock: LOCKED_BY_RUN }),
        state({
          name: 'edge-sites',
          latest_version: 1,
          serial: null,
          lineage: null,
          client_encrypted: true,
          lock: {
            id: 'lock-2',
            operation: 'OperationTypePlan',
            who: 'bob@laptop',
            locked_by: 'bob',
            locked_at: '2026-09-27T12:00:00Z',
          },
        }),
      ],
    });
    await page.goto('/tf-states');
    await expect(page.getByRole('heading', { name: 'Terraform States', level: 1 })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('link', { name: /^Terraform States\b/ })).toHaveAttribute(
      'aria-current',
      'page',
    );

    const runHeld = page.getByRole('row', { name: /network-core/ });
    await expect(runHeld.getByText('Locked', { exact: true })).toBeVisible();
    await expect(runHeld.getByText(/^Apply by/)).toBeVisible();
    await expect(runHeld.getByRole('link', { name: 'run 3f2a9c1b' })).toHaveAttribute(
      'href',
      `/runs/${RUN_ID}`,
    );
    await expect(runHeld.getByText('2 KB')).toBeVisible();

    const userHeld = page.getByRole('row', { name: /edge-sites/ });
    await expect(userHeld.getByText('OpenTofu-encrypted')).toBeVisible();
    await expect(userHeld.getByText(/^Plan by bob/)).toBeVisible();

    await page.getByRole('link', { name: 'edge-sites' }).click();
    await page.waitForURL('**/tf-states/edge-sites');
  });

  test('list explains where states come from when there are none', async ({ page }) => {
    await mockTfStates(page, { states: [] });
    await page.goto('/tf-states');
    await expect(page.getByText('No Terraform states yet')).toBeVisible({ timeout: 15000 });
    await expect(page.getByText(/tf\.plan step with managed state/)).toBeVisible();
  });

  test('import uploads a state file as a new state and opens it', async ({ page }) => {
    const { calls } = await mockTfStates(page);
    const document = { version: 4, serial: 41, lineage: 'lin-1', resources: [] };
    await page.goto('/tf-states');
    await expect(page.getByRole('row', { name: /network-core/ })).toBeVisible({ timeout: 15000 });

    await page.getByRole('button', { name: 'Import state' }).click();
    const dialog = page.getByRole('dialog');
    const importButton = dialog.getByRole('button', { name: 'Import', exact: true });
    await expect(importButton).toBeDisabled();
    await dialog.getByLabel('State file').setInputFiles({
      name: 'edge-sites.tfstate',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify(document)),
    });
    // The name follows the file's name until it is typed.
    await expect(dialog.getByLabel('Name')).toHaveValue('edge-sites');
    await expect(dialog.getByText(/^edge-sites\.tfstate/)).toBeVisible();
    expect(calls).toEqual([]);

    await importButton.click();
    await page.waitForURL('**/tf-states/edge-sites');
    expect(calls).toEqual([
      { method: 'POST', path: '/tf-states/edge-sites/import', body: document },
    ]);
  });

  test('import refuses a name that is taken or not a state name', async ({ page }) => {
    const { calls } = await mockTfStates(page);
    await page.goto('/tf-states');
    await page.getByRole('button', { name: 'Import state' }).click({ timeout: 15000 });
    const dialog = page.getByRole('dialog');
    await dialog.getByLabel('State file').setInputFiles({
      name: 'terraform.tfstate',
      mimeType: 'application/json',
      buffer: Buffer.from('{}'),
    });
    const name = dialog.getByLabel('Name');
    const importButton = dialog.getByRole('button', { name: 'Import', exact: true });

    await name.fill('network-core');
    await expect(dialog.getByText('A state called "network-core" already exists')).toBeVisible();
    await expect(importButton).toBeDisabled();
    await name.fill('-core');
    await expect(dialog.getByText(/^Use 1-128 letters/)).toBeVisible();
    await expect(importButton).toBeDisabled();
    expect(calls).toEqual([]);
  });

  test('detail shows the summary, the lock, and every version', async ({ page }) => {
    await mockTfStates(page, { states: [state({ lock: LOCKED_BY_RUN })] });
    await page.goto('/tf-states/network-core');
    await expect(page.getByText('b1c2d3e4-0000-4000-8000-00000000abcd')).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByText('Locked', { exact: true })).toBeVisible();
    await expect(page.getByText('root@worker-7')).toBeVisible();
    await expect(page.getByText('lock-1')).toBeVisible();
    await expect(page.getByText('Stored encrypted (Transit key)')).toBeVisible();
    await expect(page.getByText('Not encrypted by OpenTofu')).toBeVisible();

    const rows = versionRows(page);
    await expect(rows).toHaveCount(3);
    const newest = rows.first();
    await expect(newest.getByText('current')).toBeVisible();
    await expect(newest.getByRole('link', { name: 'run 3f2a9c1b' })).toHaveAttribute(
      'href',
      `/runs/${RUN_ID}`,
    );
    await expect(newest.getByText('plan', { exact: true })).toBeVisible();
    await expect(newest.getByText('333333333333', { exact: true })).toBeVisible();
    await expect(rows.nth(1).getByText('alice')).toBeVisible();
  });

  test('the lock activity lists locks taken, released and refused, with the retries counted', async ({
    page,
  }) => {
    await mockTfStates(page, { events: ACTIVITY });
    await page.goto('/tf-states/network-core');

    const card = page.getByTestId('tf-state-activity');
    await expect(card.getByText('Lock activity')).toBeVisible();
    const rows = card.locator('tbody tr');
    await expect(rows).toHaveCount(3); // newest first
    await expect(rows.nth(0)).toContainText('Released');
    await expect(rows.nth(0)).toContainText("the step's container is gone");
    await expect(rows.nth(0)).toContainText('Hegemony');
    await expect(rows.nth(1)).toContainText('Locked');
    await expect(rows.nth(1)).toContainText('after 2 refused attempts');
    await expect(
      rows.nth(1).getByRole('link', { name: `run ${RUN_ID.slice(0, 8)}` }),
    ).toHaveAttribute('href', `/runs/${RUN_ID}`);
    await expect(rows.nth(2)).toContainText('Refused');
    await expect(rows.nth(2)).toContainText('423 The state is locked');
    await expect(rows.nth(2)).toContainText('held by Locked in Hegemony by alice');
  });

  test('a run that ended its hold early says why in the lock activity', async ({ page }) => {
    await mockTfStates(page, {
      events: [
        stateEvent('unlocked', {
          operation: 'hold',
          tool_operation: null,
          lock_id: `hold-${RUN_ID}`,
          reason: 'nothing to apply',
        }),
      ],
    });
    await page.goto('/tf-states/network-core');

    const rows = page.getByTestId('tf-state-activity').locator('tbody tr');
    await expect(rows).toHaveCount(1);
    await expect(rows.first()).toContainText('Unlocked');
    await expect(rows.first()).toContainText('Hold');
    await expect(rows.first()).toContainText('nothing to apply');
  });

  test('older lock activity loads on request, from where the first page ended', async ({
    page,
  }) => {
    // 101 entries, one per minute, newest first: a full page and one older entry.
    const many = Array.from({ length: 101 }, (_, i) =>
      stateEvent(i % 2 ? 'unlocked' : 'locked', {
        id: `event-${String(i).padStart(3, '0')}`,
        ts: new Date(Date.UTC(2026, 8, 27, 12, 0, 0) - i * 60_000).toISOString(),
        lock_id: `lock-${Math.floor(i / 2)}`,
      }),
    );
    const { eventRequests } = await mockTfStates(page, { events: many });
    await page.goto('/tf-states/network-core');

    const card = page.getByTestId('tf-state-activity');
    const older = card.getByRole('button', { name: 'Load older entries' });
    await expect(older).toBeVisible();
    await older.click();

    await expect(older).toBeHidden(); // the second page is short: nothing older is left
    const paged = eventRequests.find((params) => params.has('before'));
    expect(paged?.get('before')).toBe(many[99].ts);
    expect(paged?.get('before_id')).toBe(many[99].id);
    await expect(card).toContainText('of 101 results'); // both pages in one table
  });

  test('the lock activity says so when there is none yet', async ({ page }) => {
    await mockTfStates(page);
    await page.goto('/tf-states/network-core');

    await expect(page.getByTestId('tf-state-activity')).toContainText('No lock activity yet');
  });

  test('actions are hidden from a caller without the capability', async ({ page }) => {
    await denyStateActions(page);
    await mockTfStates(page, { states: [state({ lock: LOCKED_BY_RUN })] });
    await page.goto('/tf-states');
    await expect(page.getByRole('row', { name: /network-core/ })).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole('button', { name: 'Import state' })).toHaveCount(0);

    await page.goto('/tf-states/network-core');
    await expect(page.getByText('root@worker-7')).toBeVisible({ timeout: 15000 });

    await expect(page.getByRole('button', { name: 'Delete state' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Force unlock' })).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Open menu' })).toHaveCount(0);
  });

  test('rollback and delete are disabled while the state is locked', async ({ page }) => {
    await mockTfStates(page, { states: [state({ lock: LOCKED_BY_RUN })] });
    await page.goto('/tf-states/network-core');
    await expect(page.getByText('root@worker-7')).toBeVisible({ timeout: 15000 });

    await expect(page.getByRole('button', { name: 'Delete state' })).toBeDisabled();
    await openVersionMenu(page, 2);
    await expect(page.getByRole('menuitem', { name: 'Roll back to this version' })).toHaveAttribute(
      'aria-disabled',
      'true',
    );
    await expect(page.getByRole('menuitem', { name: 'Download' })).toBeVisible();
  });

  test('rollback posts the chosen version after the confirmation', async ({ page }) => {
    const { calls } = await mockTfStates(page);
    await page.goto('/tf-states/network-core');
    await expect(versionRows(page)).toHaveCount(3, { timeout: 15000 });

    await openVersionMenu(page, 3);
    await expect(page.getByRole('menuitem', { name: 'Roll back to this version' })).toHaveAttribute(
      'aria-disabled',
      'true',
    );
    await page.keyboard.press('Escape');

    await openVersionMenu(page, 2);
    await page.getByRole('menuitem', { name: 'Roll back to this version' }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toContainText('saved as a new version 4');
    expect(calls).toEqual([]);

    await dialog.getByRole('button', { name: 'Roll back' }).click();
    await expect(dialog).toBeHidden();
    expect(calls).toEqual([
      { method: 'POST', path: '/tf-states/network-core/rollback', body: { version: 2 } },
    ]);
    await expect(versionRows(page)).toHaveCount(4);
    await expect(versionRows(page).first().getByText('rollback')).toBeVisible();
  });

  test('download saves the version as a file', async ({ page }) => {
    await mockTfStates(page);
    await page.goto('/tf-states/network-core');
    await expect(versionRows(page)).toHaveCount(3, { timeout: 15000 });

    await openVersionMenu(page, 2);
    const download = page.waitForEvent('download');
    await page.getByRole('menuitem', { name: 'Download' }).click();
    expect((await download).suggestedFilename()).toBe('network-core.v2.tfstate');
  });

  test('force unlock calls the API only after the confirmation', async ({ page }) => {
    const { calls } = await mockTfStates(page, { states: [state({ lock: LOCKED_BY_RUN })] });
    await page.goto('/tf-states/network-core');
    await expect(page.getByText('root@worker-7')).toBeVisible({ timeout: 15000 });

    await page.getByRole('button', { name: 'Force unlock' }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toContainText('Only do this when the holder is gone');
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    expect(calls).toEqual([]);

    await page.getByRole('button', { name: 'Force unlock' }).click();
    await dialog.getByRole('button', { name: 'Force unlock' }).click();
    await expect(dialog).toBeHidden();
    expect(calls).toEqual([
      { method: 'POST', path: '/tf-states/network-core/force-unlock', body: null },
    ]);
    await expect(page.getByText(/^Not locked\./)).toBeVisible();
    await expect(page.getByRole('button', { name: 'Delete state' })).toBeEnabled();
  });

  test('delete removes the state after the confirmation and returns to the list', async ({
    page,
  }) => {
    const { calls } = await mockTfStates(page);
    await page.goto('/tf-states/network-core');
    await expect(versionRows(page)).toHaveCount(3, { timeout: 15000 });

    await page.getByRole('button', { name: 'Delete state' }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toContainText('There is no restore');
    await expect(dialog).toContainText('3 stored');
    expect(calls).toEqual([]);

    await dialog.getByRole('button', { name: 'Delete Permanently' }).click();
    await page.waitForURL('**/tf-states');
    expect(calls).toEqual([{ method: 'DELETE', path: '/tf-states/network-core', body: null }]);
    await expect(page.getByText('No Terraform states yet')).toBeVisible();
  });

  test('a run holding the state until it applies shows in the list and the detail', async ({
    page,
  }) => {
    await mockTfStates(page, { states: [state({ hold: HELD_FOR_RUN })] });
    await page.goto('/tf-states');
    const row = page.getByRole('row', { name: /network-core/ });
    await expect(row.getByText('Held until apply')).toBeVisible({ timeout: 15000 });
    await expect(row.getByRole('link', { name: 'run 3f2a9c1b' })).toHaveAttribute(
      'href',
      `/runs/${RUN_ID}`,
    );

    await page.getByRole('link', { name: 'network-core' }).click();
    await expect(page.getByText(`hold-${RUN_ID}`)).toBeVisible({ timeout: 15000 });
    await expect(page.getByText('Held until apply')).toBeVisible();
    await expect(page.getByText(/only its steps can lock or write it/)).toBeVisible();
    // The API refuses a rollback or a delete while the state is held.
    await expect(page.getByRole('button', { name: 'Delete state' })).toBeDisabled();
    await openVersionMenu(page, 2);
    await expect(page.getByRole('menuitem', { name: 'Roll back to this version' })).toHaveAttribute(
      'aria-disabled',
      'true',
    );
  });

  test('force unlock ends a hold after a confirmation that says what it costs', async ({
    page,
  }) => {
    const { calls } = await mockTfStates(page, { states: [state({ hold: HELD_FOR_RUN })] });
    await page.goto('/tf-states/network-core');
    await expect(page.getByText(`hold-${RUN_ID}`)).toBeVisible({ timeout: 15000 });

    await page.getByRole('button', { name: 'Force unlock' }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toContainText('End the hold on "network-core"?');
    await expect(dialog).toContainText('the run has to plan again');
    await dialog.getByRole('button', { name: 'Force unlock' }).click();
    await expect(dialog).toBeHidden();

    expect(calls).toEqual([
      { method: 'POST', path: '/tf-states/network-core/force-unlock', body: null },
    ]);
    await expect(page.getByText(/^Not locked\./)).toBeVisible();
    await expect(page.getByRole('button', { name: 'Delete state' })).toBeEnabled();
  });
});
