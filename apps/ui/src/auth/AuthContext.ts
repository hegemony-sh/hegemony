// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Auth context type definitions.
 *
 * Separated from AuthProvider.tsx to enable clean imports without circular dependencies.
 */

import { createContext } from 'react';

import type { OrgSummary, User } from './types';

/**
 * Auth context value.
 */
export interface AuthContextValue {
  isLoading: boolean;
  isAuthenticated: boolean;
  user: User | null;
  accessToken: string | null;
  accountManagementUrl: string | null;
  keycloakManagementUrl: string | null;
  error: string | null;
  login: () => void;
  logout: () => void;
  hasRole: (role: string) => boolean;
  hasAnyRole: (roles: string[]) => boolean;
  // Multi-tenancy
  /** Organizations the user belongs to. */
  orgs: OrgSummary[];
  /** The currently active organization, if resolved. */
  activeOrg: OrgSummary | null;
  /** True when the user is a platform super-admin (realm role `admin`). */
  isPlatformAdmin: boolean;
  /**
   * Switch the active organization: persists the choice and reloads so the
   * whole app (which has no central request cache) re-fetches under the new
   * `X-Org-Id`.
   */
  switchOrg: (orgId: string) => void;
  /**
   * Re-fetch /auth/me so org membership data (the org switcher) reflects
   * org create/rename/delete without a full page reload.
   */
  refreshUser: () => Promise<void>;
  /**
   * The organization a link named with `?org=` that did not open, until
   * dismissed (see orgLink.ts). Null when there is nothing to say.
   */
  orgLinkRefused: OrgLinkRefusal | null;
  dismissOrgLinkRefused: () => void;
}

/**
 * Why a `?org=` link did not open in its organization: the user may not open
 * it, or it failed to load (the user is a member, but /auth/me failed).
 */
export interface OrgLinkRefusal {
  /** The organization as the link named it. */
  org: string;
  reason: 'not_member' | 'unavailable';
}

export const AuthContext = createContext<AuthContextValue | null>(null);
