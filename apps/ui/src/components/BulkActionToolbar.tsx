// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { ReactNode } from 'react';

import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';

export interface BulkActionToolbarAction {
  label: string;
  onClick: () => void;
  icon?: ReactNode;
  variant?: 'default' | 'destructive' | 'outline' | 'secondary' | 'ghost' | 'link';
  disabled?: boolean;
}

interface BulkActionToolbarProps {
  selectedCount: number;
  onClearSelection: () => void;
  actions: BulkActionToolbarAction[];
  itemLabel?: string;
  className?: string;
}

/**
 * BulkActionToolbar - Shared toolbar for table bulk actions.
 *
 * Appears above a selectable table when one or more rows are selected.
 */
export function BulkActionToolbar({
  selectedCount,
  onClearSelection,
  actions,
  itemLabel = 'item',
  className,
}: BulkActionToolbarProps) {
  if (selectedCount === 0) return null;

  const itemText = `${selectedCount} ${itemLabel}${selectedCount === 1 ? '' : 's'} selected`;

  return (
    <div
      role="region"
      aria-label="Bulk actions"
      className={cn(
        'mb-4 flex flex-col gap-3 rounded-md border border-border bg-muted/40 px-4 py-3 sm:flex-row sm:items-center sm:justify-between',
        className,
      )}
    >
      <span className="text-sm font-medium text-foreground">{itemText}</span>
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" variant="outline" size="sm" onClick={onClearSelection}>
          Clear selection
        </Button>
        {actions.map((action) => (
          <Button
            key={action.label}
            type="button"
            size="sm"
            variant={action.variant ?? 'default'}
            disabled={action.disabled}
            onClick={action.onClick}
            className="gap-2"
          >
            {action.icon}
            {action.label}
          </Button>
        ))}
      </div>
    </div>
  );
}
