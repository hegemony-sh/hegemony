// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Shared table cell rendering utilities for consistent styling across DataTables.
 */
import { Copy, Pencil, Trash2 } from 'lucide-react';
import { RowActions, RowAction } from '../components/RowActions';

/**
 * Render a badge-styled cell (e.g., platform, type, category)
 */
export function BadgeCell({
  children,
  variant = 'accent',
  uppercase = true,
}: {
  children: React.ReactNode;
  variant?: 'accent' | 'success' | 'muted' | 'warning' | 'destructive';
  uppercase?: boolean;
}) {
  const variantClasses = {
    accent: 'bg-accent/20 text-accent-foreground',
    success: 'bg-green-600/20 text-green-400',
    muted: 'bg-muted text-muted-foreground',
    warning: 'bg-amber-600/20 text-amber-500',
    destructive: 'bg-destructive/20 text-destructive',
  };

  return (
    <span
      className={`inline-flex items-center rounded px-2 py-0.5 text-xs font-medium ${variantClasses[variant]} ${uppercase ? 'uppercase' : ''}`}
    >
      {children}
    </span>
  );
}

/**
 * Badge marking a resource that belongs to the deployment's shared
 * organization — visible in this org read-only.
 *
 * With `onClick` (see `useSharedOrgSwitch`) the badge becomes a button that
 * switches the session into the shared organization, where members can edit
 * the resource.
 */
export function SharedBadge({ onClick }: { onClick?: (() => void) | null }) {
  const className =
    'inline-flex items-center rounded px-2 py-0.5 text-xs font-medium bg-accent/20 text-accent-foreground';

  if (onClick) {
    return (
      <button
        type="button"
        title="Belongs to the shared organization — click to switch to it"
        className={`${className} cursor-pointer hover:bg-accent/40`}
        onClick={(event) => {
          // Badges sit inside clickable table rows/links; switching orgs must
          // not also trigger the row navigation.
          event.stopPropagation();
          event.preventDefault();
          onClick();
        }}
      >
        Shared
      </button>
    );
  }

  return (
    <span title="Belongs to the shared organization (read-only)" className={className}>
      Shared
    </span>
  );
}

/**
 * Render a code/monospace cell (e.g., env vars, IDs)
 */
export function CodeCell({ children }: { children: React.ReactNode }) {
  return <code className="rounded bg-muted px-2 py-0.5 text-xs font-mono">{children ?? '-'}</code>;
}

/**
 * Render a name cell with bold styling
 */
export function NameCell({ children }: { children: React.ReactNode }) {
  return <span className="font-medium text-foreground">{children}</span>;
}

/**
 * Render a muted/secondary cell
 */
export function MutedCell({
  children,
  italic = false,
}: {
  children: React.ReactNode;
  italic?: boolean;
}) {
  return (
    <span className={`text-muted-foreground ${italic ? 'italic' : ''}`}>{children ?? '-'}</span>
  );
}

/**
 * Render a truncated description cell
 */
export function DescriptionCell({
  children,
  maxWidth = '200px',
}: {
  children: React.ReactNode;
  maxWidth?: string;
}) {
  return (
    <span
      className="text-muted-foreground truncate block"
      style={{ maxWidth }}
      title={typeof children === 'string' ? children : undefined}
    >
      {children ?? '-'}
    </span>
  );
}

/**
 * Standard CRUD actions for table rows (Edit, Duplicate, Delete)
 *
 * @example
 * ```tsx
 * <CrudActions
 *   onEdit={() => startEdit(item)}
 *   onDuplicate={() => handleDuplicate(item.id)}
 *   onDelete={() => setDeleteConfirmId(item.id)}
 *   duplicating={duplicating === item.id}
 *   deleting={deleting === item.id}
 * />
 * ```
 */
export function CrudActions({
  onEdit,
  onDuplicate,
  onDelete,
  duplicating = false,
  deleting = false,
  extraActions = [],
}: {
  onEdit?: () => void;
  onDuplicate?: () => void;
  onDelete?: () => void;
  duplicating?: boolean;
  deleting?: boolean;
  extraActions?: RowAction[];
}) {
  const actions: RowAction[] = [];

  if (onEdit) {
    actions.push({
      label: 'Edit',
      icon: <Pencil className="h-4 w-4" />,
      onClick: onEdit,
    });
  }

  actions.push(...extraActions);

  if (onDuplicate) {
    actions.push({
      label: 'Duplicate',
      icon: <Copy className="h-4 w-4" />,
      onClick: onDuplicate,
      disabled: duplicating,
    });
  }

  if (onDelete) {
    actions.push({
      label: 'Delete',
      icon: <Trash2 className="h-4 w-4" />,
      onClick: onDelete,
      variant: 'destructive',
      disabled: deleting,
    });
  }

  return <RowActions actions={actions} />;
}
