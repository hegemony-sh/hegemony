// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Authentication types for Hegemony UI.
 */

/**
 * OIDC configuration from the API.
 */
export interface AuthConfig {
  auth_enabled: boolean;
  issuer: string;
  client_id: string;
  audience: string;
}

/**
 * A single organization the user belongs to (or the active one), as
 * returned by `/auth/me` (multi-tenancy).
 */
export interface OrgSummary {
  id: string;
  slug: string;
  name: string;
  role: string | null;
  /** True for the deployment's designated shared organization. */
  is_shared?: boolean;
}

/**
 * Authenticated user information.
 */
export interface User {
  sub: string;
  username: string;
  email: string | null;
  realm_roles: string[];
  client_roles: string[];
  groups: string[];
  all_roles: string[];
  is_service_account: boolean;
  service_account_client_id: string | null;
  // Multi-tenancy (optional for backward compatibility with older APIs /
  // the mock provider).
  orgs?: OrgSummary[];
  active_org?: OrgSummary | null;
  effective_roles?: string[];
  is_platform_admin?: boolean;
}

/**
 * Authentication state.
 */
export interface AuthState {
  isLoading: boolean;
  isAuthenticated: boolean;
  user: User | null;
  accessToken: string | null;
  error: string | null;
}
