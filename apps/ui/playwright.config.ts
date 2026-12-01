// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { createServer } from 'node:net';
import { defineConfig, devices } from '@playwright/test';

const enableCoverage = process.env.COVERAGE === 'true';
const isCI = !!process.env.CI;

/**
 * Terminal live-buffer size for the E2E dev server. Exported so the spec that
 * drives the trim derives its fixture size from the same number instead of
 * hardcoding one that could silently drift out of range.
 */
export const E2E_MAX_TERMINAL_LINES = 200;

/**
 * Port for local runs. Stable on purpose: `reuseExistingServer` below can only
 * attach to a server it can predict, and keeping one warm across runs is the
 * single biggest saving in the edit-test loop.
 */
const LOCAL_DEV_PORT = 5173;

/**
 * Ask the kernel for a free port, then hand it back.
 *
 * CI runs on self-hosted runners that are separate users on ONE host, so they
 * share a loopback interface: `127.0.0.1:5173` is a single global resource, and
 * two E2E jobs anywhere in the repository used to collide on it. Playwright
 * refuses to reuse a server under CI (correctly -- it would attach to whatever
 * that other job built and report a pass on the wrong code), so the second job
 * to start simply failed before running a single test.
 *
 * Binding port 0 makes the kernel pick from the ephemeral range and guarantees
 * the port is free at that instant. It is closed again before Vite claims it,
 * which leaves a sub-millisecond window where something else could take it --
 * hence `--strictPort` at the call site, so that case fails immediately and
 * says so, rather than letting Vite slide to the next port and leaving
 * Playwright to poll a URL nothing is serving until it times out.
 */
async function reserveEphemeralPort(): Promise<number> {
  return new Promise<number>((resolve, reject) => {
    const probe = createServer();
    // Close on a failed listen too, so the handle cannot outlive the attempt,
    // and drop the listener once listening so a later close-time error cannot
    // try to settle this promise a second time.
    const fail = (error: Error) => probe.close(() => reject(error));
    probe.once('error', fail);
    probe.listen({ host: '127.0.0.1', port: 0 }, () => {
      probe.removeListener('error', fail);
      const address = probe.address();
      if (address === null || typeof address === 'string') {
        probe.close(() => reject(new Error('probe socket reported no port')));
        return;
      }
      const { port } = address;
      probe.close(() => resolve(port));
    });
  });
}

/**
 * Read an integer override from the environment, or throw saying why not.
 *
 * `Number(process.env.X) || fallback` looks equivalent and silently swallows a
 * typo: `Number('abc')` is NaN, NaN is falsy, so the fallback applies and
 * someone who meant to pin a value gets a different one with no warning. An
 * out-of-range value is worse -- it reaches Vite or Playwright and fails there,
 * a long way from the mistake.
 */
function intFromEnv(name: string, min: number, max: number): number | undefined {
  const raw = process.env[name];
  if (raw === undefined || raw.trim() === '') {
    return undefined;
  }
  const value = Number(raw);
  if (!Number.isInteger(value) || value < min || value > max) {
    throw new Error(
      `${name} must be an integer between ${min} and ${max}, but was ${JSON.stringify(raw)}.`,
    );
  }
  return value;
}

/**
 * Settle on one port for the whole run.
 *
 * Playwright re-evaluates this config file in every worker process, so a bare
 * call to reserveEphemeralPort() here runs once per worker: the main process
 * starts Vite on its port while each worker navigates to a different one, and
 * every test dies with ERR_CONNECTION_REFUSED. The port is therefore published
 * into the environment the workers inherit, so they read the number the main
 * process already chose instead of probing for one of their own.
 *
 * This cannot be caught locally: outside CI the port is a constant, so every
 * process agrees whether or not the publishing works.
 */
async function resolvePort(): Promise<number> {
  const explicit = intFromEnv('E2E_PORT', 1, 65535);
  if (explicit !== undefined) {
    return explicit;
  }
  if (!isCI) {
    return LOCAL_DEV_PORT;
  }
  const reserved = await reserveEphemeralPort();
  process.env.E2E_PORT = String(reserved);
  return reserved;
}

const port = await resolvePort();
const baseURL = `http://127.0.0.1:${port}`;

export default defineConfig({
  testDir: './e2e',
  fullyParallel: true,
  forbidOnly: isCI,
  retries: isCI ? 2 : 0,
  // Every test mocks its own API surface through `page.route` (see
  // e2e/mocks/api.ts) and Playwright gives each test its own browser context,
  // so nothing is shared between them but the Vite dev server -- which only
  // serves modules and holds no per-test state. Workers are separate
  // processes, so module-level state in the mocks is per-worker too. The suite
  // is therefore safe to parallelise; it was previously pinned to one worker
  // in CI, which made it the longest job in the pipeline by a wide margin.
  workers: intFromEnv('E2E_WORKERS', 1, 64) ?? 4,
  // In CI, `github` turns each failure into an annotation on its spec line (on
  // the run page and in the pull request), and the HTML report is the
  // artifact for digging deeper. Each CI shard writes a report of its own.
  reporter: isCI ? [['github'], ['html', { open: 'never' }]] : 'list',

  // Global setup for coverage cleanup
  globalSetup: enableCoverage ? './e2e/global-setup.ts' : undefined,

  use: {
    baseURL,
    trace: 'on-first-retry',
    screenshot: 'only-on-failure',
    video: 'on-first-retry',
  },

  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'] },
      testIgnore: /docs-shots\//,
    },
    // Documentation screenshots (docs/assets/screenshots/): opt-in via
    // DOCS_SHOTS=true (npm run shots / task docs:screenshots) so ordinary
    // E2E runs never produce images. Fixed viewport for stable framing.
    ...(process.env.DOCS_SHOTS === 'true'
      ? [
          {
            name: 'docs-shots',
            testMatch: /docs-shots\/.*\.spec\.ts/,
            use: { ...devices['Desktop Chrome'], viewport: { width: 1280, height: 800 } },
          },
        ]
      : []),
  ],

  webServer: {
    // Use same dev server for both normal and coverage runs
    command: `${enableCoverage ? 'COVERAGE=true ' : ''}npm run dev -- --host 127.0.0.1 --port ${port} --strictPort`,
    url: baseURL,
    reuseExistingServer: !isCI,
    timeout: 120000,
    env: {
      // The terminal's live buffer drops its oldest lines past this many and
      // recovers them from the REST history. At the production default of
      // 50000 no mocked stream can reach the trim, so the recovery path
      // would be untestable. Low enough for a fixture to cross deliberately,
      // far above what every other spec streams (tens of lines), so only the
      // spec that means to trim does.
      HEGEMONY_UI_MAX_TERMINAL_LINES: String(E2E_MAX_TERMINAL_LINES),
    },
  },
});
