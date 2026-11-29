// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { createRunListItem } from './mocks/factories';

test.describe('Home dashboard', () => {
  test('renders Platform Health when the capability check allows it', async ({ page }) => {
    await setupApiMocks(page);

    await page.goto('/home');

    await expect(page.getByRole('heading', { level: 1, name: 'Home' })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByText('Platform Health')).toBeVisible();
  });

  test('does not request platform health when the capability lookup fails', async ({ page }) => {
    await setupApiMocks(page);

    // Registered after setupApiMocks so it wins: capabilities 500s and keeps
    // 500ing past the single retry, which is the state that used to slip
    // through. can() fails open on an unknown route, and with no data every
    // route is unknown — so a gate that only waits for isLoading would fire
    // this request for a user who is not a platform admin.
    let capabilityAttempts = 0;
    await page.route('**/api/auth/capabilities', async (route) => {
      if (route.request().method() === 'GET') {
        capabilityAttempts += 1;
        await route.fulfill({ status: 500, json: { detail: 'capability lookup failed' } });
      } else {
        await route.fallback();
      }
    });

    let platformHealthRequested = false;
    await page.route('**/api/platform/health', async (route) => {
      platformHealthRequested = true;
      await route.fulfill({ status: 403, json: { detail: 'forbidden' } });
    });

    // Org health is admin-only too and shares the same gate, so a capability
    // lookup that fails must withhold both.
    let orgHealthRequested = false;
    await page.route(/\/api\/dashboard\/org-health(\?.*)?$/, async (route) => {
      orgHealthRequested = true;
      await route.fulfill({ status: 403, json: { detail: 'forbidden' } });
    });

    await page.goto('/home');

    // The rest of the dashboard still renders — failing closed hides the
    // admin-only card, it does not break the page for everyone.
    await expect(page.getByRole('heading', { level: 1, name: 'Home' })).toBeVisible({
      timeout: 15000,
    });

    // Synchronise on the query giving up rather than on wall-clock time: it
    // retries once, so two attempts means it has settled into its error state.
    // Asserting before that point passes for the wrong reason — while the
    // fetch is still in flight the old isLoading-only gate also withheld the
    // request, so the test would go green against the very bug it covers.
    await expect.poll(() => capabilityAttempts, { timeout: 15000 }).toBeGreaterThanOrEqual(2);
    // Now let the resulting re-render happen. A gate that only waited for
    // isLoading would fire the request here.
    await expect(page.getByText('Platform Health')).toHaveCount(0);
    await expect(page.getByText('Org Health')).toHaveCount(0);
    await page.waitForTimeout(1500);
    expect(platformHealthRequested).toBe(false);
    expect(orgHealthRequested).toBe(false);
  });
});

