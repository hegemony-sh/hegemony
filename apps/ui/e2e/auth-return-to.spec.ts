// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Unit tests (no browser) for coming back to the linked page after signing
 * in (src/auth/returnTo.ts). A link opened in a new tab has no tokens yet, so
 * it signs in again; the page it named rides in the OIDC state, and only a
 * path on this origin is ever followed.
 *
 * @smoke
 */

import { expect, test } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { mockKeycloak } from './mocks/keycloak';
import {
  returnAfterSignIn,
  returnToFromState,
  safeReturnTo,
  signInArgs,
} from '../src/auth/returnTo';

const ORIGIN = 'https://hegemony.example';

test.describe('Sign-in return address @smoke', () => {
  test('a sign-in carries the whole address it started on', () => {
    expect(signInArgs({ pathname: '/runs/abc', search: '?org=netops', hash: '#logs' })).toEqual({
      state: { returnTo: '/runs/abc?org=netops#logs' },
    });
    expect(signInArgs({ pathname: '/', search: '', hash: '' })).toEqual({
      state: { returnTo: '/' },
    });
  });

  test('the callback returns to the page the state names', async () => {
    const replaced: string[] = [];
    await returnAfterSignIn(
      { returnTo: '/runs/abc?org=netops#logs' },
      (to) => {
        replaced.push(to);
      },
      ORIGIN,
    );
    expect(replaced).toEqual(['/runs/abc?org=netops#logs']);
  });

  test('a callback without a usable state lands on the root', async () => {
    for (const state of [undefined, null, {}, '/runs/abc', { returnTo: 7 }, { returnTo: '' }]) {
      const replaced: string[] = [];
      await returnAfterSignIn(state, (to) => {
        replaced.push(to);
      });
      expect(replaced, JSON.stringify(state)).toEqual(['/']);
    }
  });

  test('paths on this origin are kept as they are', () => {
    for (const path of ['/', '/home', '/runs/abc', '/runs?status=FAILED&since=24h', '/a#b']) {
      expect(safeReturnTo(path)).toBe(path);
      expect(safeReturnTo(path, ORIGIN)).toBe(path);
    }
  });

  test('anything that could leave the origin falls back to the root', () => {
    const unsafe = [
      '//evil.example/runs',
      '///evil.example',
      'https://evil.example/runs',
      'http:/evil.example',
      'javascript:alert(1)',
      'runs/abc',
      '',
      '/\\evil.example',
      '\\\\evil.example',
      '/runs\\..\\..\\evil',
      // Browsers strip tabs and newlines, turning these into //evil.example.
      '/\t/evil.example',
      '/\n/evil.example',
      '/\u0000/evil.example',
    ];
    for (const value of unsafe) {
      expect(safeReturnTo(value), JSON.stringify(value)).toBe('/');
      expect(safeReturnTo(value, ORIGIN), JSON.stringify(value)).toBe('/');
      expect(returnToFromState({ returnTo: value }, ORIGIN), JSON.stringify(value)).toBe('/');
    }
  });

  test('a value that is not a string falls back to the root', () => {
    for (const value of [undefined, null, 42, {}, ['/runs']]) {
      expect(safeReturnTo(value)).toBe('/');
    }
  });
});

test.describe('Signing in from a link', () => {
  test('a run opened in a new tab is the page shown after signing in', async ({ page }) => {
    await setupApiMocks(page);
    const authorizeRequests = await mockKeycloak(page);

    // A fresh tab: no tokens in its sessionStorage, so it signs in first.
    await page.goto('/runs/run-1?view=logs#latest');

    // The round trip went through the app root, which is the redirect URI...
    await expect.poll(() => authorizeRequests.length).toBe(1);
    expect(authorizeRequests[0].searchParams.get('redirect_uri')).toMatch(/^http:\/\/[^/]+\/$/);
    // ...and the app came back to the run, rendered by the router, not just
    // written into the address bar (that alone would show Home).
    await expect(page).toHaveURL(/\/runs\/run-1\?view=logs#latest$/);
    await expect(page.getByRole('link', { name: 'Back to Runs' })).toBeVisible({ timeout: 15000 });
    await expect(page.getByText('upgrade-router-2026-01-17-001').first()).toBeVisible();
  });
});
