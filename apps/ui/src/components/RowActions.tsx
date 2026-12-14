// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { MoreHorizontal } from 'lucide-react';
import * as React from 'react';

import { Button } from '@/components/ui/button';
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuSeparator,
  ContextMenuTrigger,
} from '@/components/ui/context-menu';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { cn } from '@/lib/utils';

export interface RowAction {
  label: string;
  icon?: React.ReactNode;
  onClick: () => void;
  variant?: 'default' | 'destructive';
  disabled?: boolean;
}

interface RowActionsProps {
  actions: RowAction[];
  className?: string;
}

/**
 * RowActions - Dropdown menu for table row actions.
 *
 * Usage:
 * ```tsx
 * <RowActions
 *   actions={[
 *     { label: 'Edit', icon: <Pencil />, onClick: () => handleEdit(item) },
 *     { label: 'Delete', icon: <Trash2 />, onClick: () => handleDelete(item), variant: 'destructive' },
 *   ]}
 * />
 * ```
 */
export function RowActions({ actions, className }: RowActionsProps) {
  if (actions.length === 0) return null;

  // Prevent row click from triggering when clicking on actions
  const handleClick = (e: React.MouseEvent) => {
    e.stopPropagation();
  };

  return (
    <div role="presentation" onClick={handleClick} onKeyDown={(e) => e.stopPropagation()}>
      <DropdownMenu modal={false}>
        <DropdownMenuTrigger asChild>
          <Button variant="ghost" size="icon" className={cn('h-8 w-8', className)}>
            <MoreHorizontal className="h-4 w-4" />
            <span className="sr-only">Open menu</span>
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end">
          {actions.map((action, index) => (
            <React.Fragment key={action.label}>
              {index > 0 && action.variant === 'destructive' && <DropdownMenuSeparator />}
              <DropdownMenuItem
                onSelect={action.onClick}
                disabled={action.disabled}
                className={cn(
                  action.variant === 'destructive' && 'text-destructive focus:text-destructive',
                )}
              >
                {action.icon && <span className="mr-2">{action.icon}</span>}
                {action.label}
              </DropdownMenuItem>
            </React.Fragment>
          ))}
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  );
}

interface RowContextMenuProps {
  actions: RowAction[];
  /** The element right-clicked, usually a table row; it must take a ref. */
  children: React.ReactElement;
}

/**
 * RowContextMenu - The same actions as RowActions, on right-click.
 *
 * Wrap a row in it to offer its "…" menu where the pointer is. With no
 * actions the row is returned as it is, so the browser's own menu shows.
 */
export function RowContextMenu({ actions, children }: RowContextMenuProps) {
  if (actions.length === 0) return children;
  return (
    <ContextMenu modal={false}>
      <ContextMenuTrigger asChild>{children}</ContextMenuTrigger>
      <ContextMenuContent>
        {actions.map((action, index) => (
          <React.Fragment key={action.label}>
            {index > 0 && action.variant === 'destructive' && <ContextMenuSeparator />}
            <ContextMenuItem
              onSelect={action.onClick}
              disabled={action.disabled}
              className={cn(
                action.variant === 'destructive' && 'text-destructive focus:text-destructive',
              )}
            >
              {action.icon && <span className="mr-2">{action.icon}</span>}
              {action.label}
            </ContextMenuItem>
          </React.Fragment>
        ))}
      </ContextMenuContent>
    </ContextMenu>
  );
}
