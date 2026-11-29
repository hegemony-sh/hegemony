// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ChildRunRows - the runs inside an open top-level run, in the grouped Runs list.
 *
 * Rendered by DataTable beneath the open row (`TableRowExpansion`), as table
 * rows on the list's own columns, so a child's status sits under Status and
 * its duration under Duration. The Name column carries the tree: connector
 * lines, a toggle for a child with children of its own, and the run's name.
 * The other columns say what differs for a child: the parent step that started
 * it (under Triggered By), when it started relative to the top-level run
 * (under Created), and how many runs it holds (under Runs inside).
 *
 * The tree is fetched when the group opens and cached per run (`useRunTree`),
 * so closing and reopening a group shows it at once. Clicking a child row
 * opens that run, like any row of the list.
 */

import { Link } from 'react-router-dom';
import { ChevronRight } from 'lucide-react';
import type { RunListItem, RunTreeNode } from '@/api/contract';
import { StatusBadge } from '@/components/StatusBadge';
import { TableCell, TableRow } from '@/components/ui/table';
import type { TableExpandedLayout } from '@/components/DataTable';
import { useRunTree } from '@/lib/queries';
import { ACTIVE_RUN_STATUSES, runStatusVariant } from '@/lib/runStatus';
import {
  buildRunTree,
  childRunsLabel,
  formatStartOffset,
  visibleTreeRows,
  type RunTreeRow,
} from '@/lib/runTree';
import { calculateDuration, formatDateTime, formatDuration } from '@/lib/formatters';
import { cn } from '@/lib/utils';

interface ChildRunRowsProps {
  /** The open top-level run. */
  run: RunListItem;
  layout: TableExpandedLayout;
  /**
   * The list's columns, in order, so each child cell lands under its column
   * and is sized like it.
   */
  columns: ReadonlyArray<{ id: string; className?: string }>;
  /** Child runs whose own children are folded away. */
  collapsed: ReadonlySet<string>;
  onCollapsedChange: (runId: string, collapsed: boolean) => void;
  onOpenRun: (runId: string) => void;
  renderTargets: (targets: Record<string, unknown> | null | undefined) => React.ReactNode;
}

function childDuration(node: RunTreeNode): string {
  if (node.finished_at && node.duration !== null && node.duration !== undefined) {
    return formatDuration(node.duration);
  }
  if (node.started_at && !node.finished_at) {
    return calculateDuration(node.started_at, null);
  }
  return '-';
}

/** The connector lines and toggle (or leaf dot) in front of a child's name. */
function TreeLead({
  row,
  onToggle,
}: {
  row: RunTreeRow;
  /** Called with true to fold the run's children away, false to show them. */
  onToggle: (collapse: boolean) => void;
}) {
  const { node, children } = row.item;
  return (
    <>
      {row.guides.map((continues, level) => (
        <span key={level} aria-hidden="true" className="w-4 shrink-0">
          {continues && <span className="ml-2 block h-full border-l border-foreground/20" />}
        </span>
      ))}
      <span aria-hidden="true" className="relative w-4 shrink-0">
        <span
          className={cn(
            'absolute left-2 top-0 border-l border-foreground/20',
            row.isLast ? 'h-1/2' : 'h-full',
          )}
        />
        <span className="absolute left-2 top-1/2 w-2 border-t border-foreground/20" />
      </span>
      {children.length > 0 ? (
        <button
          type="button"
          aria-expanded={row.expanded}
          aria-label={`${row.expanded ? 'Collapse' : 'Expand'} the runs inside ${node.name}`}
          onClick={(event) => {
            event.stopPropagation();
            onToggle(row.expanded);
          }}
          className="flex h-5 w-5 shrink-0 items-center justify-center self-center rounded-sm border border-border bg-background text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <ChevronRight
            aria-hidden="true"
            className={cn('h-3 w-3 transition-transform', row.expanded && 'rotate-90')}
          />
        </button>
      ) : (
        <span aria-hidden="true" className="flex w-5 shrink-0 items-center justify-center">
          <span className="h-1.5 w-1.5 rounded-full bg-muted-foreground/50" />
        </span>
      )}
    </>
  );
}