test.describe('Home dashboard content', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('stat tiles link to exactly what they counted', async ({ page }) => {
    await page.goto('/home');
    await expect(page.getByRole('heading', { level: 1, name: 'Home' })).toBeVisible({
      timeout: 15000,
    });

    // The tile's number is scoped to a status and a window, so the list it
    // opens has to carry both or the two disagree.
    const failed = page.getByRole('link', { name: /Failed \(24h\)/ });
    await expect(failed).toBeVisible();
    // Flat, because the figures count child runs, which the grouped list
    // folds under their top-level run.
    await expect(failed).toHaveAttribute('href', '/runs?status=FAILED&since=24h&children=flat');
    await expect(page.getByRole('link', { name: /Succeeded \(24h\)/ })).toHaveAttribute(
      'href',
      '/runs?status=SUCCESS&since=24h&children=flat',
    );
  });

  test('a stat tile opens exactly the runs it counted', async ({ page }) => {
    // Two failures inside the 24h the tile counts, one success that must not
    // be counted, and one failure too old for the window.
    const hoursAgo = (hours: number) => new Date(Date.now() - hours * 60 * 60 * 1000).toISOString();
    await setupApiMocks(page, {
      runs: [
        createRunListItem({ name: 'recent-failure-a', status: 'FAILED', finished_at: hoursAgo(1) }),
        createRunListItem({ name: 'recent-failure-b', status: 'FAILED', finished_at: hoursAgo(3) }),
        createRunListItem({ name: 'recent-success', status: 'SUCCESS', finished_at: hoursAgo(2) }),
        createRunListItem({ name: 'ancient-failure', status: 'FAILED', finished_at: hoursAgo(72) }),
      ],
    });

    await page.goto('/home');
    const failedTile = page.getByRole('link', { name: /Failed \(24h\)/ });
    await expect(failedTile).toBeVisible({ timeout: 15000 });
    // The count element specifically, not the tile's whole text: the caption
    // beneath it also carries a number, and asserting on the tile as a whole
    // matched that instead — the assertion passed with the count hard-coded.
    await expect(failedTile.locator('p.text-3xl')).toHaveText('2');

    await failedTile.click();
    await expect(page).toHaveURL(/\/runs\?status=FAILED&since=24h&children=flat/);
    const table = page.locator('table');
    await expect(table.getByText('recent-failure-a')).toBeVisible({ timeout: 15000 });
    await expect(table.getByText('recent-failure-b')).toBeVisible();
    await expect(table.getByText('recent-success')).toHaveCount(0);
    await expect(table.getByText('ancient-failure')).toHaveCount(0);
  });

  test('shows what is waiting on the user and what is coming up', async ({ page }) => {
    await page.goto('/home');

    await expect(page.getByText('Waiting on You')).toBeVisible({ timeout: 15000 });
    await expect(page.getByText('Coming Up')).toBeVisible();
  });

  test('publishes both charts as screen-reader tables', async ({ page }) => {
    await page.goto('/home');
    await expect(page.getByRole('heading', { level: 1, name: 'Home' })).toBeVisible({
      timeout: 15000,
    });

    // recharts renders bare SVG with no accessible values, so these tables
    // are the only route this data has to assistive tech.
    await expect(page.getByRole('table', { name: 'Run outcomes per UTC day' })).toBeAttached();
    await expect(
      page.getByRole('table', { name: 'Duration of successful runs per UTC day' }),
    ).toBeAttached();
  });

  test('shows org health above platform health, with what only an admin can fix', async ({
    page,
  }) => {
    await page.goto('/home');
    await expect(page.getByRole('heading', { level: 1, name: 'Home' })).toBeVisible({
      timeout: 15000,
    });

    const orgHealth = page.getByText('Org Health');
    await expect(orgHealth).toBeVisible();
    // Scope widens down the page: the organization, then the deployment.
    // Reading the other order would put a cross-tenant view above a tenant one.
    const platformHealth = page.getByText('Platform Health');
    await expect(platformHealth).toBeVisible();
    const positions = await page.evaluate(() => {
      const find = (text: string) =>
        [...document.querySelectorAll('div')].find((el) => el.textContent?.trim() === text);
      const org = find('Org Health');
      const platform = find('Platform Health');
      if (!org || !platform) return null;
      return org.compareDocumentPosition(platform) & Node.DOCUMENT_POSITION_FOLLOWING;
    });
    expect(positions).toBeTruthy();

    // The fixture has an overdue schedule, so the verdict and the call to
    // action both have to show; a card that only ever renders "Healthy" would
    // pass a weaker assertion.
    await expect(page.getByText('Needs attention')).toBeVisible();
    await expect(page.getByText(/Due over .* ago and not fired/)).toBeVisible();
  });

  test('org health links only where the link matches the count', async ({ page }) => {
    // Seed a failure the card will report and the runs list can show, so the
    // row's number and the rows behind its link come from one dataset.
    const failed = createRunListItem({
      name: 'nightly-backup-failure',
      flow_name: 'Ledger Reconcile',
      status: 'FAILED',
      started_at: new Date(Date.now() - 2 * 60 * 60 * 1000).toISOString(),
      finished_at: new Date(Date.now() - 60 * 60 * 1000).toISOString(),
      created_at: new Date(Date.now() - 2 * 60 * 60 * 1000).toISOString(),
    });
    await setupApiMocks(page, { runs: [failed] });

    await page.goto('/home');
    await expect(page.getByText('Org Health')).toBeVisible({ timeout: 15000 });

    // A failing flow opens that flow's failures over the 24h the row counted.
    // Exact: the seeded run also shows in Recent Runs, whose row names its flow.
    const flowLink = page.getByRole('link', { name: 'Ledger Reconcile', exact: true });
    await expect(flowLink).toHaveAttribute(
      'href',
      '/runs?status=FAILED&flow=Ledger%20Reconcile&since=24h&children=flat',
    );
    // A person's run count windows on run creation so that work still in
    // flight counts, while the run list can only bound completion. There is no
    // URL that expresses the counted set, so the name renders as plain text
    // rather than as a link to a different set of runs.
    await expect(page.getByText('alice', { exact: true })).toBeVisible();
    await expect(page.getByRole('link', { name: 'alice', exact: true })).toHaveCount(0);

    // Follow the flow link last, since it leaves the page. An href-only
    // assertion passes just as happily when the link opens an empty list,
    // which is the failure mode worth guarding.
    await flowLink.click();
    await expect(page).toHaveURL(/\/runs\?status=FAILED/);
    await expect(page.locator('table').getByText('nightly-backup-failure')).toBeVisible({
      timeout: 15000,
    });
  });

  test('a permitted health card that fails to load says so', async ({ page }) => {
    // Registered after the defaults so it wins.
    await page.route(/\/api\/dashboard\/org-health(\?.*)?$/, async (route) => {
      await route.fulfill({ status: 500, json: { detail: 'health service unavailable' } });
    });

    await page.goto('/home');
    await expect(page.getByRole('heading', { level: 1, name: 'Home' })).toBeVisible({
      timeout: 15000,
    });

    // The capability check admitted this reader, so an absent card would read
    // as "you are not an admin" rather than "this is broken".
    await expect(page.getByText('Org Health')).toBeVisible({ timeout: 15000 });
    await expect(page.getByText('Unavailable')).toBeVisible();
  });

  test('org health does not link an org admin into a platform-only screen', async ({ page }) => {
    // Provider configuration is platform-scoped, so the card's own audience is
    // refused there. Serve a capability set that says so, rather than the
    // fail-open empty one the default mock uses.
    await page.route('**/api/auth/capabilities', async (route) => {
      if (route.request().method() === 'GET') {
        await route.fulfill({
          status: 200,
          json: {
            items: [
              { method: 'GET', path: '/inventory/providers', allowed: false, policy: 'admin' },
            ],
          },
        });
      } else {
        await route.fallback();
      }
    });

    await page.goto('/home');
    await expect(page.getByText('Org Health')).toBeVisible({ timeout: 15000 });

    // Scoped to this card: Platform Health renders the same summary line for
    // the whole deployment, and it keeps its link — its audience can follow it.
    const orgCard = page
      .locator('div')
      .filter({ hasText: /^Org Health/ })
      .first();
    await expect(orgCard.getByText('0 overdue · 0 never synced')).toBeVisible();
    // The figures still render — knowing your inventory is stale is useful
    // even when fixing it is someone else's job — but not as a link that 403s.
    await expect(orgCard.getByRole('link', { name: /overdue.*never synced/ })).toHaveCount(0);
  });

  test('the my-work links carry every identifier the count matched', async ({ page }) => {
    await page.goto('/home');
    await expect(page.getByText('Waiting on You')).toBeVisible({ timeout: 15000 });

    // The backend counts `created_by IN (username, sub)`, so a run recorded
    // under the subject is included. Carrying only the username would open a
    // subset; carrying neither — which is what an empty username used to do —
    // would drop the filter entirely and list the whole organization.
    const inFlight = page.getByRole('link', { name: /my runs in flight/ });
    await expect(inFlight).toHaveAttribute('href', /[?&]by=dev(&|$)/);
    await expect(inFlight).toHaveAttribute('href', /[?&]by=dev-user(&|$)/);
  });

  test('the window selector also moves the org health window', async ({ page }) => {
    const orgHealthWindows: string[] = [];
    page.on('request', (request) => {
      const url = new URL(request.url());
      if (url.pathname.endsWith('/api/dashboard/org-health')) {
        orgHealthWindows.push(url.searchParams.get('window_days') ?? '');
      }
    });

    await page.goto('/home');
    await expect(page.getByText('Org Health')).toBeVisible({ timeout: 15000 });
    await expect.poll(() => orgHealthWindows).toContain('7');

    await page.getByRole('button', { name: '30d', exact: true }).click();
    // Sign-ins and contributors are windowed figures, so the card has to
    // follow the selector rather than sitting on a fixed seven days.
    await expect.poll(() => orgHealthWindows).toContain('30');
    // The card's own subtitle, not the stat tiles' captions, which also
    // spell the window out.
    await expect(
      page.getByText('Default Organization \u00b7 last 30d \u00b7 organization admins only'),
    ).toBeVisible();
  });

  test('the window selector round-trips through the URL', async ({ page }) => {
    const windowRequests: string[] = [];
    page.on('request', (request) => {
      const url = new URL(request.url());
      if (url.pathname.endsWith('/api/dashboard/stats')) {
        windowRequests.push(url.searchParams.get('window_days') ?? '');
      }
    });

    await page.goto('/home');
    await expect(page.getByRole('heading', { level: 1, name: 'Home' })).toBeVisible({
      timeout: 15000,
    });
    // A bare /home stays bare, matching the Runs page's rule.
    await expect(page).toHaveURL(/\/home$/);

    await page.getByRole('button', { name: '30d', exact: true }).click();
    await expect(page).toHaveURL(/[?&]window=30/);
    await expect.poll(() => windowRequests).toContain('30');

    // Surviving a reload is the entire point of moving this off useState.
    await page.reload();
    await expect(page.getByRole('button', { name: '30d', exact: true })).toHaveAttribute(
      'aria-pressed',
      'true',
    );

    // Returning to the default clears the parameter rather than writing 7.
    await page.getByRole('button', { name: '7d', exact: true }).click();
    await expect(page).toHaveURL(/\/home$/);
  });

  test('an unusable window value falls back instead of reaching the API', async ({ page }) => {
    const windowRequests: string[] = [];
    page.on('request', (request) => {
      const url = new URL(request.url());
      if (url.pathname.endsWith('/api/dashboard/stats')) {
        windowRequests.push(url.searchParams.get('window_days') ?? '');
      }
    });

    await page.goto('/home?window=9999');
    await expect(page.getByRole('heading', { level: 1, name: 'Home' })).toBeVisible({
      timeout: 15000,
    });

    await expect(page.getByRole('button', { name: '7d', exact: true })).toHaveAttribute(
      'aria-pressed',
      'true',
    );
    // Assert positively that the fallback reached the API: a bare
    // `not.toContain` would also pass before any request had been made.
    await expect.poll(() => windowRequests).toContain('7');
    expect(windowRequests).not.toContain('9999');
  });
});
