// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The "Fresh sign-in" column of Settings → Permissions: an administrator
 * switches step-up authentication per action, in place of what the permission
 * registry declares.
 */

import type { Page } from '@playwright/test';

import { expect, test } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import type { ActionRow, ActionStepUpResponse } from '../src/api/contract';

const POLICIES = ['viewer', 'auditor', 'operator', 'editor', 'approver', 'admin', 'disabled'];

interface StepUpMocks {
  /** JSON bodies of PUT /api/settings/permissions/actions/step-up, in order. */
  puts: { action: string; required: boolean }[];
  /** Actions named by DELETE /api/settings/permissions/actions/step-up, in order. */
  clears: string[];
}

/** Routes of an action that ask under an override, as the API works them out. */
function asking(row: ActionRow, required: boolean | null): string[] {
  if (required === null) return row.step_up_default_routes ?? [];
  if (!required) return [];
  const marked = new Set(row.step_up_default_routes ?? []);
  return (row.routes ?? []).filter((route) => marked.has(route) || !/^(GET|HEAD) /.test(route));
}

/**
 * Stateful mock of the actions list and the step-up endpoints, on top of
 * setupApiMocks: a few real actions, one step-up override slot per action.
 */
async function mockStepUpState(page: Page): Promise<StepUpMocks> {
  const mocks: StepUpMocks = { puts: [], clears: [] };
  const overrides = new Map<string, boolean>();

  const base = (
    action: string,
    description: string,
    routes: string[],
    marked: string[],
    extra: Partial<ActionRow> = {},
  ): ActionRow => {
    const [resource, verb] = action.split(':');
    return {
      action,
      resource,
      verb,
      description,
      default_policy: 'admin',
      policy: 'admin',
      source: 'default',
      is_overridden: false,
      editable: true,
      assignable_policies: POLICIES,
      routes,
      route_override_count: 0,
      step_up_default_routes: marked,
      step_up_editable: true,
      ...extra,
    };
  };

  const rows = (): ActionRow[] =>
    [
      base(
        'api_token:manage',
        'Issue personal access tokens and list and revoke tokens.',
        ['POST /api-tokens', 'GET /api-tokens', 'DELETE /api-tokens/{token_id}'],
        ['POST /api-tokens'],
      ),
      base(
        'permission:manage',
        'Read the permission matrix and set or clear overrides.',
        ['GET /settings/permissions', 'PUT /settings/permissions/override'],
        ['PUT /settings/permissions/override'],
        { editable: false, assignable_policies: [], step_up_editable: false },
      ),
      base(
        'secret:manage',
        'Create, edit and delete secrets.',
        ['POST /secrets', 'PATCH /secrets/{secret_id}', 'DELETE /secrets/{secret_id}'],
        [],
      ),
      base(
        'secret_backend:manage',
        'Create, edit and delete secret backends.',
        ['POST /settings/secrets-backends', 'DELETE /settings/secrets-backends/{backend_id}'],
        ['POST /settings/secrets-backends', 'DELETE /settings/secrets-backends/{backend_id}'],
      ),
    ].map((row) => {
      const override = overrides.get(row.action) ?? null;
      return {
        ...row,
        step_up_override: override,
        step_up_routes: asking(row, override),
        step_up_updated_at: override === null ? null : '2026-03-01T12:00:00Z',
        step_up_updated_by: override === null ? null : 'admin@example.com',
      };
    });

  await page.route('**/api/settings/permissions/actions', async (route) => {
    const items = rows();
    await route.fulfill({ status: 200, json: { items, total: items.length, override_count: 0 } });
  });
  await page.route('**/api/settings/permissions/actions/step-up**', async (route) => {
    const request = route.request();
    const action =
      request.method() === 'PUT'
        ? (request.postDataJSON() as { action: string }).action
        : (new URL(request.url()).searchParams.get('action') as string);
    const before = rows().find((row) => row.action === action) as ActionRow;
    if (request.method() === 'PUT') {
      const body = request.postDataJSON() as { action: string; required: boolean };
      mocks.puts.push(body);
      overrides.set(action, body.required);
    } else {
      mocks.clears.push(action);
      overrides.delete(action);
    }
    const after = rows().find((row) => row.action === action) as ActionRow;
    const json: ActionStepUpResponse = {
      action,
      step_up_override: after.step_up_override ?? null,
      step_up_routes: after.step_up_routes,
      previous_step_up_routes: before.step_up_routes,
      updated_at: after.step_up_updated_at,
    };
    await route.fulfill({ status: 200, json });
  });
  return mocks;
}

async function openPermissions(page: Page) {
  await page.goto('/settings/permissions');
  await expect(page.getByRole('heading', { name: 'Permissions', exact: true })).toBeVisible({
    timeout: 15000,
  });
}

function stepUpSelect(page: Page, action: string) {
  return page.getByRole('combobox', { name: `Fresh sign-in for ${action}` });
}

