// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * `?org=<id or slug>` on any page opens it in that organization
 * (src/auth/orgLink.ts): the rules, the page with the development auth
 * (one organization), and the real OIDC provider switching organizations
 * before the page renders, after the sign-in a new tab goes through.
 */

import { expect, test } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import { createRunListItem } from './mocks/factories';
import { mockKeycloak } from './mocks/keycloak';
import type { OrgSummary } from '../src/auth/types';
import { requestedOrg, resolveOrgLink, withoutOrgLink } from '../src/auth/orgLink';

const DEFAULT_ORG: OrgSummary = {
  id: '00000000-0000-0000-0000-000000000001',
  slug: 'default',
  name: 'Default',
  role: 'admin',
};
const TEAM_ORG: OrgSummary = {
  id: '6f1c2d3e-0000-4000-8000-00000000c1a0',
  slug: 'netops',
  name: 'Network Operations',
  role: 'operator',
};

test.describe('Organization links @smoke', () => {
  test('reads the organization a query string names', () => {
    expect(requestedOrg('?org=netops')).toBe('netops');
    expect(requestedOrg('?status=FAILED&org=%20netops%20')).toBe('netops');
    expect(requestedOrg('?org=')).toBeNull();
    expect(requestedOrg('?status=FAILED')).toBeNull();
    expect(requestedOrg('')).toBeNull();
  });

  test('switches to an organization named by slug or id, in any case', () => {
    const orgs = [DEFAULT_ORG, TEAM_ORG];
    expect(resolveOrgLink('netops', orgs, DEFAULT_ORG.id)).toEqual({
      kind: 'switch',
      org: TEAM_ORG,
    });
    expect(resolveOrgLink('NETOPS', orgs, DEFAULT_ORG.id)).toEqual({
      kind: 'switch',
      org: TEAM_ORG,
    });
    expect(resolveOrgLink(TEAM_ORG.id.toUpperCase(), orgs, DEFAULT_ORG.id)).toEqual({
      kind: 'switch',
      org: TEAM_ORG,
    });
  });

  test('leaves the active organization alone', () => {
    expect(resolveOrgLink('netops', [DEFAULT_ORG, TEAM_ORG], TEAM_ORG.id)).toEqual({
      kind: 'current',
      org: TEAM_ORG,
    });
  });

  test('refuses an organization the user may not open, existing or not', () => {
    expect(resolveOrgLink('netops', [DEFAULT_ORG], DEFAULT_ORG.id)).toEqual({
      kind: 'refused',
      requested: 'netops',
    });
    expect(resolveOrgLink('netops', [], null)).toEqual({ kind: 'refused', requested: 'netops' });
  });

  test('a page without the parameter asks for nothing', () => {
    expect(resolveOrgLink(null, [DEFAULT_ORG], DEFAULT_ORG.id)).toEqual({ kind: 'none' });
  });

  test('takes only the parameter out of the address', () => {
    expect(withoutOrgLink({ pathname: '/runs/abc', search: '?org=netops', hash: '' })).toBe(
      '/runs/abc',
    );
    expect(
      withoutOrgLink({
        pathname: '/runs',
        search: '?status=FAILED&org=netops&since=24h',
        hash: '#x',
      }),
    ).toBe('/runs?status=FAILED&since=24h#x');
  });
});

test.describe('Organization links on a page', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('a link for the active organization opens as it is', async ({ page }) => {
    await page.goto('/runs/run-1?org=default');

    await expect(page.getByRole('link', { name: 'Back to Runs' })).toBeVisible({ timeout: 15000 });
    await expect(page).toHaveURL(/\/runs\/run-1$/);
    await expect(page.getByText('This link is for the organization')).toHaveCount(0);
  });

  test('a link for an organization the user is not in says so', async ({ page }) => {
    await page.goto('/runs/run-1?org=netops');

    const notice = page.getByRole('alert').filter({ hasText: 'This link is for the organization' });
    await expect(notice).toContainText('“netops”');
    await expect(notice).toContainText('not a member of it, so this page shows Default instead');
    await expect(page).toHaveURL(/\/runs\/run-1$/);

    await notice.getByRole('button', { name: 'Dismiss' }).click();
    await expect(notice).toHaveCount(0);
  });

  test('the notice goes with the page it was about', async ({ page }) => {
    await page.goto('/runs/run-1?org=netops');
    const notice = page.getByRole('alert').filter({ hasText: 'This link is for the organization' });
    await expect(notice).toBeVisible({ timeout: 15000 });

    await page.getByRole('link', { name: 'Back to Runs' }).click();
    await expect(page).toHaveURL(/\/runs$/);
    await expect(notice).toHaveCount(0);
  });
});

