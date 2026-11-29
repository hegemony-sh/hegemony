// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * helpBus - opens the Help drawer from anywhere in the app.
 *
 * The drawer is mounted twice (sidebar and small-screen header) and its
 * content is route-driven, so callers cannot reach it through props. This
 * module is the seam: `openHelp` records an optional deep-link request and
 * emits one window event; the visible drawer instance opens itself, and the
 * drawer content consumes the pending request exactly once. The step
 * editor's Handler tab uses this to open a handler's plugin-shipped page in
 * the drawer instead of embedding documentation between form fields.
 */

const OPEN_HELP_EVENT = 'hegemony:open-help';

export type HelpRequest =
  /** Open the Installed Handlers topic on this handler's page. */
  | { handlerId: string; page?: never }
  /** Open one bundled documentation page, by its docs path. */
  | { page: string; handlerId?: never };

let pending: HelpRequest | null = null;

/** Open the Help drawer, optionally deep-linking into a handler's page. */
export function openHelp(request?: HelpRequest): void {
  pending = request ?? null;
  window.dispatchEvent(new Event(OPEN_HELP_EVENT));
}

/** Take the pending deep-link request, leaving none behind. */
export function consumeHelpRequest(): HelpRequest | null {
  const request = pending;
  pending = null;
  return request;
}

/** Subscribe to open-help events; returns the unsubscribe function. */
export function onOpenHelp(listener: () => void): () => void {
  window.addEventListener(OPEN_HELP_EVENT, listener);
  return () => window.removeEventListener(OPEN_HELP_EVENT, listener);
}
