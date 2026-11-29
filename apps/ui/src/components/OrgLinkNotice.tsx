// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * OrgLinkNotice - why a link that named an organization (`?org=`) did not
 * open in it: the user is not a member, or loading it failed.
 *
 * The page below then shows the user's own active organization, where the
 * linked run or flow usually does not exist, so without this the link would
 * end in a bare "not found". Shown above the page until dismissed or until
 * the user moves to another page. See src/auth/orgLink.ts.
 */

import { useEffect, useRef } from 'react';
import { useLocation } from 'react-router-dom';
import { AlertTriangle, X } from 'lucide-react';

import { useAuth } from '@/auth/useAuth';

export function OrgLinkNotice() {
  const { orgLinkRefused, dismissOrgLinkRefused, activeOrg } = useAuth();
  const { pathname } = useLocation();
  // The notice is about the page the link opened; it goes with that page.
  const shownOn = useRef(pathname);
  useEffect(() => {
    if (orgLinkRefused === null) {
      shownOn.current = pathname;
    } else if (pathname !== shownOn.current) {
      dismissOrgLinkRefused();
    }
  }, [dismissOrgLinkRefused, orgLinkRefused, pathname]);

  if (orgLinkRefused === null) return null;
  const shownOrg = activeOrg ? (
    <span className="font-medium">{activeOrg.name}</span>
  ) : (
    'your organization'
  );
  return (
    <div
      role="alert"
      className="mb-4 flex items-start gap-2 rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-sm text-foreground"
    >
      <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-warning" aria-hidden="true" />
      {orgLinkRefused.reason === 'unavailable' ? (
        <p className="flex-1">
          This link is for the organization{' '}
          <span className="font-medium">&ldquo;{orgLinkRefused.org}&rdquo;</span>, which could not
          be opened just now, so this page shows {shownOrg} instead. Open the link again to retry.
        </p>
      ) : (
        <p className="flex-1">
          This link is for the organization{' '}
          <span className="font-medium">&ldquo;{orgLinkRefused.org}&rdquo;</span>, and your account
          is not a member of it, so this page shows {shownOrg} instead. Ask an administrator of that
          organization to add you, then open the link again.
        </p>
      )}
      <button
        type="button"
        aria-label="Dismiss"
        onClick={dismissOrgLinkRefused}
        className="rounded-sm p-0.5 text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <X className="h-4 w-4" aria-hidden="true" />
      </button>
    </div>
  );
}