/**
 * /auth/me for a member of Default and Network Operations, honouring X-Org-Id as the API
 * does, or resolving Default whatever it asks for when `honourHeader` is off.
 * With `failInTeam`, a request in Network Operations fails as a dropped connection would.
 */
async function mockTwoOrgUser(
  page: Page,
  {
    honourHeader = true,
    failInTeam = false,
  }: { honourHeader?: boolean; failInTeam?: boolean } = {},
): Promise<Array<string | null>> {
  const orgHeaders: Array<string | null> = [];
  await page.route('**/api/auth/me', async (route) => {
    const header = route.request().headers()['x-org-id'] ?? null;
    orgHeaders.push(header);
    if (failInTeam && header === TEAM_ORG.id) {
      await route.abort('connectionreset');
      return;
    }
    const active = honourHeader && header === TEAM_ORG.id ? TEAM_ORG : DEFAULT_ORG;
    await route.fulfill({
      status: 200,
      json: {
        sub: 'e2e-user',
        username: 'alice',
        email: 'alice@example.test',
        realm_roles: [],
        client_roles: [],
        groups: [],
        all_roles: ['operator'],
        is_service_account: false,
        service_account_client_id: null,
        orgs: [DEFAULT_ORG, TEAM_ORG],
        active_org: active,
        effective_roles: ['operator', 'viewer'],
        is_platform_admin: false,
      },
    });
  });
  return orgHeaders;
}

