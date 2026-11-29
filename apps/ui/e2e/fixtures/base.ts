// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Base test fixture for all E2E tests.
 *
 * This fixture extends Playwright's base test with:
 * - Coverage collection (when COVERAGE=true)
 * - Any other shared test fixtures
 *
 * Usage in test files:
 *   import { test, expect } from './fixtures/base';
 */
import { test as base, expect } from '@playwright/test';
import { collectCoverage } from './coverage';
import { ensureApiMockTracking, getUnhandledApiRequests } from '../mocks/api';

/**
 * Extended test fixture that automatically:
 * - Optionally waits for network idle after navigation (via options)
 * - Collects coverage after each test (when COVERAGE=true)
 */
export const test = base.extend({
  page: async ({ page }, use, testInfo) => {
    const coverageEnabled = process.env.COVERAGE === 'true';

    // Override goto to optionally wait for network idle
    const originalGoto = page.goto.bind(page);
    page.goto = async (url, options) => {
      const response = await originalGoto(url, {
        waitUntil: options?.waitUntil ?? 'domcontentloaded',
        ...options,
      });
      // Only wait for networkidle if explicitly requested via waitUntil option
      if (options?.waitUntil === 'networkidle') {
        await page.waitForLoadState('networkidle');
      }
      return response;
    };

    if (coverageEnabled) {
      await page.coverage.startJSCoverage({
        resetOnNavigation: false,
        reportAnonymousScripts: false,
      });
    }

    await ensureApiMockTracking(page);

    await use(page);
    // Collect coverage after test completes
    await collectCoverage(page, testInfo.title);

    // Fail loudly if the app called any /api/* endpoint that setupApiMocks did not
    // mock — a missing mock or a frontend/API contract drift. Recorded by the
    // catch-all route in mocks/api.ts; asserted here for a clean per-test message.
    const unhandled = getUnhandledApiRequests(page);
    expect(unhandled, `Unmocked API requests detected:\n${unhandled.join('\n')}`).toEqual([]);
  },
});

export { expect };
