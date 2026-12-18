// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { expect } from '@playwright/test';
import type { Page } from '@playwright/test';

export function getGraphEditorRegion(page: Page) {
  return page.getByLabel('Graph');
}

/** The step panel's cards, by the label of their chip. */
export const STEP_SECTION_TITLES = {
  Handler: 'Handler',
  Files: 'Files & mounts',
  Network: 'Network access',
  Execution: 'Execution',
  Step: 'Step',
} as const;

export type StepSection = keyof typeof STEP_SECTION_TITLES;

/** One card of the step panel, as a region named by its title. */
export function stepSection(page: Page, section: StepSection) {
  return page.getByRole('region', { name: STEP_SECTION_TITLES[section], exact: true });
}

/** Opens a card of the step panel through its chip in the panel header. */
export async function openStepSection(page: Page, section: StepSection) {
  const region = stepSection(page, section);
  await expect(region).toBeVisible({ timeout: 5000 });
  const nav = page.getByRole('navigation', { name: 'Step sections' });
  // A read-only panel has no chips: every card is open already.
  if ((await nav.count()) === 0) return region;
  await nav.getByRole('button', { name: new RegExp(`^${section}\\b`) }).click();
  await expect(region.locator('[data-state="open"]').first()).toBeVisible({ timeout: 5000 });
  return region;
}

export async function openStepHandlerTab(page: Page) {
  return openStepSection(page, 'Handler');
}

/** Unfolds the handler's rarely used settings under "More options". */
export async function expandHandlerAdvanced(page: Page) {
  const handler = await openStepSection(page, 'Handler');
  const more = handler.getByRole('button', { name: /^More options/ });
  if ((await more.getAttribute('aria-expanded')) !== 'true') await more.click();
  return handler;
}
