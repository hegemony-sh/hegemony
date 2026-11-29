// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Provider trees can carry aggregation nodes - a NetBox region or site group -
 * as sites that other sites hang from. The provider stamps `node_type` on them
 * (in tags and descriptive) so a UI can tell one from a place with equipment.
 */

interface NodeFields {
  tags?: Record<string, unknown> | null;
  descriptive?: Record<string, unknown> | null;
}

/** The aggregation kind a provider stamped on a node, or null for a place with equipment. */
export function siteNodeType(site: NodeFields): string | null {
  const candidates = [site.tags?.node_type, site.descriptive?.node_type];
  for (const value of candidates) {
    if (typeof value === 'string' && value.trim()) return value.trim();
  }
  return null;
}

/** "region" -> "Region", "site_group" -> "Site group". */
export function siteNodeTypeLabel(kind: string): string {
  const words = kind.replace(/[_-]+/g, ' ').trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** The tags to show as chips: the node_type marker is rendered as a badge instead. */
export function siteDisplayTags<T>(tags: Record<string, T> | null | undefined): Record<string, T> {
  return Object.fromEntries(Object.entries(tags ?? {}).filter(([key]) => key !== 'node_type'));
}
