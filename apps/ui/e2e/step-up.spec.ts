// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Step-up authentication (src/auth/stepUp.ts): a route that needs a fresh
 * sign-in refuses an old one, the user signs in again in a pop-up window, and
 * the action goes ahead on the page it was started from.
 */

import type { Page } from '@playwright/test';

import { expect, test } from './fixtures/base';
import { setupApiMocks } from './mocks/api';
import { accessToken, mockKeycloak } from './mocks/keycloak';
import { parseStepUpChallenge } from '../src/auth/stepUp';

const CHALLENGE =
  'Bearer error="insufficient_user_authentication", ' +
  'error_description="A more recent authentication is required", max_age="300"';

function response(status: number, challenge?: string) {
  return {
    status,
    headers: new Headers(challenge ? { 'WWW-Authenticate': challenge } : {}),
  };
}

test.describe('Step-up challenge @smoke', () => {
  test('a 401 with the step-up error is a challenge, with its max_age', () => {
    expect(parseStepUpChallenge(response(401, CHALLENGE))).toEqual({ maxAge: 300 });
    expect(
      parseStepUpChallenge(response(401, 'Bearer error="insufficient_user_authentication"')),
    ).toEqual({ maxAge: null });
  });

  test('an ordinary refusal is not a challenge', () => {
    expect(parseStepUpChallenge(response(401, 'Bearer'))).toBeNull();
    expect(parseStepUpChallenge(response(401))).toBeNull();
    expect(parseStepUpChallenge(response(401, 'Bearer error="invalid_token"'))).toBeNull();
    // Only a 401 asks for a sign-in.
    expect(parseStepUpChallenge(response(403, CHALLENGE))).toBeNull();
  });
});

/**
 * Refuse the deletion of the external backend until the caller has signed in
 * again: the first token the stand-in Keycloak hands out is "old". Returns
 * the Authorization header of every attempt.
 */
async function requireFreshSignInToDelete(page: Page, refusals = 1): Promise<string[]> {
  const attempts: string[] = [];
  await page.route(/\/api\/settings\/secrets-backends\/backend-external$/, async (route) => {
    if (route.request().method() !== 'DELETE') {
      await route.fallback();
      return;
    }
    attempts.push(route.request().headers()['authorization'] ?? '');
    if (attempts.length <= refusals) {
      await route.fulfill({
        status: 401,
        headers: { 'WWW-Authenticate': CHALLENGE },
        json: {
          detail: 'This action needs a fresh sign-in',
          code: 'step_up_required',
          max_age: 300,
        },
      });
      return;
    }
    await route.fulfill({ status: 204 });
  });
  return attempts;
}

async function startDeleting(page: Page): Promise<void> {
  await page.goto('/settings/backends/backend-external');
  await page.getByRole('button', { name: 'Delete', exact: true }).click();
  await page.getByRole('button', { name: 'Delete Backend' }).click();
  await expect(page.getByRole('heading', { name: 'Confirm it is you' })).toBeVisible();
}

test.describe('Step-up authentication', () => {
  test('signing in again in the pop-up lets the action go ahead', async ({ page }) => {
    await setupApiMocks(page);
    const authorizeRequests = await mockKeycloak(page, { popups: true });
    const attempts = await requireFreshSignInToDelete(page);

    await startDeleting(page);
    // Refused once; the page is still there, with no second sign-in started.
    expect(attempts).toHaveLength(1);
    expect(authorizeRequests).toHaveLength(1);

    const popupOpened = page.waitForEvent('popup');
    await page.getByRole('button', { name: 'Sign in again' }).click();
    const popup = await popupOpened;
    await popup.waitForEvent('close');

    // The sign-in asked for one no older than the API said...
    await expect.poll(() => authorizeRequests.length).toBe(2);
    expect(authorizeRequests[1].searchParams.get('max_age')).toBe('300');
    // ...and the same request went out again, this time accepted.
    await expect.poll(() => attempts.length).toBe(2);
    // With the token of the new sign-in, not the one that was refused.
    expect(attempts).toEqual([`Bearer ${accessToken(1)}`, `Bearer ${accessToken(2)}`]);
    await expect(page.getByRole('heading', { name: 'Confirm it is you' })).toBeHidden();
    await expect(page).toHaveURL(/\/settings$/);
  });

  test('giving up leaves the user signed in, on the same page', async ({ page }) => {
    await setupApiMocks(page);
    const authorizeRequests = await mockKeycloak(page, { popups: true });
    const attempts = await requireFreshSignInToDelete(page);

    await startDeleting(page);
    await page.getByRole('button', { name: 'Cancel' }).last().click();

    await expect(page.getByRole('heading', { name: 'Confirm it is you' })).toBeHidden();
    // Not treated as an expired session: nothing signed in again, nothing was retried.
    await expect(page).toHaveURL(/\/settings\/backends\/backend-external$/);
    expect(authorizeRequests).toHaveLength(1);
    expect(attempts).toHaveLength(1);
  });

  test('a sign-in that does not help is an error, not a loop', async ({ page }) => {
    await setupApiMocks(page);
    const authorizeRequests = await mockKeycloak(page, { popups: true });
    const attempts = await requireFreshSignInToDelete(page, 2);

    await startDeleting(page);
    const popupOpened = page.waitForEvent('popup');
    await page.getByRole('button', { name: 'Sign in again' }).click();
    await (await popupOpened).waitForEvent('close');

    // One retry, refused again: no second prompt, no redirect to sign in.
    await expect.poll(() => attempts.length).toBe(2);
    await expect(page.getByRole('heading', { name: 'Confirm it is you' })).toBeHidden();
    await expect(page).toHaveURL(/\/settings\/backends\/backend-external$/);
    expect(authorizeRequests).toHaveLength(2);
  });
});
