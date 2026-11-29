// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Where switching organization lands.
 *
 * A page for one resource (a flow, a run, the form that edits or duplicates
 * a schedule) shows something owned by the organization being left, so
 * reloading it under the new one only fetches a 404. Such a page lands on its
 * list instead. A list, or any page not tied to one resource, reloads in place.
 *
 * The rule is read off the route table rather than kept beside it, so a new
 * route is covered the day it is added: a route is for one resource when its
 * path has a `:param` segment or a `new` segment, and its list is the nearest
 * route above it that has neither.
 */

import { matchRoutes, type RouteObject } from 'react-router-dom';

function isResourceSegment(segment: string): boolean {
  return segment.startsWith(':') || segment === 'new';
}

function isResourcePath(path: string): boolean {
  return path.split('/').some(isResourceSegment);
}

/**
 * The list page to land on when switching organization from `pathname`, or
 * `null` when the page should simply reload.
 *
 * `routes` is the app's flat route table (every path relative to `/`).
 */
export function orgSwitchLandingPath(routes: RouteObject[], pathname: string): string | null {
  const matches = matchRoutes(routes, pathname);
  const path = matches?.[matches.length - 1].route.path;
  if (!path || !isResourcePath(path)) {
    return null;
  }

  const listPaths = new Set(
    routes.flatMap((route) => (route.path && !isResourcePath(route.path) ? [route.path] : [])),
  );

  // Walk up from the first resource segment: not every prefix is a route
  // (`file-repositories/files/:fileId` has no `file-repositories/files`).
  const segments = path.split('/');
  for (let end = segments.findIndex(isResourceSegment); end > 0; end--) {
    const candidate = segments.slice(0, end).join('/');
    if (listPaths.has(candidate)) {
      return `/${candidate}`;
    }
  }
  return '/';
}
