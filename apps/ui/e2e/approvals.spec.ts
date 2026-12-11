// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import type { ApprovalListItem } from '../src/api/contract';
import { setupApiMocks } from './mocks/api';

function buildApproval(overrides: Partial<ApprovalListItem>): ApprovalListItem {
  return {
    id: 'approval-1',
    run_id: 'run-1',
    step_run_id: null,
    step_id: 'step-approve',
    title: 'Approval',
    message: 'Please review',
    status: 'PENDING',
    requested_at: '2026-08-01T10:00:00Z',
    decided_at: null,
    decided_by: null,
    decision_comment: null,
    timeout_seconds: null,
    meta_json: {},
    kind: 'approval',
    options: [],
    chosen_option: null,
    source: 'internal',
    external_provider: null,
    external_ref: null,
    external_url: null,
    external_checked_at: null,
    external_error: null,
    run_name: 'run-approvals-e2e',
    flow_name: 'Approval Flow',
    ...overrides,
  };
}

const ALL_APPROVALS: ApprovalListItem[] = [
  buildApproval({
    id: 'approval-approved',
    step_id: 'step-1',
    title: 'Deploy approval',
    status: 'APPROVED',
    decided_at: '2026-08-01T11:00:00Z',
    decided_by: 'alice',
  }),
  buildApproval({
    id: 'approval-pending',
    step_id: 'step-2',
    title: 'Upgrade approval',
    status: 'PENDING',
  }),
];

function paginated(items: ApprovalListItem[]) {
  return { items, total: items.length, page: 1, per_page: 50, total_pages: 1 };
}

/** Serve the all-approvals list honoring the exact-match `statuses` params. */
async function mockAllApprovals(page: Page) {
  await page.route(/\/api\/approvals(\?.*)?$/, async (route) => {
    if (route.request().method() !== 'GET') {
      await route.fulfill({ status: 405, json: { detail: 'Method Not Allowed' } });
      return;
    }
    const url = new URL(route.request().url());
    const statuses = url.searchParams.getAll('statuses');
    const items =
      statuses.length > 0
        ? ALL_APPROVALS.filter((approval) => statuses.includes(approval.status))
        : ALL_APPROVALS;
    await route.fulfill({ status: 200, json: paginated(items) });
  });
}

async function openAllApprovalsTab(page: Page) {
  await page.goto('/approvals');
  await page.getByRole('tab', { name: /All Approvals/ }).click();
  await expect(page.getByText('Deploy approval')).toBeVisible();
}

