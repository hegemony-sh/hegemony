// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * `?org=<id or slug>` on any page: open the page in that organization.
 *
 * The active organization is this browser's per-user preference, so a link
 * into one organization's run (a NetBox link to a run in another
 * organization, say) opened by someone whose preference names another one fetched
 * "Run not found". A link names its organization with `?org=`, and when the
 * page loads the AuthProvider switches to it before anything renders, then
 * takes the parameter out of the address. No reload is needed, so none can
 * loop. When the user may not open that organization, the page says so
 * (OrgLinkNotice) instead of showing a bare 404.
 *
 * "May open" is the organization list `/auth/me` returns: the user's
 * memberships, or every active organization for a platform admin. A name
 * that is not on it is refused the same way whether or not it exists, so a
 * link never discloses another tenant.
 */

import type { OrgSummary } from './types';

/** The query parameter a link names its organization with. */
export const ORG_LINK_PARAM = 'org';

/** What a link's `?org=` asks of this page load. */
export type OrgLinkOutcome =
  /** The link names no organization. */
  | { kind: 'none' }
  /** It names the organization that is already active. */
  | { kind: 'current'; org: OrgSummary }
  /** It names another organization the user may open: switch to it. */
  | { kind: 'switch'; org: OrgSummary }
  /** It names an organization the user may not open (or none that exists). */
  | { kind: 'refused'; requested: string };

/** The organization a page's query string asks for, or null. */
export function requestedOrg(search: string): string | null {
  const value = new URLSearchParams(search).get(ORG_LINK_PARAM)?.trim();
  return value ? value : null;
}

/**
 * Decide what `requested` (an id or a slug, either case) means for a user who
 * may open `orgs` and has `activeOrgId` active.
 */
export function resolveOrgLink(
  requested: string | null,
  orgs: readonly OrgSummary[],
  activeOrgId: string | null | undefined,
): OrgLinkOutcome {
  if (requested === null) return { kind: 'none' };
  const wanted = requested.toLowerCase();
  const org =
    orgs.find((candidate) => candidate.id.toLowerCase() === wanted) ??
    orgs.find((candidate) => candidate.slug.toLowerCase() === wanted);
  if (!org) return { kind: 'refused', requested };
  return org.id === activeOrgId ? { kind: 'current', org } : { kind: 'switch', org };
}

/** The address without its `?org=`, everything else kept. */
export function withoutOrgLink(location: Pick<Location, 'pathname' | 'search' | 'hash'>): string {
  const params = new URLSearchParams(location.search);
  params.delete(ORG_LINK_PARAM);
  const search = params.toString();
  return `${location.pathname}${search ? `?${search}` : ''}${location.hash}`;
}
