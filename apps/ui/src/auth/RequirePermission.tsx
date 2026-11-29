// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Route guard that renders permission-denied instead of the wrapped page when
 * the caller cannot access the given API route. Capability-driven (see
 * usePermissions) so it never hardcodes role names: pass the route the page's
 * primary action needs (e.g. POST /secrets for the secret create form).
 */
import type { ReactNode } from 'react';
import { Loader2 } from 'lucide-react';
import { usePermissions } from './usePermissions';
import { PermissionDenied } from '@/components/ui/permission-denied';

interface RequirePermissionProps {
  method: string;
  path: string;
  children: ReactNode;
  message?: string;
}

export function RequirePermission({ method, path, children, message }: RequirePermissionProps) {
  const { can, isLoading } = usePermissions();
  // Capabilities load once and cache; avoid flashing denied while loading.
  if (isLoading) {
    return (
      <div className="flex items-center justify-center py-16" role="status" aria-label="Loading">
        <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" aria-hidden="true" />
      </div>
    );
  }
  if (!can(method, path)) {
    return (
      <PermissionDenied message={message ?? 'You do not have permission to access this page.'} />
    );
  }
  return <>{children}</>;
}