test.describe('Organization links after signing in', () => {
  test('a run link to another organization opened in a new tab opens there', async ({ page }) => {
    await setupApiMocks(page, {
      runs: [createRunListItem({ id: 'team-run', name: 'renew-web-01-2026-10-18' })],
    });
    await mockKeycloak(page);
    const orgHeaders = await mockTwoOrgUser(page);
    const runRequestOrgs: Array<string | undefined> = [];
    page.on('request', (request) => {
      if (new URL(request.url()).pathname === '/api/runs/team-run') {
        runRequestOrgs.push(request.headers()['x-org-id']);
      }
    });
    // This browser's preference names Default.
    await page.addInitScript((orgId) => {
      window.localStorage.setItem('hegemony.activeOrg.e2e-user', orgId);
      window.localStorage.setItem('hegemony.activeOrgId', orgId);
    }, DEFAULT_ORG.id);

    await page.goto('/runs/team-run?org=netops');

    await expect(page.getByText('renew-web-01-2026-10-18').first()).toBeVisible({
      timeout: 15000,
    });
    // The sign-in kept the parameter; the provider then asked again in Network Operations,
    // before the page fetched anything, and took the parameter away.
    await expect(page).toHaveURL(/\/runs\/team-run$/);
    expect(orgHeaders).toEqual([DEFAULT_ORG.id, TEAM_ORG.id]);
    expect(runRequestOrgs.length).toBeGreaterThan(0);
    expect(new Set(runRequestOrgs)).toEqual(new Set([TEAM_ORG.id]));
    // Switching through a link is a switch like the sidebar's: it sticks.
    expect(
      await page.evaluate(() => window.localStorage.getItem('hegemony.activeOrg.e2e-user')),
    ).toBe(TEAM_ORG.id);
    await expect(page.getByText('This link is for the organization')).toHaveCount(0);
  });

  test('a previous user’s organization is not sent before sign-in completes', async ({ page }) => {
    // The active organization is one value per browser. Another user signed
    // out here and left theirs behind; this user has no stored preference.
    const theirOrg = '00000000-0000-4000-8000-0000000000ee';
    await setupApiMocks(page);
    await mockKeycloak(page);
    await mockTwoOrgUser(page);
    const sentOrgs: Array<string | undefined> = [];
    page.on('request', (request) => {
      const path = new URL(request.url()).pathname;
      if (path.startsWith('/api/') && path !== '/api/auth/me') {
        sentOrgs.push(request.headers()['x-org-id']);
      }
    });
    await page.addInitScript((orgId) => {
      window.localStorage.setItem('hegemony.activeOrgId', orgId);
    }, theirOrg);

    await page.goto('/runs/run-1');

    await expect(page.getByRole('link', { name: 'Back to Runs' })).toBeVisible({ timeout: 15000 });
    expect(sentOrgs.length).toBeGreaterThan(0);
    expect(sentOrgs).not.toContain(theirOrg);
  });

  test('a stored organization the user is no longer in is forgotten', async ({ page }) => {
    // A rebuilt instance gives its organizations new ids, so this browser's
    // preference names one that no longer exists.
    const goneOrg = '00000000-0000-4000-8000-0000000000ff';
    await setupApiMocks(page);
    await mockKeycloak(page);
    const orgHeaders = await mockTwoOrgUser(page);
    await page.addInitScript((orgId) => {
      window.localStorage.setItem('hegemony.activeOrg.e2e-user', orgId);
    }, goneOrg);

    await page.goto('/runs/run-1');

    await expect(page.getByRole('link', { name: 'Back to Runs' })).toBeVisible({ timeout: 15000 });
    // Asked once with the stale id, then again without it.
    expect(orgHeaders.slice(0, 2)).toEqual([goneOrg, null]);
    expect(
      await page.evaluate(() => window.localStorage.getItem('hegemony.activeOrg.e2e-user')),
    ).toBe(DEFAULT_ORG.id);
  });

  test('a stored organization the server still resolves is kept', async ({ page }) => {
    // The membership list can come back empty when its lookup fails; the
    // active organization the server resolved still confirms the preference.
    await setupApiMocks(page);
    await mockKeycloak(page);
    const orgHeaders: Array<string | null> = [];
    await page.route('**/api/auth/me', async (route) => {
      orgHeaders.push(route.request().headers()['x-org-id'] ?? null);
      await route.fulfill({
        status: 200,
        json: {
          sub: 'e2e-user',
          username: 'alice',
          email: 'alice@example.test',
          realm_roles: [],
          client_roles: [],
          groups: [],
          all_roles: ['operator'],
          is_service_account: false,
          service_account_client_id: null,
          orgs: [],
          active_org: TEAM_ORG,
          effective_roles: ['operator', 'viewer'],
          is_platform_admin: false,
        },
      });
    });
    await page.addInitScript((orgId) => {
      window.localStorage.setItem('hegemony.activeOrg.e2e-user', orgId);
    }, TEAM_ORG.id);

    await page.goto('/runs/run-1');

    await expect(page.getByRole('link', { name: 'Back to Runs' })).toBeVisible({ timeout: 15000 });
    expect(orgHeaders[0]).toBe(TEAM_ORG.id);
    expect(orgHeaders).not.toContain(null);
    expect(
      await page.evaluate(() => window.localStorage.getItem('hegemony.activeOrg.e2e-user')),
    ).toBe(TEAM_ORG.id);
  });

  test('a link the API will not open in that organization says so', async ({ page }) => {
    await setupApiMocks(page);
    await mockKeycloak(page);
    const orgHeaders = await mockTwoOrgUser(page, { honourHeader: false });

    await page.goto('/runs/run-1?org=netops');

    const notice = page.getByRole('alert').filter({ hasText: 'This link is for the organization' });
    await expect(notice).toContainText('“netops”', { timeout: 15000 });
    await expect(notice).toContainText('this page shows Default instead');
    expect(orgHeaders).toEqual([null, TEAM_ORG.id]);
    await expect(page).toHaveURL(/\/runs\/run-1$/);
  });

  test('a linked organization that fails to load leaves the user signed in', async ({ page }) => {
    await setupApiMocks(page);
    await mockKeycloak(page);
    const orgHeaders = await mockTwoOrgUser(page, { failInTeam: true });
    const runRequestOrgs: Array<string | undefined> = [];
    page.on('request', (request) => {
      if (new URL(request.url()).pathname === '/api/runs/run-1') {
        runRequestOrgs.push(request.headers()['x-org-id']);
      }
    });

    await page.goto('/runs/run-1?org=netops');

    // Signed in on the first answer, in its organization, and told why.
    await expect(page.getByRole('link', { name: 'Back to Runs' })).toBeVisible({ timeout: 15000 });
    const notice = page.getByRole('alert').filter({ hasText: 'This link is for the organization' });
    await expect(notice).toContainText('“netops”, which could not be opened just now');
    await expect(notice).toContainText('this page shows Default instead');
    // The user menu names the user only once /auth/me has been taken in.
    await expect(page.getByText('alice', { exact: true })).toBeVisible();
    await expect(page).toHaveURL(/\/runs\/run-1$/);
    expect(orgHeaders).toEqual([null, TEAM_ORG.id]);
    expect(runRequestOrgs.length).toBeGreaterThan(0);
    expect(new Set(runRequestOrgs)).toEqual(new Set([DEFAULT_ORG.id]));
    expect(
      await page.evaluate(() => window.localStorage.getItem('hegemony.activeOrg.e2e-user')),
    ).toBe(DEFAULT_ORG.id);
  });
});
