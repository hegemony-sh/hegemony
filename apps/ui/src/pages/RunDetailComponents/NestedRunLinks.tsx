// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * NestedRunLinks - chips linking a run to its parent and child runs.
 *
 * A flow can start other flows, so a run is often one node in a tree. These
 * chips carry each related run's name, flow version, and status, so navigating
 * the tree does not require guessing which run is which.
 */

import { Link } from 'react-router-dom';
import { ArrowUpRight, GitBranch } from 'lucide-react';
import { StatusBadge } from '../../components/StatusBadge';
import { nestedRunStatusToBadgeStatus } from '../../lib/nestedRuns';
import type { NestedRunSummary } from './types';

type ParentRunChipProps = {
  runId: string;
  name?: string | null;
  status?: string | null;
  flowName?: string | null;
  flowDefinitionVersion?: number | null;
  className?: string;
};

export function nestedRunDisplayName(run: NestedRunSummary): string {
  return run.name || run.flow_name || `Run ${run.id.slice(0, 8)}`;
}

function NestedRunChip({ run, compact = false }: { run: NestedRunSummary; compact?: boolean }) {
  const label = nestedRunDisplayName(run);
  const flowVersion = run.flow_definition_version ? `v${run.flow_definition_version}` : null;

  return (
    <Link
      to={`/runs/${run.id}`}
      className={
        compact
          ? 'inline-flex max-w-full items-center gap-1.5 rounded border border-border bg-background px-2 py-1 text-xs text-foreground transition-colors hover:border-accent hover:bg-accent/10'
          : 'inline-flex max-w-full items-center gap-2 rounded-md border border-border bg-muted/40 px-2.5 py-1.5 text-xs text-foreground transition-colors hover:border-accent hover:bg-accent/10'
      }
    >
      <GitBranch className="h-3.5 w-3.5 shrink-0 text-accent" />
      <span className="min-w-0 truncate font-medium">{label}</span>
      {!compact && run.flow_name && run.flow_name !== label ? (
        <span className="hidden max-w-32 truncate text-muted-foreground sm:inline">
          {run.flow_name}
          {flowVersion ? ` ${flowVersion}` : ''}
        </span>
      ) : null}
      <StatusBadge
        status={nestedRunStatusToBadgeStatus(run.status)}
        showDot
        className="shrink-0 px-1.5 py-0 text-[10px]"
      >
        {run.status}
      </StatusBadge>
      <ArrowUpRight className="h-3 w-3 shrink-0 text-muted-foreground" />
    </Link>
  );
}

export function ParentRunLink({
  runId,
  name,
  status,
  flowName,
  flowDefinitionVersion,
  className = '',
}: ParentRunChipProps) {
  const label = name || `Run ${runId.slice(0, 8)}`;
  const flowVersion = flowDefinitionVersion ? `v${flowDefinitionVersion}` : null;

  return (
    <div className={`flex flex-col gap-1.5 ${className}`}>
      <span className="text-muted-foreground">Parent run:</span>
      <div className="ml-5 flex">
        <Link
          to={`/runs/${runId}`}
          className="inline-flex max-w-full items-center gap-2 rounded-md border border-border bg-muted/40 px-2.5 py-1.5 text-xs text-foreground transition-colors hover:border-accent hover:bg-accent/10"
        >
          <GitBranch className="h-3.5 w-3.5 shrink-0 text-accent" />
          <span className="min-w-0 truncate font-medium">{label}</span>
          {flowName ? (
            <span className="hidden max-w-32 truncate text-muted-foreground sm:inline">
              {flowName}
              {flowVersion ? ` ${flowVersion}` : ''}
            </span>
          ) : null}
          {status ? (
            <StatusBadge
              status={nestedRunStatusToBadgeStatus(status)}
              showDot
              className="shrink-0 px-1.5 py-0 text-[10px]"
            >
              {status}
            </StatusBadge>
          ) : null}
          <ArrowUpRight className="h-3 w-3 shrink-0 text-muted-foreground" />
        </Link>
      </div>
    </div>
  );
}

export function NestedRunLinks({
  runs,
  label = 'Nested runs',
  variant = 'inline',
  className = '',
}: {
  runs: NestedRunSummary[];
  label?: string;
  variant?: 'inline' | 'list' | 'compact' | 'stacked';
  className?: string;
}) {
  if (runs.length === 0) return null;

  if (variant === 'list') {
    return (
      <div className={className}>
        <h3 className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
          {label}
        </h3>
        <div className="mt-2 flex flex-col gap-1.5">
          {runs.map((run) => (
            <NestedRunChip key={run.id} run={run} />
          ))}
        </div>
      </div>
    );
  }

  if (variant === 'stacked') {
    return (
      <div className={className}>
        <div className="flex items-center gap-1 text-muted-foreground">
          <GitBranch className="h-3.5 w-3.5" />
          {label}:
        </div>
        <div className="ml-5 mt-1.5 flex flex-col items-start gap-1.5">
          {runs.map((run) => (
            <NestedRunChip key={run.id} run={run} />
          ))}
        </div>
      </div>
    );
  }

  return (
    <div className={`flex flex-wrap items-center gap-1.5 ${className}`}>
      {variant !== 'compact' ? (
        <span className="inline-flex items-center gap-1 text-muted-foreground">
          <GitBranch className="h-3.5 w-3.5" />
          {label}:
        </span>
      ) : null}
      {runs.map((run) => (
        <NestedRunChip key={run.id} run={run} compact={variant === 'compact'} />
      ))}
    </div>
  );
}
