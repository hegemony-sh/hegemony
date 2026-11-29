// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { cva, type VariantProps } from 'class-variance-authority';
import * as React from 'react';

import { cn } from '@/lib/utils';

const statusBadgeVariants = cva(
  'inline-flex items-center gap-1.5 rounded-md px-2 py-0.5 text-xs font-medium',
  {
    variants: {
      status: {
        // Run/Step statuses. Tinted ones carry a light-theme pair (pale tint,
        // dark text) beside the dark-theme one; see lib/badge-tones.ts.
        pending: 'bg-muted text-muted-foreground',
        queued: 'bg-muted text-muted-foreground',
        running: 'bg-blue-100 text-blue-800 dark:bg-blue-600/20 dark:text-blue-400',
        completed: 'bg-green-100 text-green-800 dark:bg-green-600/20 dark:text-green-400',
        success: 'bg-green-100 text-green-800 dark:bg-green-600/20 dark:text-green-400',
        failed: 'bg-red-100 text-red-800 dark:bg-red-600/20 dark:text-red-400',
        error: 'bg-red-100 text-red-800 dark:bg-red-600/20 dark:text-red-400',
        cancelled: 'bg-yellow-100 text-yellow-900 dark:bg-yellow-600/20 dark:text-yellow-400',
        skipped: 'bg-muted text-muted-foreground',
        paused: 'bg-yellow-100 text-yellow-900 dark:bg-yellow-600/20 dark:text-yellow-400',
        // Inventory sync outcome: devices and sites fresh, some object types not
        partial: 'bg-yellow-100 text-yellow-900 dark:bg-yellow-600/20 dark:text-yellow-400',
        // Device statuses
        active: 'bg-green-100 text-green-800 dark:bg-green-600/20 dark:text-green-400',
        inactive: 'bg-muted text-muted-foreground',
        maintenance: 'bg-yellow-100 text-yellow-900 dark:bg-yellow-600/20 dark:text-yellow-400',
        // Generic
        default: 'bg-muted text-muted-foreground',
      },
    },
    defaultVariants: {
      status: 'default',
    },
  },
);

export interface StatusBadgeProps
  extends React.HTMLAttributes<HTMLSpanElement>, VariantProps<typeof statusBadgeVariants> {
  showDot?: boolean;
}

/**
 * StatusBadge - Consistent status indicators with appropriate colors.
 *
 * Usage:
 * ```tsx
 * <StatusBadge status="running">Running</StatusBadge>
 * <StatusBadge status="completed" showDot>Completed</StatusBadge>
 * ```
 */
export function StatusBadge({
  className,
  status,
  showDot = false,
  children,
  ...props
}: StatusBadgeProps) {
  return (
    <span className={cn(statusBadgeVariants({ status }), className)} {...props}>
      {showDot && (
        <span
          className={cn('h-1.5 w-1.5 rounded-full', {
            'bg-muted-foreground':
              status === 'pending' ||
              status === 'queued' ||
              status === 'default' ||
              status === 'inactive' ||
              status === 'skipped',
            'bg-blue-400': status === 'running',
            'bg-green-400': status === 'completed' || status === 'success' || status === 'active',
            'bg-red-400': status === 'failed' || status === 'error',
            'bg-yellow-400':
              status === 'cancelled' || status === 'paused' || status === 'maintenance',
          })}
        />
      )}
      {children}
    </span>
  );
}
