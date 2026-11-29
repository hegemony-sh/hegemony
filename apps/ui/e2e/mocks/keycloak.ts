// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * A stand-in Keycloak for tests that run the real OIDC sign-in: the UI's
 * auth config turned on, discovery, an authorize endpoint that signs the user
 * straight back in (as an SSO session does), and a token endpoint. The
 * tokens are unsigned; oidc-client-ts does not verify an ID token's
 * signature, the API does, and the API is mocked too.
 */

import type { BrowserContext, Page } from '@playwright/test';

import { E2E_DEV_USER } from './api';

export const ISSUER = 'http://localhost:8081/realms/hegemony';

function base64url(value: object): string {
  return Buffer.from(JSON.stringify(value)).toString('base64url');
}

/**
 * Stand in for Keycloak: discovery, an authorize endpoint that signs the user
 * straight back in (as an SSO session does), and a token endpoint. Returns
 * the authorize requests it saw.
 *
 * With `popups`, the windows the page opens get the same stand-in: a step-up
 * signs in again in a pop-up, which a page's own routes do not reach.
 */
export async function mockKeycloak(page: Page, options: { popups?: boolean } = {}): Promise<URL[]> {
  const state: KeycloakState = { authorizeRequests: [], nonce: null, issued: 0 };
  await installKeycloak(page, state);
  // A page's routes win over its context's, so the page keeps its own.
  if (options.popups) {
    const context = page.context();
    await installKeycloak(context, state);
    // The pop-up loads the app, which asks who is signed in. Without this the
    // request leaves the browser and Vite's proxy fails on the absent API.
    await context.route('**/api/auth/me', (route) =>
      route.request().method() === 'GET'
        ? route.fulfill({ status: 200, json: E2E_DEV_USER })
        : route.fallback(),
    );
  }
  return state.authorizeRequests;
}

/** What the page and its pop-ups share: one sign-in can span both. */
interface KeycloakState {
  authorizeRequests: URL[];
  nonce: string | null;
  /** Tokens handed out so far: each sign-in gets its own access token. */
  issued: number;
}

/** The access token of the first sign-in, and of each one after it. */
export function accessToken(signIn: number): string {
  return signIn === 1 ? 'e2e-access-token' : `e2e-access-token-${signIn}`;
}

async function installKeycloak(page: Page | BrowserContext, state: KeycloakState): Promise<void> {
  await page.route('**/api/auth/config', (route) =>
    route.fulfill({
      status: 200,
      json: {
        auth_enabled: true,
        issuer: ISSUER,
        client_id: 'hegemony-ui',
        audience: 'hegemony-api',
      },
    }),
  );
  await page.route('**/realms/hegemony/.well-known/openid-configuration', (route) =>
    route.fulfill({
      status: 200,
      headers: { 'access-control-allow-origin': '*' },
      json: {
        issuer: ISSUER,
        authorization_endpoint: `${ISSUER}/protocol/openid-connect/auth`,
        token_endpoint: `${ISSUER}/protocol/openid-connect/token`,
        jwks_uri: `${ISSUER}/protocol/openid-connect/certs`,
        end_session_endpoint: `${ISSUER}/protocol/openid-connect/logout`,
        response_types_supported: ['code'],
        code_challenge_methods_supported: ['S256'],
      },
    }),
  );
  await page.route('**/realms/hegemony/protocol/openid-connect/auth**', async (route) => {
    const url = new URL(route.request().url());
    state.authorizeRequests.push(url);
    state.nonce = url.searchParams.get('nonce');
    const back = new URL(url.searchParams.get('redirect_uri') as string);
    back.searchParams.set('code', 'e2e-code');
    back.searchParams.set('state', url.searchParams.get('state') as string);
    await route.fulfill({ status: 302, headers: { location: back.toString() } });
  });
  await page.route('**/realms/hegemony/protocol/openid-connect/token', async (route) => {
    const now = Math.floor(Date.now() / 1000);
    const claims = { iss: ISSUER, aud: 'hegemony-ui', sub: 'e2e-user', iat: now, exp: now + 3600 };
    await route.fulfill({
      status: 200,
      headers: { 'access-control-allow-origin': '*' },
      json: {
        access_token: accessToken((state.issued += 1)),
        id_token: `${base64url({ alg: 'none', typ: 'JWT' })}.${base64url(state.nonce ? { ...claims, nonce: state.nonce } : claims)}.`,
        token_type: 'Bearer',
        expires_in: 3600,
      },
    });
  });
}
