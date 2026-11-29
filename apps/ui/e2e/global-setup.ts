// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Global setup for Playwright E2E tests with coverage.
 * Clears previous coverage data before test run.
 */
import { globalSetup as setupCoverage } from './fixtures/coverage';

export default function globalSetup(): void {
  // Only run coverage setup when COVERAGE=true
  if (process.env.COVERAGE === 'true') {
    setupCoverage();
  }
}
