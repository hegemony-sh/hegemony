// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Step settings a handler has renamed. Its config schema lists a field's
 * earlier names in `x_legacy_keys` (general.sleep's `duration_seconds` was
 * `seconds`), and the step editor shows a value stored under one of them in
 * the field. Once the field is changed or cleared, the step must carry the
 * current name only: an old value left behind would come back when the field
 * is cleared, and the handler would read it again.
 */
import { test, expect } from './fixtures/base';
import { openStepSettings } from './helpers/step-settings';

test.describe('Renamed step settings', () => {
  test('changing a value stored under an earlier name stores it under the current one', async ({
    page,
  }) => {
    const step = await openStepSettings(page, 'general.sleep', { seconds: 45 });
    const duration = step.handlerCard.getByLabel('Duration (seconds)');
    await expect(duration).toHaveValue('45');

    await duration.fill('60');
    await duration.blur();

    expect(await step.saveAndReadParams()).toEqual({ duration_seconds: 60 });
  });

  test('clearing the field does not bring the earlier value back', async ({ page }) => {
    const step = await openStepSettings(page, 'general.sleep', { seconds: 45 });
    const duration = step.handlerCard.getByLabel('Duration (seconds)');
    await expect(duration).toHaveValue('45');

    await duration.fill('');
    await duration.blur();

    // The field falls back to the handler's default, not the old 45.
    await expect(duration).toHaveValue('30');
    const params = await step.saveAndReadParams();
    expect(params ?? {}).not.toHaveProperty('seconds');
    expect(params ?? {}).not.toHaveProperty('duration_seconds');
  });
});
