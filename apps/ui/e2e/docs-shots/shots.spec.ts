// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Documentation screenshot generation (the docs-shots Playwright project).
 *
 * Renders each screen named in manifest.json against the same mocked API the
 * E2E suite uses, with a fixed viewport and a frozen clock, and writes the
 * PNG into docs/assets/screenshots/. Screenshots in documentation are always
 * generated this way - refresh with `task docs:screenshots`. The project only
 * exists when DOCS_SHOTS=true, so ordinary E2E runs never produce images.
 *
 * Pixel output is not byte-deterministic across platforms (font rasterizing,
 * antialiasing), so no gate diffs these files; tests/docs/test_screenshots.py
 * instead enforces that every documentation image comes from this manifest.
 */

import { fileURLToPath } from 'node:url';

import { test } from '../fixtures/base';
import { setupApiMocks } from '../mocks/api';
import { getAllFlows } from '../mocks/factories';
import manifest from './manifest.json' with { type: 'json' };

const outputDir = fileURLToPath(new URL('../../../../docs/assets/screenshots/', import.meta.url));

/** The one moment every screenshot is taken at, so timestamps never churn. */
const FROZEN_TIME = new Date('2026-01-15T10:30:00Z');

function resolveRoute(route: string): string {
  return route.replace(':flowId', getAllFlows()[0].id);
}

for (const shot of manifest.shots) {
  test(`screenshot: ${shot.name}`, async ({ page }) => {
    await page.clock.setFixedTime(FROZEN_TIME);
    await setupApiMocks(page);

    await page.goto(`/${resolveRoute(shot.route)}`, { waitUntil: 'networkidle' });
    await page.locator('main').waitFor();
    // Let lazy chunks, icons, and the graph canvas settle before capturing.
    await page.waitForTimeout(1000);

    await page.screenshot({
      path: `${outputDir}${shot.name}.png`,
      animations: 'disabled',
      caret: 'hide',
    });
  });
}
