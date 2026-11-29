// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { Device } from '@/api/contract';

type TagFields = Pick<Device, 'tags' | 'tags_local'>;

/**
 * The tags a device presents. `tags` is what the inventory provider reports
 * (or what an operator set on a local device); `tags_local` is the
 * operator-owned overlay beside it, which a sync never writes. The overlay
 * wins for the keys it names and the provider's tags fill the rest - the same
 * rule device search and the run form's picker apply on the server. Merge per
 * key rather than preferring one map wholesale: `tags_local || tags` reads as
 * a fallback but never is one, because an empty object is truthy, so an empty
 * overlay would hide every provider tag.
 */
export function effectiveTags(device: TagFields): Record<string, unknown> {
  return { ...(device.tags ?? {}), ...(device.tags_local ?? {}) };
}

/** The keys whose shown value comes from the local overlay. */
export function overlayKeys(device: TagFields): Set<string> {
  return new Set(Object.keys(device.tags_local ?? {}));
}

export const OVERLAY_TAG_TITLE = 'Set locally; the provider sync leaves this tag alone';
