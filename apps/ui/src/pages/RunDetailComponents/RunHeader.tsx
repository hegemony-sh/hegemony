// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * RunHeader - Page header (title, back link, actions) plus the run info card.
 *
 * The run name, back link, and top-level controls live in a PageHeader outside
 * the card, matching the other detail pages (flows, variables, ...). The card
 * keeps the run metadata and a collapsed-by-default tabbed section for
 * resolved inputs, targets, and run variables.
 */
import { formatInputValue } from '@/lib/maintenanceWindow';
import { useId, useState } from 'react';
import { Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { getRunSources } from '../../api/client';
import {
  RefreshCw,
  Pause,
  Play,
  XCircle,
  Pencil,
  Check,
  ChevronDown,
  ChevronRight,
  X,
  Download,
  Crosshair,
  Variable,
  FolderGit2,
} from 'lucide-react';
import { StatusBadge } from '../../components/StatusBadge';
import { WorkflowIdentifiers } from './WorkflowIdentifiers';
import { formatDateTime, calculateDuration } from '../../lib/formatters';
import { PageHeader } from '@/layout/PageHeader';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { cn } from '@/lib/utils';
import type { RunHeaderProps } from './types';
import { NestedRunLinks, ParentRunLink } from './NestedRunLinks';

const getRunDuration = (run: { started_at: string | null; finished_at: string | null }): string =>
  calculateDuration(run.started_at, run.finished_at);

function renderTriggeredBy(run: RunHeaderProps['run']): React.ReactNode {
  if (run.parent_run_id) {
    const parentRunLabel = run.parent_run_name || `Run ${run.parent_run_id.slice(0, 8)}`;
    return (
      <span className="inline-flex items-center gap-1">
        {run.parent_flow_id ? (
          <Link
            to={`/flows/${run.parent_flow_id}`}
            className="font-medium text-foreground/70 hover:text-foreground hover:underline"
          >
            {run.parent_flow_name || 'Parent flow'}
          </Link>
        ) : (
          <span className="font-medium text-foreground/70">
            {run.parent_flow_name || 'Parent flow'}
          </span>
        )}
        {run.parent_flow_definition_version ? (
          <span className="text-muted-foreground">v{run.parent_flow_definition_version}</span>
        ) : null}
        <span className="text-muted-foreground">·</span>
        <Link
          to={`/runs/${run.parent_run_id}`}
          className="font-medium text-foreground/70 hover:text-foreground hover:underline"
        >
          {parentRunLabel}
        </Link>
      </span>
    );
  }

  if (run.webhook_endpoint_name && run.webhook_endpoint_id) {
    return (
      <Link
        to={`/webhooks/${run.webhook_endpoint_id}`}
        className="font-medium text-foreground/70 hover:text-foreground hover:underline"
      >
        {run.webhook_endpoint_name}
      </Link>
    );
  }

  if (run.schedule_name && run.schedule_id) {
    return (
      <span className="inline-flex items-center gap-1">
        <Link
          to={`/schedules/${run.schedule_id}`}
          className="font-medium text-foreground/70 hover:text-foreground hover:underline"
        >
          {run.schedule_name}
        </Link>
        {run.created_by ? (
          <span className="text-muted-foreground">
            · by <span className="font-medium text-foreground/70">{run.created_by}</span>
          </span>
        ) : null}
      </span>
    );
  }

  if (run.schedule_name) {
    return (
      <span className="inline-flex items-center gap-1">
        <span className="font-medium text-foreground/70">{run.schedule_name}</span>
        {run.created_by ? (
          <span className="text-muted-foreground">
            · by <span className="font-medium text-foreground/70">{run.created_by}</span>
          </span>
        ) : null}
      </span>
    );
  }

  if (run.created_by) {
    return <span className="font-medium text-foreground/70">{run.created_by}</span>;
  }

  return <span className="italic">Manual</span>;
}

type RunDataSectionKey = 'inputs' | 'targets' | 'vars' | 'sources';

/**
 * Collapsed-by-default tabbed section for resolved inputs, targets, and
 * run-scoped variables. Clicking a tab opens its panel; clicking the active
 * tab again collapses the section.
 */
function RunDataTabs({ run, getDeviceName }: Pick<RunHeaderProps, 'run' | 'getDeviceName'>) {
  const [openSection, setOpenSection] = useState<RunDataSectionKey | null>(null);
  const panelIdPrefix = useId();

  const inputEntries = run.resolved_inputs_json ? Object.entries(run.resolved_inputs_json) : [];
  const targetEntries = run.related_targets_json ? Object.entries(run.related_targets_json) : [];
  const runVarEntries = run.run_vars_json ? Object.entries(run.run_vars_json) : [];
  // The commits a run pinned never change, so one read is enough.
  const sources = useQuery({
    queryKey: ['run-sources', run.id],
    queryFn: () => getRunSources(run.id),
    staleTime: Infinity,
  });
  const sourceEntries = sources.data ?? [];

  const allSections: {
    key: RunDataSectionKey;
    label: string;
    icon: typeof Download;
    count: number;
  }[] = [
    { key: 'inputs', label: 'Inputs', icon: Download, count: inputEntries.length },
    { key: 'targets', label: 'Targets', icon: Crosshair, count: targetEntries.length },
    { key: 'vars', label: 'Run Variables', icon: Variable, count: runVarEntries.length },
    { key: 'sources', label: 'Sources', icon: FolderGit2, count: sourceEntries.length },
  ];
  // A failed read of the sources still shows its section, so the error is seen.
  const sections = allSections.filter(
    (section) => section.count > 0 || (section.key === 'sources' && sources.isError),
  );

  if (sections.length === 0) {
    return null;
  }

  return (
    <div className="mt-4 border-t border-border pt-3">
      <div className="flex flex-wrap items-center gap-1">
        {sections.map(({ key, label, icon: Icon, count }) => {
          const isOpen = openSection === key;
          return (
            <button
              key={key}
              type="button"
              aria-expanded={isOpen}
              aria-controls={`${panelIdPrefix}-${key}`}
              onClick={() => setOpenSection((current) => (current === key ? null : key))}
              className={cn(
                'inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-xs font-medium transition-colors',
                isOpen
                  ? 'border-border bg-muted text-foreground'
                  : 'border-transparent text-muted-foreground hover:bg-muted/60 hover:text-foreground',
              )}
            >
              <Icon className="h-3.5 w-3.5" />
              {label}
              <span className={isOpen ? 'text-muted-foreground' : ''}>
                ({key === 'sources' && sources.isError ? '!' : count})
              </span>
              {isOpen ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
            </button>
          );
        })}
      </div>

      {openSection === 'inputs' && (
        <div id={`${panelIdPrefix}-inputs`} className="mt-3 flex flex-wrap gap-2">
          {inputEntries.map(([key, value]) => (
            <span key={key} className="inline-flex rounded bg-muted px-2 py-1 text-xs">
              <span className="text-muted-foreground mr-1">{key}:</span>
              <span className="text-foreground">{formatInputValue(value)}</span>
            </span>
          ))}
        </div>
      )}

      {openSection === 'targets' && (
        <div id={`${panelIdPrefix}-targets`} className="mt-3 flex flex-wrap gap-2">
          {targetEntries.map(([role, deviceIds]) => (
            <span key={role} className="inline-flex rounded bg-muted px-2 py-1 text-xs">
              <span className="text-muted-foreground mr-1">{role}:</span>
              <span className="text-foreground">
                {(deviceIds as string[]).map((id) => getDeviceName(id)).join(', ') || 'No devices'}
              </span>
            </span>
          ))}
        </div>
      )}

      {openSection === 'sources' && (
        <div id={`${panelIdPrefix}-sources`} className="mt-3">
          {sources.isError ? (
            <div className="flex items-center gap-2 text-xs text-destructive" role="alert">
              <span>Could not load the run's sources.</span>
              <Button
                variant="link"
                size="sm"
                className="h-auto p-0 text-xs"
                onClick={() => void sources.refetch()}
              >
                Retry
              </Button>
            </div>
          ) : (
            <ul className="space-y-1 text-xs">
              {sourceEntries.map((source) => (
                <li key={source.id} className="flex flex-wrap items-center gap-2">
                  <span className="font-medium text-foreground">{source.repository}</span>
                  {source.path && (
                    <span className="font-mono text-muted-foreground">{source.path}</span>
                  )}
                  {source.kind === 'file' ? (
                    <span className="text-muted-foreground">
                      file repository{source.archived ? '' : ', by link'}
                    </span>
                  ) : (
                    <>
                      <span className="text-muted-foreground">
                        {source.ref || 'repository branch'} →
                      </span>
                      <code
                        className="rounded bg-muted px-1.5 py-0.5 font-mono text-foreground"
                        title={`${source.resolved_ref} ${source.commit_sha}`}
                      >
                        {source.commit_sha.slice(0, 12)}
                      </code>
                    </>
                  )}
                  <span className="text-muted-foreground">
                    {source.file_count} file{source.file_count === 1 ? '' : 's'}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      {openSection === 'vars' && (
        <div id={`${panelIdPrefix}-vars`} className="mt-3 flex flex-wrap gap-2">
          {runVarEntries.map(([key, value]) => (
            <span
              key={key}
              className="inline-flex max-w-full rounded bg-muted px-2 py-1 text-xs font-mono"
              title={`${key}: ${JSON.stringify(value)}`}
            >
              <span className="text-muted-foreground mr-1">{key}:</span>
              <span className="text-foreground min-w-0 truncate">{JSON.stringify(value)}</span>
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

export function RunHeader({
  run,
  nestedRuns = [],
  isEditingName,
  editedName,
  nameSaving,
  actionLoading,
  onStartEdit,
  onCancelEdit,
  onSaveName,
  onEditedNameChange,
  onRerun,
  onCancel,
  onPause,
  onResume,
  getDeviceName,
}: RunHeaderProps) {
  const isPaused = run.status === 'PAUSED';
  const isRunning = run.status === 'RUNNING' || run.status === 'PENDING';
  const isWaiting = run.status === 'WAITING_APPROVAL';
  // Waiting for its maintenance window: cancel only (the window banner moves
  // the window or starts the run now; pausing a waiting run means nothing).
  const isWaitingWindow = run.status === 'WAITING_WINDOW';
  const canControl = isRunning || isPaused || isWaiting || isWaitingWindow;
  // Run is finished when not in an active state
  const isFinished = !canControl;

  return (
    <>
      <PageHeader
        titleEntity="Run"
        backTo={{ label: 'Runs', to: '/runs' }}
        className="mb-0"
        itemContent={
          <div className="flex flex-wrap items-center gap-2">
            {isEditingName ? (
              <div className="flex items-center gap-2">
                {/* stepped widths keep the desktop size while fitting the
                    input into narrow headers instead of overflowing them */}
                <Input
                  value={editedName}
                  onChange={(e) => onEditedNameChange(e.target.value)}
                  className="h-9 w-40 text-lg font-medium text-foreground sm:w-56 md:w-72"
                  autoFocus
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') onSaveName();
                    if (e.key === 'Escape') onCancelEdit();
                  }}
                />
                <Button
                  size="icon"
                  variant="ghost"
                  onClick={onSaveName}
                  disabled={nameSaving}
                  className="h-8 w-8 shrink-0"
                >
                  <Check className="h-4 w-4 text-green-500" />
                </Button>
                <Button
                  size="icon"
                  variant="ghost"
                  onClick={onCancelEdit}
                  disabled={nameSaving}
                  className="h-8 w-8 shrink-0"
                >
                  <X className="h-4 w-4 text-destructive" />
                </Button>
              </div>
            ) : (
              <>
                <span>{run.name || `Run ${run.id.slice(0, 8)}`}</span>
                <Button
                  size="icon"
                  variant="ghost"
                  onClick={onStartEdit}
                  className="h-7 w-7 shrink-0"
                  title="Edit run name"
                >
                  <Pencil className="h-3.5 w-3.5" />
                </Button>
              </>
            )}
            <StatusBadge
              status={
                run.status.toLowerCase() as
                  | 'pending'
                  | 'running'
                  | 'success'
                  | 'failed'
                  | 'cancelled'
                  | 'paused'
              }
            >
              {run.status}
            </StatusBadge>
          </div>
        }
      >
        {isFinished && (
          <Button variant="outline" onClick={onRerun} className="gap-2">
            <RefreshCw className="h-4 w-4" />
            Re-run
          </Button>
        )}
        {canControl && (
          <>
            {isWaitingWindow ? null : isPaused ? (
              <Button
                variant="outline"
                onClick={onResume}
                disabled={actionLoading !== null}
                className="gap-2"
              >
                <Play className="h-4 w-4" />
                {actionLoading === 'resume' ? 'Resuming...' : 'Resume'}
              </Button>
            ) : (
              <Button
                variant="outline"
                onClick={onPause}
                disabled={actionLoading !== null}
                className="gap-2"
              >
                <Pause className="h-4 w-4" />
                {actionLoading === 'pause' ? 'Pausing...' : 'Pause'}
              </Button>
            )}
            <Button
              variant="outline"
              onClick={onCancel}
              disabled={actionLoading !== null}
              className="gap-2 text-destructive hover:text-destructive"
            >
              <XCircle className="h-4 w-4" />
              {actionLoading === 'cancel' ? 'Cancelling...' : 'Cancel'}
            </Button>
          </>
        )}
      </PageHeader>

      <Card>
        <CardContent className="pt-6">
          <p className="text-sm text-muted-foreground">
            Flow:{' '}
            {run.flow_id ? (
              <Link
                to={`/flows/${run.flow_id}`}
                className="font-medium text-foreground/70 hover:text-foreground hover:underline"
              >
                {run.flow_name || 'Unknown Flow'}
              </Link>
            ) : (
              <span className="font-medium">{run.flow_name || 'Unknown Flow'}</span>
            )}
            {run.flow_definition_version ? (
              <span className="ml-1 text-muted-foreground">v{run.flow_definition_version}</span>
            ) : (
              <span className="ml-1 text-muted-foreground italic">legacy unversioned</span>
            )}
          </p>
          {run.parent_run_id ? (
            <ParentRunLink
              runId={run.parent_run_id}
              name={run.parent_run_name}
              status={run.parent_run_status}
              flowName={run.parent_flow_name}
              flowDefinitionVersion={run.parent_flow_definition_version}
              className="mt-2 text-sm"
            />
          ) : null}
          {nestedRuns.length > 0 && (
            <NestedRunLinks runs={nestedRuns} variant="stacked" className="mt-2 text-sm" />
          )}
          {!run.parent_run_id ? (
            <p className="text-sm text-muted-foreground mt-1">
              Triggered by: {renderTriggeredBy(run)}
            </p>
          ) : null}

          <div className="mt-4 flex flex-wrap gap-4 text-sm text-muted-foreground">
            <span>Started: {run.started_at ? formatDateTime(run.started_at) : '-'}</span>
            <span>
              Duration: <strong className="text-foreground">{getRunDuration(run)}</strong>
            </span>
          </div>

          <WorkflowIdentifiers run={run} />

          <RunDataTabs run={run} getDeviceName={getDeviceName} />

          {run.error_message && (
            <div className="mt-4 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive">
              <strong>Error:</strong> {run.error_message}
            </div>
          )}
        </CardContent>
      </Card>
    </>
  );
}
