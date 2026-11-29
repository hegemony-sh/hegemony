// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Route guard that renders a permission-denied notice instead of the wrapped
 * page when the caller lacks the required role. Used to gate create/edit form
 * routes so an unauthorized user cannot open the form and only discover the
 * restriction on submit.
 */
import type { ReactNode } from 'react';
import { useAuth } from './useAuth';
import { PermissionDenied } from '@/components/ui/permission-denied';

interface RequireRoleProps {
  role: string;
  children: ReactNode;
  message?: string;
}

export function RequireRole({ role, children, message }: RequireRoleProps) {
  const { hasRole } = useAuth();
  if (!hasRole(role)) {
    return <PermissionDenied message={message ?? `This page requires the ${role} role.`} />;
  }
  return <>{children}</>;
}
