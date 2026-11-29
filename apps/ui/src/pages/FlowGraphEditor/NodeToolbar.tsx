// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Node Toolbar - Inline edit/duplicate/delete buttons shown when a node is selected
 */
import { memo } from 'react';
import { Copy, Pencil, Trash2 } from 'lucide-react';

interface NodeToolbarProps {
  onEdit?: () => void;
  onDuplicate?: () => void;
  onDelete?: () => void;
  canDelete?: boolean;
}

export const NodeToolbar = memo(function NodeToolbar({
  onEdit,
  onDuplicate,
  onDelete,
  canDelete = true,
}: NodeToolbarProps) {
  return (
    <div className="absolute -top-2 -right-2 flex gap-0.5 z-10">
      {onEdit && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            onEdit();
          }}
          className="p-1 bg-primary text-primary-foreground rounded-sm hover:bg-primary/90 shadow-sm transition-colors"
          title="Edit node"
        >
          <Pencil className="w-3 h-3" />
        </button>
      )}
      {onDuplicate && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            onDuplicate();
          }}
          className="p-1 bg-muted text-muted-foreground rounded-sm hover:bg-muted/80 shadow-sm transition-colors"
          title="Duplicate node"
        >
          <Copy className="w-3 h-3" />
        </button>
      )}
      {canDelete && onDelete && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            onDelete();
          }}
          className="p-1 bg-destructive text-destructive-foreground rounded-sm hover:bg-destructive/90 shadow-sm transition-colors"
          title="Delete node"
        >
          <Trash2 className="w-3 h-3" />
        </button>
      )}
    </div>
  );
});