test.describe('Permissions: fresh sign-in per action @smoke', () => {
  test('each action shows what the registry declares', async ({ page }) => {
    await setupApiMocks(page);
    await mockStepUpState(page);
    await openPermissions(page);

    await expect(stepUpSelect(page, 'api_token:manage')).toHaveText('Default (1 of 3)');
    await expect(stepUpSelect(page, 'secret_backend:manage')).toHaveText('Default (all)');
    await expect(stepUpSelect(page, 'secret:manage')).toHaveText('Default (none)');
    await expect(page.getByText('0 sign-in overrides', { exact: true })).toBeVisible();

    // The editor guards this very switch, so its own cannot be changed.
    const editor = page.locator('tbody tr').filter({ hasText: 'permission:manage' });
    await expect(stepUpSelect(page, 'permission:manage')).toHaveCount(0);
    await expect(editor.getByText('Required', { exact: true })).toBeVisible();
  });

  test('the route list shows which routes ask', async ({ page }) => {
    await setupApiMocks(page);
    await mockStepUpState(page);
    await openPermissions(page);

    // "Default (1 of 3)": the list says which one.
    await page.getByRole('button', { name: 'Show 3 route(s) of api_token:manage' }).click();
    const routes = page.getByRole('dialog').getByRole('listitem');
    await expect(routes).toHaveCount(3);
    await expect(routes.filter({ hasText: 'fresh sign-in' })).toHaveCount(1);
    await expect(routes.filter({ hasText: 'fresh sign-in' })).toContainText('/api-tokens');
    await expect(routes.filter({ hasText: 'fresh sign-in' })).toContainText('POST');
    await page.keyboard.press('Escape');

    // After switching it on, every route that changes something is marked.
    await stepUpSelect(page, 'api_token:manage').click();
    await page.getByRole('option', { name: 'Required', exact: true }).click();
    await page
      .getByRole('dialog', { name: 'Confirm fresh sign-in change' })
      .getByRole('button', { name: 'Save', exact: true })
      .click();
    await expect(stepUpSelect(page, 'api_token:manage')).toHaveText('Required');
    await page.getByRole('button', { name: 'Show 3 route(s) of api_token:manage' }).click();
    const marked = page
      .getByRole('dialog')
      .getByRole('listitem')
      .filter({ hasText: 'fresh sign-in' });
    await expect(marked).toHaveCount(2);
    await expect(marked.filter({ hasText: 'GET' })).toHaveCount(0);
  });

  test('switching it on, off and back to the default', async ({ page }) => {
    await setupApiMocks(page);
    const mocks = await mockStepUpState(page);
    await openPermissions(page);
    const select = stepUpSelect(page, 'secret:manage');
    const dialog = page.getByRole('dialog', { name: 'Confirm fresh sign-in change' });

    // On: nothing is saved until the dialog is confirmed.
    await select.click();
    await page.getByRole('option', { name: 'Required', exact: true }).click();
    await expect(dialog).toContainText('Ask for a fresh sign-in before secret:manage?');
    await expect(dialog).toContainText('access tokens and service accounts are refused');
    expect(mocks.puts).toHaveLength(0);
    await dialog.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(dialog).toBeHidden();
    expect(mocks.puts).toEqual([{ action: 'secret:manage', required: true }]);
    await expect(select).toHaveText('Required');
    await expect(page.getByText('1 sign-in overrides', { exact: true })).toBeVisible();

    // Off.
    await select.click();
    await page.getByRole('option', { name: 'Not required', exact: true }).click();
    await expect(dialog).toContainText('Stop asking for a fresh sign-in before secret:manage?');
    await dialog.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(dialog).toBeHidden();
    expect(mocks.puts[1]).toEqual({ action: 'secret:manage', required: false });
    await expect(select).toHaveText('Not required');

    // Back to what the registry declares: the override is cleared.
    await select.click();
    await page.getByRole('option', { name: 'Default (none)', exact: true }).click();
    await expect(dialog).toContainText('Return secret:manage to its default?');
    await dialog.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(dialog).toBeHidden();
    expect(mocks.clears).toEqual(['secret:manage']);
    await expect(select).toHaveText('Default (none)');
    await expect(page.getByText('0 sign-in overrides', { exact: true })).toBeVisible();
  });

  test('cancelling the dialog saves nothing', async ({ page }) => {
    await setupApiMocks(page);
    const mocks = await mockStepUpState(page);
    await openPermissions(page);

    await stepUpSelect(page, 'secret_backend:manage').click();
    await page.getByRole('option', { name: 'Not required', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Confirm fresh sign-in change' });
    await dialog.getByRole('button', { name: 'Cancel', exact: true }).click();
    await expect(dialog).toBeHidden();

    expect(mocks.puts).toHaveLength(0);
    await expect(stepUpSelect(page, 'secret_backend:manage')).toHaveText('Default (all)');
  });
});
