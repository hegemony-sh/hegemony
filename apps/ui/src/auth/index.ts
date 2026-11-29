// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Authentication module for Hegemony UI.
 *
 * Implements OIDC authentication with Keycloak using PKCE flow.
 */

export { AuthProvider } from './AuthProvider';
export { useAuth } from './useAuth';
export { usePermissions } from './usePermissions';
export type { PermissionChecker } from './usePermissions';
export { RequireAuth } from './RequireAuth';
export { RequireRole } from './RequireRole';
export { RequirePermission } from './RequirePermission';
export type { AuthContextValue } from './AuthContext';
export type { AuthConfig, OrgSummary, User } from './types';
