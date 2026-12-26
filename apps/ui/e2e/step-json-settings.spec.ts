// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Step settings that hold an object or a list. The step editor must show them
 * as JSON and store them as an object or a list again: a ticket step refuses
 * its Other Fields as text, and a click into the field must not change it.
 */
import { test, expect } from './fixtures/base';
import { openStepSettings } from './helpers/step-settings';

test.describe('Step settings that hold JSON', () => {
  test('an object typed as JSON is stored as an object', async ({ page }) => {
    const step = await openStepSettings(page, 'glpi.change.update', {});
    const fields = step.handlerCard.getByLabel('Other Fields');

    await fields.fill('{"urgency": 4');
    await fields.blur();
    await expect(step.handlerCard.getByText('This is text, not JSON')).toBeVisible();

    await fields.fill('{"urgency": 4, "rolloutplancontent": "{{ inputs.plan }}"}');
    await fields.blur();
    await expect(step.handlerCard.getByText('This is text, not JSON')).toBeHidden();

    expect(await step.saveAndReadParams()).toEqual({
      fields: { urgency: 4, rolloutplancontent: '{{ inputs.plan }}' },
    });
  });

  test('a click into a field that holds an object leaves the object as it is', async ({ page }) => {
    const params = {
      method: 'POST',
      json_body: { name: 'web-01', tags: [{ slug: 'edge' }] },
    };
    const step = await openStepSettings(page, 'http.request', params);
    const body = step.handlerCard.getByLabel('JSON Body');
    await expect(body).toHaveValue(JSON.stringify(params.json_body, null, 2));

    await body.focus();
    await body.blur();
    // Something to save, so the request is sent.
    const url = step.handlerCard.getByRole('textbox', { name: /^URL/ });
    await url.fill('https://api.example.com/');
    await url.blur();

    expect(await step.saveAndReadParams()).toMatchObject(params);
  });

  test('a list of numbers takes one number per line', async ({ page }) => {
    const step = await openStepSettings(page, 'glpi.change.create', {});
    const approvers = step.handlerCard.getByLabel('Approvers');

    // The last one is too large for a JavaScript number, which would round it.
    await approvers.fill('7\n12\n9007199254740993');
    await approvers.blur();

    expect(await step.saveAndReadParams()).toEqual({ approvers: [7, 12, '9007199254740993'] });
  });
});
