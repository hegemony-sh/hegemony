// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { FileQuestion } from 'lucide-react';
import * as React from 'react';

import { cn } from '@/lib/utils';

interface EmptyStateProps {
  icon?: React.ReactNode;
  title: string;
  description?: string;
  action?: React.ReactNode;
  /** Optional "Learn more" link (documentation site URL or anchor). */
  helpHref?: string;
  className?: string;
}

/**
 * EmptyState - Displayed when no data exists.
 *
 * Usage:
 * ```tsx
 * <EmptyState
 *   title="No devices found"
 *   description="Create a device to get started."
 *   action={<Button>Add Device</Button>}
 * />
 * ```
 */
export function EmptyState({
  icon,
  title,
  description,
  action,
  helpHref,
  className,
}: EmptyStateProps) {
  return (
    <div className={cn('flex flex-col items-center justify-center py-12 text-center', className)}>
      <div className="mb-4 text-muted-foreground">
        {icon || <FileQuestion className="h-12 w-12" />}
      </div>
      <h3 className="mb-1 text-lg font-medium text-foreground">{title}</h3>
      {description && <p className="mb-4 max-w-sm text-sm text-muted-foreground">{description}</p>}
      {action && <div>{action}</div>}
      {helpHref && (
        <a
          href={helpHref}
          target="_blank"
          rel="noreferrer"
          className="mt-3 text-sm text-primary underline underline-offset-2"
        >
          Learn more
        </a>
      )}
    </div>
  );
}
