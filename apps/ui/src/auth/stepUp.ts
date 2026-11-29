// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Step-up authentication: signing in again for one sensitive action.
 *
 * Some API routes (deleting a secret backend, changing permissions) accept a
 * caller only shortly after they signed in. An older sign-in is answered 401
 * with the challenge of RFC 9470:
 *
 *   WWW-Authenticate: Bearer error="insufficient_user_authentication", max_age="300"
 *
 * That is not an expired session, so it must not start the ordinary sign-in
 * redirect, which would lose the page and the action. The API client hands
 * the challenge to the handler AuthProvider registers here; the handler asks
 * the user to sign in again in a pop-up window, and the client then repeats
 * the request with the new token.
 *
 * This module imports nothing, so both the API client and AuthProvider can
 * use it.
 */

/** What the API asked for. */
export interface StepUpChallenge {
  /** The oldest sign-in the API accepts, in seconds; null when it named none. */
  maxAge: number | null;
}

/** Resolves true once a new access token is in place, false when the user gave up. */
export type StepUpHandler = (challenge: StepUpChallenge) => Promise<boolean>;

const STEP_UP_ERROR = 'insufficient_user_authentication';

/** The step-up challenge a response carries, or null when it carries none. */
export function parseStepUpChallenge(
  response: Pick<Response, 'status' | 'headers'>,
): StepUpChallenge | null {
  if (response.status !== 401) return null;
  const header = response.headers.get('WWW-Authenticate') ?? '';
  if (!header.includes(`error="${STEP_UP_ERROR}"`)) return null;
  const maxAge = /max_age="?(\d+)"?/.exec(header);
  return { maxAge: maxAge ? Number(maxAge[1]) : null };
}

let handler: StepUpHandler | null = null;
let pending: Promise<boolean> | null = null;

/** Register who asks the user to sign in again; null when nobody can (auth disabled). */
export function setStepUpHandler(next: StepUpHandler | null): void {
  handler = next;
}

/**
 * Ask the user to sign in again. Requests refused at the same time share one
 * prompt. Resolves false when there is no handler or the user gave up.
 */
export function requestStepUp(challenge: StepUpChallenge): Promise<boolean> {
  if (handler === null) return Promise.resolve(false);
  if (pending === null) {
    pending = handler(challenge)
      .catch(() => false)
      .finally(() => {
        pending = null;
      });
  }
  return pending;
}