test.describe('Approvals list', () => {
  test('status dropdown filters the all-approvals list server-side', async ({ page }) => {
    await setupApiMocks(page);
    await mockAllApprovals(page);
    await openAllApprovalsTab(page);
    await expect(page.getByText('Upgrade approval')).toBeVisible();

    // Check "Approved" in the Status dropdown: only matching rows remain.
    const statusFilter = page.getByRole('combobox', { name: 'Filter Status' });
    await statusFilter.click();
    await page.getByRole('option', { name: 'Approved' }).click();
    await page.keyboard.press('Escape');

    await expect(statusFilter).toHaveText('Approved');
    await expect(page.getByText('Deploy approval')).toBeVisible();
    await expect(page.getByText('Upgrade approval')).not.toBeVisible();

    // The keyboard-reachable "Clear filter" entry restores all rows.
    await statusFilter.click();
    await page.getByRole('option', { name: 'Clear filter' }).click();
    await page.keyboard.press('Escape');

    await expect(statusFilter).toHaveText('All');
    await expect(page.getByText('Upgrade approval')).toBeVisible();
  });

  test('the X on a select filter clears it without opening the dropdown', async ({ page }) => {
    await setupApiMocks(page);
    await mockAllApprovals(page);
    await openAllApprovalsTab(page);

    const statusFilter = page.getByRole('combobox', { name: 'Filter Status' });
    await statusFilter.click();
    await page.getByRole('option', { name: 'Approved' }).click();
    await page.keyboard.press('Escape');
    await expect(statusFilter).toHaveText('Approved');

    // The clear control sits outside the trigger button, so its click must
    // reset the filter instead of reopening the dropdown.
    await page.getByRole('button', { name: 'Clear Status filter' }).click();

    await expect(statusFilter).toHaveText('All');
    await expect(statusFilter).toHaveAttribute('aria-expanded', 'false');
    await expect(page.getByRole('option', { name: 'Approved' })).toHaveCount(0);
    await expect(page.getByText('Upgrade approval')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Clear Status filter' })).toHaveCount(0);
  });

  test('zero-result filters keep the filter row visible for clearing', async ({ page }) => {
    await setupApiMocks(page);
    await mockAllApprovals(page);
    await openAllApprovalsTab(page);

    const statusFilter = page.getByRole('combobox', { name: 'Filter Status' });
    await statusFilter.click();
    await page.getByRole('option', { name: 'Cancelled' }).click();
    await page.keyboard.press('Escape');

    await expect(page.getByText('No approvals match the current filters.')).toBeVisible();
    // The filter control must stay mounted so the filter can be cleared.
    await expect(statusFilter).toBeVisible();

    await statusFilter.click();
    await page.getByRole('option', { name: 'Clear filter' }).click();
    await page.keyboard.press('Escape');

    await expect(page.getByText('Deploy approval')).toBeVisible();
  });

  test('surfaces the API error when approvals fail to load', async ({ page }) => {
    await setupApiMocks(page);
    const failure = { status: 403, json: { detail: 'Simulated approvals outage' } };
    await page.route(/\/api\/approvals\/pending(\?.*)?$/, (route) => route.fulfill(failure));
    await page.route(/\/api\/approvals(\?.*)?$/, (route) => route.fulfill(failure));

    await page.goto('/approvals');

    await expect(page.getByText(/Simulated approvals outage/)).toBeVisible();
  });

  test('a decision request offers one button per option and sends the chosen one', async ({
    page,
  }) => {
    await setupApiMocks(page);
    const decision = buildApproval({
      id: 'decision-1',
      step_id: 'pick-path',
      title: 'Pick rollout path',
      kind: 'decision',
      options: [
        { id: 'canary', label: 'Canary first' },
        { id: 'full', label: 'Full rollout' },
      ],
    });
    await page.route(/\/api\/approvals\/pending(\?.*)?$/, (route) =>
      route.fulfill({ status: 200, json: paginated([decision]) }),
    );
    await page.route(/\/api\/approvals(\?.*)?$/, (route) =>
      route.fulfill({ status: 200, json: paginated([decision]) }),
    );
    let body: unknown = null;
    await page.route(/\/api\/approvals\/decision-1\/decision$/, async (route) => {
      body = route.request().postDataJSON();
      await route.fulfill({
        status: 200,
        json: { ...decision, status: 'DECIDED', chosen_option: 'full' },
      });
    });

    await page.goto('/approvals');
    await page.getByRole('button', { name: 'Decide' }).click();

    const dialog = page.getByRole('dialog');
    await expect(dialog.getByRole('button', { name: 'Approve' })).toHaveCount(0);
    await expect(dialog.getByRole('button', { name: 'Reject' })).toHaveCount(0);
    await expect(dialog.getByRole('button', { name: 'Canary first' })).toBeVisible();
    await dialog.getByRole('button', { name: 'Full rollout' }).click();

    await expect.poll(() => body).toMatchObject({ decision: 'choose', option: 'full' });
  });

  test('a decided request shows the chosen option', async ({ page }) => {
    await setupApiMocks(page);
    const decided = buildApproval({
      id: 'decision-2',
      title: 'Pick rollout path',
      kind: 'decision',
      status: 'DECIDED',
      options: [
        { id: 'canary', label: 'Canary first' },
        { id: 'full', label: 'Full rollout' },
      ],
      chosen_option: 'canary',
      decided_at: '2026-08-01T11:00:00Z',
      decided_by: 'alice',
    });
    await page.route(/\/api\/approvals\/pending(\?.*)?$/, (route) =>
      route.fulfill({ status: 200, json: paginated([]) }),
    );
    await page.route(/\/api\/approvals(\?.*)?$/, (route) =>
      route.fulfill({ status: 200, json: paginated([decided]) }),
    );

    await page.goto('/approvals');
    await page.getByRole('tab', { name: /All Approvals/ }).click();
    await expect(page.getByText('· Canary first')).toBeVisible();

    await page.getByRole('button', { name: 'Details' }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog.getByText('Chosen Option')).toBeVisible();
    await expect(dialog.getByText('Canary first')).toBeVisible();
  });
});
