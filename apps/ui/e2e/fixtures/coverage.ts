// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Playwright coverage fixture for collecting Chromium V8 code coverage.
 *
 * Coverage data is written to .v8-coverage/ and reported via:
 *   npm run coverage:report
 */
import { test as base, Page } from '@playwright/test';
import * as fs from 'node:fs';
import * as path from 'node:path';
import { fileURLToPath } from 'node:url';
import { randomUUID } from 'node:crypto';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
// Navigate from e2e/fixtures to the UI root for .v8-coverage
const V8_OUTPUT_DIR = path.join(__dirname, '../../.v8-coverage');
const COVERAGE_ENABLED = process.env.COVERAGE === 'true';

/**
 * Collect V8 coverage from page and write to .v8-coverage/
 * Only active when COVERAGE=true environment variable is set.
 */
export async function collectCoverage(page: Page, testTitle: string): Promise<void> {
  if (!COVERAGE_ENABLED) return;

  try {
    const jsCoverage = await page.coverage.stopJSCoverage();
    if (!jsCoverage || jsCoverage.length === 0) return;

    if (!fs.existsSync(V8_OUTPUT_DIR)) {
      fs.mkdirSync(V8_OUTPUT_DIR, { recursive: true });
    }

    const sanitizedTitle = testTitle.replace(/[^a-zA-Z0-9]/g, '_').slice(0, 50);
    const fileName = `coverage-${sanitizedTitle}-${randomUUID()}.json`;
    const filePath = path.join(V8_OUTPUT_DIR, fileName);
    fs.writeFileSync(filePath, JSON.stringify(jsCoverage), 'utf8');
  } catch {
    // Coverage not available (browser context doesn't support it or page error)
  }
}

/**
 * Extended test fixture that collects coverage after each test.
 */
export const test = base.extend<{ coveragePage: Page }>({
  coveragePage: async ({ page }, use, testInfo) => {
    if (COVERAGE_ENABLED) {
      await page.coverage.startJSCoverage({
        resetOnNavigation: false,
        reportAnonymousScripts: false,
      });
    }
    await use(page);
    await collectCoverage(page, testInfo.title);
  },
});

/**
 * Global setup: ensure .v8-coverage directory exists and is clean
 */
export function globalSetup(): void {
  if (fs.existsSync(V8_OUTPUT_DIR)) {
    // Clean previous coverage data
    const files = fs.readdirSync(V8_OUTPUT_DIR);
    for (const file of files) {
      if (file.endsWith('.json')) {
        fs.unlinkSync(path.join(V8_OUTPUT_DIR, file));
      }
    }
  } else {
    fs.mkdirSync(V8_OUTPUT_DIR, { recursive: true });
  }
}

export { expect } from '@playwright/test';
