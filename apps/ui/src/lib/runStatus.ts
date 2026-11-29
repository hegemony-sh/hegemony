// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The one mapping from a run status onto a StatusBadge variant.
 *
 * It lived in three places — the Runs table, the Home page and the "Waiting on
 * You" card — and the copies had already drifted: two of them recognised the
 * legacy `completed`, `error` and `queued` spellings and one did not, so the
 * same run could render green on one card and grey on another two cards away.
 * Colour is how a reader triages this screen, so the mapping is shared.
 */

export type RunStatusVariant =
  | 'pending'
  | 'running'
  | 'success'
  | 'failed'
  | 'cancelled'
  | 'default';

/** Statuses of a run that has not finished: what live views keep polling for. */
export const ACTIVE_RUN_STATUSES: ReadonlySet<string> = new Set([
  'PENDING',
  'RUNNING',
  'PAUSED',
  'WAITING_APPROVAL',
  'WAITING_WINDOW',
]);

export function runStatusVariant(status: string): RunStatusVariant {
  switch (status.toLowerCase()) {
    // `completed`, `error` and `queued` are legacy spellings still present in
    // older run rows; they mean the same thing and must colour the same.
    case 'success':
    case 'completed':
      return 'success';
    case 'failed':
    case 'error':
      return 'failed';
    case 'running':
      return 'running';
    case 'cancelled':
      return 'cancelled';
    case 'pending':
    case 'queued':
    case 'waiting_approval':
    case 'waiting_window':
    case 'paused':
      return 'pending';
    default:
      return 'default';
  }
}