export function ChildRunRows({
  run,
  layout,
  columns,
  collapsed,
  onCollapsedChange,
  onOpenRun,
  renderTargets,
}: ChildRunRowsProps) {
  const tree = useRunTree(run.id, {
    enabled: true,
    rootActive: ACTIVE_RUN_STATUSES.has(run.status),
  });

  const message = (text: React.ReactNode, tone: 'muted' | 'error' = 'muted') => (
    <TableRow className="hover:bg-transparent">
      <TableCell
        colSpan={layout.colSpan}
        role={tone === 'error' ? 'alert' : undefined}
        className={cn(
          'py-3 pl-12 text-sm',
          tone === 'error' ? 'text-destructive' : 'text-muted-foreground',
        )}
      >
        {text}
      </TableCell>
    </TableRow>
  );

  if (tree.isPending) return message('Loading the runs inside…');
  if (tree.isError) {
    return message(
      `Could not load the runs inside this run: ${
        tree.error instanceof Error ? tree.error.message : 'unknown error'
      }`,
      'error',
    );
  }

  const nodes = tree.data.nodes ?? [];
  const items = buildRunTree(run.id, nodes);
  if (items.length === 0) return message('No child runs.');

  const rootStart = run.started_at ?? run.created_at;
  const rows = visibleTreeRows(items, collapsed);

  const cell = (columnId: string, row: RunTreeRow): React.ReactNode => {
    const { node, descendantCount } = row.item;
    switch (columnId) {
      case 'status':
        return (
          <StatusBadge status={runStatusVariant(node.status)} showDot>
            {node.status}
          </StatusBadge>
        );
      case 'name':
        return (
          <div className="flex h-10 min-w-0 items-stretch">
            <TreeLead row={row} onToggle={(collapse) => onCollapsedChange(node.id, collapse)} />
            <Link
              to={`/runs/${node.id}`}
              onClick={(event) => event.stopPropagation()}
              title={node.name}
              className="ml-1.5 min-w-0 self-center truncate font-mono text-xs text-muted-foreground hover:text-foreground hover:underline"
            >
              {node.name}
            </Link>
          </div>
        );
      case 'flow_name':
        return (
          <div className="flex items-center gap-1">
            <span className={cn(descendantCount > 0 && 'font-medium')}>{node.flow_name}</span>
            {node.flow_definition_version ? (
              <span className="text-xs text-muted-foreground">v{node.flow_definition_version}</span>
            ) : null}
          </div>
        );
      case 'triggered_by':
        return (
          // Two lines rather than one long one, so an open group does not
          // widen the table past its card. Inline, so the label takes room
          // on the first line only.
          <span
            className="line-clamp-2 max-w-28 text-sm text-foreground/80"
            title={node.parent_step_name ? `step ${node.parent_step_name}` : undefined}
          >
            <span className="text-xs text-muted-foreground">step </span>
            {node.parent_step_name ?? '—'}
          </span>
        );
      case 'targets':
        return renderTargets(node.display_targets_json);
      case 'created_at': {
        const started = node.started_at ?? node.created_at;
        return (
          <span
            className="font-mono text-xs text-muted-foreground"
            title={`Started ${formatDateTime(started)}`}
          >
            {formatStartOffset(rootStart, started)}
          </span>
        );
      }
      case 'duration':
        return <span className="text-sm text-foreground/80">{childDuration(node)}</span>;
      case 'runs_inside':
        return descendantCount > 0 ? (
          <span className="text-xs text-muted-foreground">{childRunsLabel(descendantCount)}</span>
        ) : null;
      default:
        return null;
    }
  };

  return (
    <>
      {rows.map((row) => (
        <TableRow
          key={row.item.node.id}
          onClick={() => onOpenRun(row.item.node.id)}
          className="cursor-pointer bg-muted/15"
        >
          {Array.from({ length: layout.leadingCells }, (_, index) => (
            <TableCell key={`lead-${index}`} className="w-8 pr-0" />
          ))}
          {columns.map((column) => (
            <TableCell
              key={column.id}
              className={cn(column.className, column.id === 'name' && 'py-0')}
            >
              {cell(column.id, row)}
            </TableCell>
          ))}
        </TableRow>
      ))}
      {tree.data.truncated &&
        message(
          <>
            Showing the first {nodes.length} runs inside this run.{' '}
            <Link
              to={`/runs/${run.id}`}
              className="text-info hover:text-foreground hover:underline"
              onClick={(event) => event.stopPropagation()}
            >
              Open the run
            </Link>{' '}
            to follow the rest.
          </>,
        )}
    </>
  );
}
