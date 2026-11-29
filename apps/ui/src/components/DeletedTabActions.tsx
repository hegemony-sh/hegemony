// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as React from 'react';
import { RotateCcw, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip';

interface DeletedTabActionsProps {
  onRestore?: (e: React.MouseEvent) => void;
  onDelete?: (e: React.MouseEvent) => void;
  isRestoring?: boolean;
  isDeleting?: boolean;
  restoreTooltip?: string;
  deleteTooltip?: string;
}

/**
 * DeletedTabActions - Toolbar for deleted item actions in deleted tabs.
 *
 * Provides icon-only buttons with tooltips for:
 * - Restore action
 * - Permanent delete action
 *
 * Usage:
 * ```tsx
 * <DeletedTabActions
 *   onRestore={(e) => {
 *     e.stopPropagation();
 *     handleRestoreItem(itemId);
 *   }}
 *   onDelete={(e) => {
 *     e.stopPropagation();
 *     handlePermanentDelete(itemId);
 *   }}
 *   isRestoring={restoring === itemId}
 *   isDeleting={deleting === itemId}
 * />
 * ```
 */
export function DeletedTabActions({
  onRestore,
  onDelete,
  isRestoring = false,
  isDeleting = false,
  restoreTooltip = 'Restore item',
  deleteTooltip = 'Permanently delete',
}: DeletedTabActionsProps) {
  return (
    <TooltipProvider>
      <div className="flex gap-1">
        {onRestore && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                size="sm"
                variant="outline"
                onClick={onRestore}
                disabled={isRestoring || isDeleting}
                className="p-1 h-8 w-8"
                aria-label="Restore"
              >
                <RotateCcw className="h-3.5 w-3.5" />
              </Button>
            </TooltipTrigger>
            <TooltipContent>{restoreTooltip}</TooltipContent>
          </Tooltip>
        )}
        {onDelete && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                size="sm"
                variant="destructive"
                onClick={onDelete}
                disabled={isRestoring || isDeleting}
                className="p-1 h-8 w-8"
                aria-label="Delete permanently"
              >
                <Trash2 className="h-3.5 w-3.5" />
              </Button>
            </TooltipTrigger>
            <TooltipContent>{deleteTooltip}</TooltipContent>
          </Tooltip>
        )}
      </div>
    </TooltipProvider>
  );
}
