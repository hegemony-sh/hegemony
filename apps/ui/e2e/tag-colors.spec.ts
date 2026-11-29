// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * A tag's colour is a function of its `key=value` identity, so the same tag
 * must render with the same classes on every surface and a different tag
 * with different ones.
 */
import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { createDevice } from './mocks/factories';

test.describe('Tag colours', () => {
  test('same tag gets the same classes in the list and on detail; a different tag differs', async ({
    page,
  }) => {
    const devices = [
      createDevice({ id: 'device-core-1', name: 'core-1', tags: { role: 'core' } }),
      createDevice({ id: 'device-core-2', name: 'core-2', tags: { role: 'core' } }),
      createDevice({ id: 'device-edge-1', name: 'edge-1', tags: { role: 'edge' } }),
    ];
    await setupApiMocks(page, { devices });

    await page.goto('/devices');
    await page.waitForSelector('text=Loading devices...', { state: 'detached' });
    await expect(page.getByRole('heading', { name: 'Devices', exact: true })).toBeVisible();

    const coreChips = page.locator('[data-tag="role=core"]');
    await expect(coreChips).toHaveCount(2);
    const coreClass = await coreChips.nth(0).getAttribute('class');
    expect(coreClass).toBeTruthy();
    expect(await coreChips.nth(1).getAttribute('class')).toBe(coreClass);

    const edgeChip = page.locator('[data-tag="role=edge"]');
    await expect(edgeChip).toHaveCount(1);
    expect(await edgeChip.getAttribute('class')).not.toBe(coreClass);

    // The inner halves carry the hue too, so the key of role=core and the key
    // of role=edge must not share classes either.
    const coreKeyClass = await coreChips.nth(0).locator('span').nth(0).getAttribute('class');
    const edgeKeyClass = await edgeChip.locator('span').nth(0).getAttribute('class');
    expect(coreKeyClass).not.toBe(edgeKeyClass);

    // Detail page: the same role=core chip, drawn by a different caller
    // (TagList showAll), must look identical to the list's chip.
    await page.goto('/devices/device-core-1');
    await expect(page.getByRole('heading', { name: 'Device', exact: true })).toBeVisible();
    const detailChip = page.locator('[data-tag="role=core"]');
    await expect(detailChip).toHaveCount(1);
    expect(await detailChip.getAttribute('class')).toBe(coreClass);
    expect(await detailChip.locator('span').nth(0).getAttribute('class')).toBe(coreKeyClass);
  });
});
