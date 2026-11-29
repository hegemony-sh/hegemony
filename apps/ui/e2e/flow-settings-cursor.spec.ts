// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { mockData } from './mocks/factories';

/**
 * Regression test for flow-settings text inputs.
 *
 * Ensures typing in the Settings tab keeps the caret anchored at the typed position
 * instead of jumping to the end of the text value.
 */
test.describe('Flow Settings cursor regression @smoke', () => {
  test('description field keeps the caret at the insertion point while typing', async ({
    page,
  }) => {
    await setupApiMocks(page);

    await page.route(
      /\/api\/flows\/(?!step-handler-types(\?|$)|step-tag-keys(\?|$))[^/?]+(\?.*)?$/,
      async (route) => {
        if (route.request().method() !== 'GET') {
          await route.fallback();
          return;
        }

        await route.fulfill({
          status: 200,
          json: {
            ...mockData.flows.preChangeChecks,
            description: 'initial description',
            definition_json: {
              graph: {
                nodes: [],
                edges: [],
              },
            },
          },
        });
      },
    );

    await page.route('**/api/flows/*/versioning-info', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          committed_version: 1,
          draft_hash: 'mock-hash',
          committed_hash: 'mock-hash',
          draft_updated_at: new Date().toISOString(),
          is_dirty: false,
        },
      });
    });

    await page.route('**/api/flows/*/attachments', async (route) => {
      if (route.request().method() === 'GET') {
        await route.fulfill({ status: 200, json: [] });
      } else {
        await route.fallback();
      }
    });

    await page.goto(`/flows/${mockData.flows.preChangeChecks.id}/edit`);
    await page.waitForURL('**/flows/*/edit');

    await page.getByRole('tab', { name: 'Settings' }).click();
    const descriptionField = page.getByPlaceholder('Enter flow description');
    await expect(descriptionField).toBeVisible();

    await descriptionField.click();
    await descriptionField.fill('abc');

    const caretBefore = await page.evaluate(() => {
      const textarea = document.querySelector(
        'textarea[placeholder="Enter flow description"]',
      ) as HTMLTextAreaElement | null;
      if (!textarea) return null;
      textarea.focus();
      textarea.setSelectionRange(1, 1);
      return {
        selectionStart: textarea.selectionStart,
        selectionEnd: textarea.selectionEnd,
        value: textarea.value,
      };
    });

    expect(caretBefore).toEqual({ selectionStart: 1, selectionEnd: 1, value: 'abc' });

    await page.keyboard.type('X');

    const caretAfter = await page.evaluate(() => {
      const textarea = document.querySelector(
        'textarea[placeholder="Enter flow description"]',
      ) as HTMLTextAreaElement | null;
      return textarea
        ? {
            selectionStart: textarea.selectionStart,
            selectionEnd: textarea.selectionEnd,
            value: textarea.value,
          }
        : null;
    });

    expect(caretAfter).toEqual({ selectionStart: 2, selectionEnd: 2, value: 'aXbc' });
  });
});
