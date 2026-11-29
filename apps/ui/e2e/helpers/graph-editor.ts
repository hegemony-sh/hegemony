// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { expect } from '@playwright/test';
import type { Page } from '@playwright/test';

export function getGraphEditorRegion(page: Page) {
  return page.getByLabel('Graph');
}

export async function openStepHandlerTab(page: Page) {
  await getGraphEditorRegion(page).getByRole('tab', { name: 'Handler' }).click();
  await expect(page.getByRole('tabpanel', { name: 'Handler' })).toBeVisible({ timeout: 5000 });
}

export async function expandHandlerAdvanced(page: Page) {
  await getGraphEditorRegion(page).getByRole('tab', { name: 'Handler' }).click();
  await page.getByRole('button', { name: 'Advanced Options' }).click();
}
