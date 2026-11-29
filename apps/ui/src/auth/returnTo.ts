// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The page to come back to after signing in.
 *
 * OIDC tokens live in sessionStorage, which belongs to one tab, so a link
 * opened in a new tab or window (NetBox's "Open last run", a bookmark, a
 * pasted URL) starts without them and signs in again. Keycloak's SSO session
 * makes that round trip invisible, but its redirect URI is the app's root, so
 * the page the link named used to be lost and the user landed on Home.
 *
 * The address now travels in the OIDC `state`: `signInArgs` puts it there
 * for every `signinRedirect`, oidc-client-ts keeps it for the round trip and
 * hands it back with the signed-in user, and `returnAfterSignIn` goes back to
 * it. Only a path on this origin is ever followed. Anything else - another
 * origin, a protocol-relative `//host`, a backslash (browsers read `/\host`
 * as `//host`), a control character (browsers strip tabs and newlines, so
 * `/<TAB>/host` becomes `//host`) - falls back to `/`.
 */

/** What `signinRedirect` carries through the round trip. */
export interface SignInState {
  returnTo: string;
}

const FALLBACK = '/';

function hasControlCharacter(value: string): boolean {
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    if (code < 0x20 || code === 0x7f) return true;
  }
  return false;
}

/**
 * `value` when it is a path on this origin, `/` otherwise.
 *
 * With `origin`, the path is also resolved against it and must stay there,
 * a second check that does not depend on the rules above being complete.
 */
export function safeReturnTo(value: unknown, origin?: string): string {
  if (typeof value !== 'string') return FALLBACK;
  if (!value.startsWith('/') || value.startsWith('//')) return FALLBACK;
  if (value.includes('\\') || hasControlCharacter(value)) return FALLBACK;
  if (origin !== undefined) {
    try {
      if (new URL(value, origin).origin !== origin) return FALLBACK;
    } catch {
      return FALLBACK;
    }
  }
  return value;
}

/** The arguments every `signinRedirect` takes: the page it was started on. */
export function signInArgs(location: Pick<Location, 'pathname' | 'search' | 'hash'>): {
  state: SignInState;
} {
  return {
    state: { returnTo: safeReturnTo(`${location.pathname}${location.search}${location.hash}`) },
  };
}

/** The page a signed-in user's `state` names, or `/` when it names none that is safe. */
export function returnToFromState(state: unknown, origin?: string): string {
  if (state === null || typeof state !== 'object') return FALLBACK;
  return safeReturnTo((state as { returnTo?: unknown }).returnTo, origin);
}

/**
 * After the sign-in callback: replace the callback URL (`/?code=…&state=…`)
 * with the page the sign-in started on.
 *
 * `replace` must update the router, not only the address bar: a data router
 * (`createBrowserRouter`) does not notice `history.replaceState`, and would
 * keep rendering the callback URL's route.
 */
export function returnAfterSignIn(
  state: unknown,
  replace: (to: string) => Promise<void> | void,
  origin?: string,
): Promise<void> | void {
  return replace(returnToFromState(state, origin));
}
