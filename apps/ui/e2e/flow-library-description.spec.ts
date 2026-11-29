// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { createFlow } from './mocks/factories';

const LONG_DESCRIPTION =
  'Collect the running configuration, interface counters and routing tables of ' +
  'every core switch in the site, compare them with the last known-good baseline ' +
  'stored in the evidence repository, and raise an approval when any interface ' +
  'has flapped or any prefix has disappeared since the previous collection run.';

const SHORT_DESCRIPTION = 'Verify changes were successful';

/**
 * A library card clamps its description to two lines. The rest is reachable
 * through a hover tooltip - but only when the clamp is actually hiding text,
 * so a short description stays quiet.
 */
test.describe('Flow library description tooltip', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page, {
      flows: [
        createFlow({ id: 'flow-long', name: 'Long story', description: LONG_DESCRIPTION }),
        createFlow({ id: 'flow-short', name: 'Short story', description: SHORT_DESCRIPTION }),
      ],
    });
    await page.goto('/flows');
    await page.waitForSelector('text=Loading flows...', { state: 'detached' });
    await expect(page.getByRole('link', { name: 'Long story' })).toBeVisible({ timeout: 15000 });
  });

  test('a clamped description shows the full text on hover', async ({ page }) => {
    const clamped = page.getByText(LONG_DESCRIPTION, { exact: true });
    await expect(clamped).toBeVisible();
    await clamped.hover();

    const tooltip = page.getByRole('tooltip');
    await expect(tooltip).toBeVisible();
    await expect(tooltip).toContainText(LONG_DESCRIPTION);
  });

  test('a description that fits gets no tooltip', async ({ page }) => {
    const short = page.getByText(SHORT_DESCRIPTION, { exact: true });
    await expect(short).toBeVisible();
    await short.hover();

    // The tooltip opens after a 300ms delay; wait past it before concluding.
    await page.waitForTimeout(700);
    await expect(page.getByRole('tooltip')).toHaveCount(0);
  });
});
