// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/** Helpers for local vs provider-sourced inventory resources. */
import type { Device, Site } from '@/api/contract';

type InventorySourceResource = Pick<Device | Site, 'provider_id'>;

export function isExternalSource(resource: InventorySourceResource | null | undefined) {
  return (resource?.provider_id || 'local') !== 'local';
}

const ORG_SUFFIX = /:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/**
 * A provider id as a badge should read it: `{type}:{name}`, without the org
 * UUID a provider outside the default organization carries as a third segment.
 * The full id stays available for a tooltip.
 */
export function providerSourceLabel(providerId: string | null | undefined): string {
  const id = providerId || 'local';
  return id.replace(ORG_SUFFIX, '');
}

/**
 * The provider's own web page for a resource, from `descriptive.provider_url`.
 *
 * Provider plugins populate this, so the value is untrusted: only absolute
 * http(s) URLs are returned, which keeps a `javascript:` or `data:` URL from
 * reaching an anchor's href. Returns null when absent or unusable.
 */
export function providerUrl(descriptive: unknown): string | null {
  if (typeof descriptive !== 'object' || descriptive === null) return null;
  const raw = (descriptive as Record<string, unknown>).provider_url;
  if (typeof raw !== 'string' || raw.trim() === '') return null;
  try {
    const parsed = new URL(raw);
    return parsed.protocol === 'https:' || parsed.protocol === 'http:' ? parsed.toString() : null;
  } catch {
    return null;
  }
}
