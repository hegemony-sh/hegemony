// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * TfStateDetail - one managed Terraform/OpenTofu state: its summary, the
 * current lock (and a run's hold from its plan until its apply), its lock
 * activity (every lock taken, released or refused, for everyone who may view
 * the state), the stored versions, and, for those who may read the audit
 * log, its audit history.
 *
 * The page never shows state content. Download saves one version's document,
 * which can hold resource secrets, so it needs tf_state:read, says so in its
 * label, and is recorded in the audit log. Roll back stores
 * an older version again as a new one, so the history only grows. Force unlock
 * (which also ends a run's hold) and Delete are admin actions. Every action is
 * hidden unless the capability map allows it, and the API refuses a rollback or
 * a delete while the state is locked or held, so both are disabled then.
 */

import { useState, type ReactNode } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Activity,
  ArrowLeft,
  Download,
  History,
  Layers,
  Lock,
  RotateCcw,
  Trash2,
  Unlock,
} from 'lucide-react';
import { toast } from 'sonner';

import {
  deleteTfState,
  downloadTfStateVersion,
  forceUnlockTfState,
  getTfState,
  listTfStateEvents,
  listTfStateVersions,
  rollbackTfState,
} from '@/api/client';
import type { TfStateEventsCursor } from '@/api/client';
import type {
  TfStateEventRead,
  TfStateHold,
  TfStateLock,
  TfStateRead,
  TfStateVersionRead,
} from '@/api/contract';
import { usePermissions } from '@/auth';
import { ResourceAuditHistory } from '@/components/audit/ResourceAuditHistory';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, type Column } from '@/components/DataTable';
import { RowActions, type RowAction } from '@/components/RowActions';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { PageHeader } from '@/layout/PageHeader';
import { formatBytes, formatDateWithOffset } from '@/lib/formatters';
import { MutedCell } from '@/lib/table-cells';

/** "OperationTypeApply" (what the tools send) reads as "Apply". */
function operationLabel(operation: string | null | undefined): string {
  return operation ? operation.replace(/^OperationType/, '') : '—';
}

/** The tool's own timestamp, formatted when it parses and shown as sent when not. */
function formatToolTime(value: string | null | undefined): string {
  if (!value) return '—';
  return Number.isNaN(new Date(value).getTime()) ? value : formatDateWithOffset(value);
}

function RunLink({ runId }: { runId: string }) {
  return (
    <Link to={`/runs/${runId}`} className="text-primary hover:underline">
      run {runId.slice(0, 8)}
    </Link>
  );
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div>
      <p className="text-xs text-muted-foreground">{label}</p>
      <div className="text-sm">{children}</div>
    </div>
  );
}

const KEY_SOURCE_LABELS: Record<string, string> = {
  transit: 'Transit key',
  platform: 'platform key',
};

function SummaryCard({ state, keySource }: { state: TfStateRead; keySource?: string }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <Layers className="h-5 w-5" />
          Summary
        </CardTitle>
      </CardHeader>
      <CardContent className="grid gap-4 sm:grid-cols-2">
        <Field label="Latest version">{state.latest_version}</Field>
        <Field label="Serial">{state.serial ?? '—'}</Field>
        <div className="sm:col-span-2">
          <Field label="Lineage">
            <span className="font-mono break-all">{state.lineage ?? '—'}</span>
          </Field>
        </div>
        <Field label="Size">{formatBytes(state.size_bytes)}</Field>
        <Field label="Encryption">
          <p title="Hegemony encrypts every version before storing it, with a new data key for each version">
            Stored encrypted
            {keySource ? ` (${KEY_SOURCE_LABELS[keySource] ?? keySource})` : ''}
          </p>
          <p
            className="text-xs text-muted-foreground"
            title="OpenTofu can also encrypt the state before sending it (the State encryption key of the tf.plan step). Hegemony then holds only what OpenTofu encrypted and cannot read the serial or lineage. Terraform cannot do this."
          >
            {state.client_encrypted ? 'Also encrypted by OpenTofu' : 'Not encrypted by OpenTofu'}
          </p>
        </Field>
        <Field label="Created">{formatDateWithOffset(state.created_at)}</Field>
        <Field label="Updated">{formatDateWithOffset(state.updated_at)}</Field>
      </CardContent>
    </Card>
  );
}

function HoldFields({ hold }: { hold: TfStateHold }) {
  return (
    <>
      <Badge variant="secondary">Held until apply</Badge>
      <p className="text-sm text-muted-foreground">
        The run&apos;s plan holds the state: until the run applies or ends, only its steps can lock
        or write it, so its plan stays valid while it waits (for an approval, say).
      </p>
      <div className="grid gap-4 sm:grid-cols-2">
        <Field label="Held for">
          <RunLink runId={hold.run_id} />
        </Field>
        <Field label="Plan step">{hold.step_id ?? '—'}</Field>
        <Field label="Held since">{formatDateWithOffset(hold.held_at)}</Field>
        <Field label="Hold ID">
          <span className="font-mono break-all">{hold.id}</span>
        </Field>
      </div>
    </>
  );
}

function LockCard({
  lock,
  hold,
  canForceUnlock,
  onForceUnlock,
}: {
  lock: TfStateLock | null;
  hold: TfStateHold | null;
  canForceUnlock: boolean;
  onForceUnlock: () => void;
}) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          {lock || hold ? <Lock className="h-5 w-5" /> : <Unlock className="h-5 w-5" />}
          Lock
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        {hold && <HoldFields hold={hold} />}
        {lock && (
          <>
            <Badge variant="warning">Locked</Badge>
            <div className="grid gap-4 sm:grid-cols-2">
              <Field label="Held by">
                {lock.locked_by_run_id ? (
                  <RunLink runId={lock.locked_by_run_id} />
                ) : (
                  (lock.locked_by ?? '—')
                )}
              </Field>
              <Field label="Operation">
                <span title={lock.operation ?? undefined}>{operationLabel(lock.operation)}</span>
              </Field>
              <Field label="Who (from the tool)">{lock.who ?? '—'}</Field>
              <Field label="Created (from the tool)">{formatToolTime(lock.created)}</Field>
              <Field label="Locked at">{formatDateWithOffset(lock.locked_at)}</Field>
              <Field label="Lock ID">
                <span className="font-mono break-all">{lock.id}</span>
              </Field>
            </div>
          </>
        )}
        {(lock || hold) && canForceUnlock && (
          <Button
            variant="outline"
            onClick={onForceUnlock}
            className="gap-2 text-destructive hover:text-destructive"
          >
            <Unlock className="h-4 w-4" />
            Force unlock
          </Button>
        )}
        {!lock && !hold && (
          <p className="text-sm text-muted-foreground">
            Not locked. A plan or apply takes the lock while it runs.
          </p>
        )}
      </CardContent>
    </Card>
  );
}

/** Entries fetched per page of lock activity; older pages load on request. */
const ACTIVITY_PAGE = 100;

const OPERATION_WORDS: Record<string, string> = {
  lock: 'Lock',
  hold: 'Hold',
  unlock: 'Unlock',
  write: 'Write',
  read: 'Read',
};

function eventBadge(event: TfStateEventRead) {
  switch (event.kind) {
    case 'locked':
      return <Badge variant="warning">{event.operation === 'hold' ? 'Held' : 'Locked'}</Badge>;
    case 'unlocked':
      return event.forced ? (
        <Badge variant="destructive">Force-unlocked</Badge>
      ) : (
        <Badge variant="success">Unlocked</Badge>
      );
    case 'refused':
      return <Badge variant="destructive">Refused</Badge>;
    default:
      return <Badge variant="secondary">Released</Badge>;
  }
}

/** What an entry is about: the tool's operation when it is known, else the request kind. */
function eventOperation(event: TfStateEventRead): string {
  const tool = operationLabel(event.tool_operation);
  const word = OPERATION_WORDS[event.operation] ?? event.operation;
  if (tool === '—') return word;
  return event.operation === 'lock' || event.operation === 'unlock' ? tool : `${word} · ${tool}`;
}

function eventDetail(event: TfStateEventRead): string {
  const details = (event.details ?? {}) as Record<string, unknown>;
  const parts: string[] = [];
  if (event.kind === 'refused') {
    parts.push([event.status_code, event.reason].filter(Boolean).join(' '));
    if (event.holder) parts.push(`held by ${event.holder}`);
    if (event.suppressed_count) {
      parts.push(
        `${event.suppressed_count} more refusal${event.suppressed_count === 1 ? '' : 's'} not listed`,
      );
    }
  } else if (event.kind === 'released') {
    if (event.reason) parts.push(event.reason);
    if (event.holder) parts.push(`was ${event.holder}`);
  } else if (event.kind === 'unlocked') {
    // A run ending its own hold early says why (nothing to apply).
    if (event.reason) parts.push(event.reason);
    if (event.forced && event.holder) parts.push(`held by ${event.holder}`);
    if (details.ends_hold)
      parts.push(details.applied ? 'the run applied; hold ended' : 'hold ended');
  } else if (event.kind === 'locked') {
    if (details.hold_taken) parts.push('held until the run applies');
    const refused = Number(details.refused_before ?? 0);
    if (refused) parts.push(`after ${refused} refused attempt${refused === 1 ? '' : 's'}`);
  }
  return parts.join(' · ');
}

/** Who acted: a run step (linked), a user, or the platform itself when nobody asked. */
function ActorCell({ event }: { event: TfStateEventRead }) {
  if (!event.actor) return <MutedCell>Hegemony</MutedCell>;
  if (event.run_id) {
    return (
      <>
        <RunLink runId={event.run_id} />
        {event.step_id ? <span className="text-muted-foreground"> · {event.step_id}</span> : null}
      </>
    );
  }
  return <>{event.actor}</>;
}

const ACTIVITY_COLUMNS: Column<TfStateEventRead>[] = [
  {
    header: 'When',
    accessor: (e) => formatDateWithOffset(e.ts),
    sortValue: (e) => e.ts,
    filterValue: (e) => e.ts,
    className: 'w-[200px]',
  },
  {
    header: 'Event',
    accessor: (e) => eventBadge(e),
    sortValue: (e) => e.kind,
    filterValue: (e) => (e.kind === 'unlocked' && e.forced ? 'force-unlocked' : e.kind),
    filterType: 'select',
    className: 'w-[140px]',
  },
  {
    header: 'Operation',
    accessor: (e) => eventOperation(e),
    sortValue: (e) => eventOperation(e),
    filterValue: (e) => eventOperation(e),
    className: 'w-[120px]',
  },
  {
    header: 'By',
    accessor: (e) => <ActorCell event={e} />,
    sortValue: (e) => e.actor ?? '',
    filterValue: (e) => `${e.actor ?? ''} ${e.run_id ?? ''} ${e.step_id ?? ''}`,
  },
  {
    header: 'Lock ID',
    accessor: (e) =>
      e.lock_id ? (
        <code className="text-xs" title={e.lock_id}>
          {e.lock_id.length > 14 ? `${e.lock_id.slice(0, 12)}…` : e.lock_id}
        </code>
      ) : (
        <MutedCell>—</MutedCell>
      ),
    sortValue: (e) => e.lock_id ?? '',
    filterValue: (e) => e.lock_id ?? '',
    className: 'w-[130px]',
  },
  {
    header: 'Details',
    accessor: (e) => eventDetail(e) || <MutedCell>—</MutedCell>,
    sortValue: (e) => eventDetail(e),
    filterValue: (e) => eventDetail(e),
  },
];

function ActivityCard({
  events,
  isLoading,
  error,
  hasOlder,
  loadingOlder,
  onLoadOlder,
}: {
  events: TfStateEventRead[];
  isLoading: boolean;
  error: unknown;
  hasOlder: boolean;
  loadingOlder: boolean;
  onLoadOlder: () => void;
}) {
  return (
    <Card data-testid="tf-state-activity">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <Activity className="h-5 w-5" />
          Lock activity
        </CardTitle>
      </CardHeader>
      <CardContent>
        <p className="mb-3 text-sm text-muted-foreground">
          Every lock taken, released or refused on this state, newest first. A caller refused again
          and again within the refusal window gets one entry, and the next entry about it carries
          the count.
        </p>
        {error ? (
          <p className="text-sm text-destructive">
            {error instanceof Error ? error.message : 'Failed to load the lock activity'}
          </p>
        ) : isLoading ? (
          <p className="text-sm text-muted-foreground">Loading activity…</p>
        ) : (
          <>
            <DataTable
              columns={ACTIVITY_COLUMNS}
              data={events}
              keyAccessor="id"
              emptyMessage="No lock activity yet. A plan or apply taking the lock shows up here."
            />
            {hasOlder && (
              <div className="mt-3 flex justify-center">
                <Button variant="outline" size="sm" onClick={onLoadOlder} disabled={loadingOlder}>
                  {loadingOlder ? 'Loading older entries…' : 'Load older entries'}
                </Button>
              </div>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}

export default function TfStateDetail() {
  const { name = '' } = useParams<{ name: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  // can() fails open while the capabilities load; keep the actions hidden
  // until the real answer is in.
  const { can, isLoading: permissionsLoading } = usePermissions();
  const allowed = (method: string, path: string) => !permissionsLoading && can(method, path);
  const canDownload = allowed('GET', '/tf-states/{name}/versions/{version}/content');
  const canRollback = allowed('POST', '/tf-states/{name}/rollback');
  const canForceUnlock = allowed('POST', '/tf-states/{name}/force-unlock');
  const canDelete = allowed('DELETE', '/tf-states/{name}');

  const [rollbackVersion, setRollbackVersion] = useState<number | null>(null);
  const [showUnlockDialog, setShowUnlockDialog] = useState(false);
  const [showDeleteDialog, setShowDeleteDialog] = useState(false);

  const {
    data: state,
    isLoading,
    error,
  } = useQuery({
    queryKey: ['tf-states', name],
    queryFn: () => getTfState(name),
    enabled: !!name,
    // Poll like the list: a run can take or release the lock at any time.
    refetchInterval: 15000,
    refetchIntervalInBackground: false,
  });
  const {
    data: versions = [],
    isLoading: versionsLoading,
    error: versionsError,
  } = useQuery({
    queryKey: ['tf-states', name, 'versions'],
    queryFn: () => listTfStateVersions(name),
    enabled: !!name,
    refetchInterval: 15000,
    refetchIntervalInBackground: false,
  });
  const {
    data: activityPages,
    isLoading: activityLoading,
    error: activityError,
    hasNextPage: activityHasOlder,
    isFetchingNextPage: activityLoadingOlder,
    fetchNextPage: loadOlderActivity,
  } = useInfiniteQuery({
    queryKey: ['tf-states', name, 'events'],
    queryFn: ({ pageParam }) =>
      listTfStateEvents(name, { limit: ACTIVITY_PAGE, before: pageParam }),
    initialPageParam: undefined as TfStateEventsCursor | undefined,
    // A full page may have older entries behind it; a short one is the end.
    getNextPageParam: (lastPage) => {
      const last = lastPage[lastPage.length - 1];
      return lastPage.length === ACTIVITY_PAGE && last ? { ts: last.ts, id: last.id } : undefined;
    },
    enabled: !!name,
    // Polls like the rest of the page; every loaded page is refreshed.
    refetchInterval: 15000,
    refetchIntervalInBackground: false,
  });
  const activity = activityPages?.pages.flat() ?? [];

  const refresh = () => queryClient.invalidateQueries({ queryKey: ['tf-states'] });

  const handleDownload = async (version: number) => {
    try {
      await downloadTfStateVersion(name, version);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to download the version');
    }
  };

  const handleRollback = async () => {
    if (rollbackVersion === null) return;
    try {
      const created = await rollbackTfState(name, rollbackVersion);
      toast.success(`Version ${rollbackVersion} is current again, as version ${created.version}`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to roll back');
    } finally {
      await refresh();
    }
  };

  const handleForceUnlock = async () => {
    try {
      await forceUnlockTfState(name);
      toast.success(state?.hold ? 'Lock and hold released' : 'Lock released');
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to release the lock');
    } finally {
      await refresh();
    }
  };

  const handleDelete = async () => {
    try {
      await deleteTfState(name);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to delete the state');
      await refresh();
      return;
    }
    toast.success(`State "${name}" deleted`);
    navigate('/tf-states');
    queryClient.removeQueries({ queryKey: ['tf-states', name] });
    queryClient.invalidateQueries({ queryKey: ['tf-states'], exact: true });
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  if (error || !state) {
    return (
      <div className="space-y-4">
        <Link to="/tf-states" className="inline-flex items-center gap-1 text-sm text-accent">
          <ArrowLeft className="h-3 w-3" />
          Back to Terraform States
        </Link>
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error instanceof Error ? error.message : 'State not found'}
        </div>
      </div>
    );
  }

  // A lock or a run's hold: the API refuses a rollback or a delete during either.
  const locked = state.lock !== null || state.hold != null;

  const columns: Column<TfStateVersionRead>[] = [
    {
      header: 'Version',
      accessor: (v) => (
        <span className="inline-flex items-center gap-2">
          <span className="font-medium text-foreground">{v.version}</span>
          {v.version === state.latest_version && <Badge variant="secondary">current</Badge>}
        </span>
      ),
      sortValue: (v) => v.version,
      filterValue: (v) => String(v.version),
      className: 'w-[120px]',
    },
    {
      header: 'Serial',
      accessor: (v) => (v.serial === null ? <MutedCell>—</MutedCell> : v.serial),
      sortValue: (v) => v.serial ?? -1,
      filterValue: (v) => (v.serial === null ? '' : String(v.serial)),
      className: 'w-[80px]',
    },
    {
      header: 'Source',
      accessor: (v) => <Badge variant="outline">{v.source}</Badge>,
      sortValue: (v) => v.source,
      filterValue: (v) => v.source,
      filterType: 'select',
      className: 'w-[100px]',
    },
    {
      header: 'Created By',
      accessor: (v) =>
        v.run_id ? (
          <span className="inline-flex flex-wrap items-center gap-1">
            <RunLink runId={v.run_id} />
            {v.step_id && (
              <span className="text-muted-foreground">
                · step <code className="text-xs">{v.step_id}</code>
              </span>
            )}
          </span>
        ) : (
          (v.created_by ?? <MutedCell>—</MutedCell>)
        ),
      sortValue: (v) => v.created_by ?? '',
      filterValue: (v) => [v.created_by, v.run_id, v.step_id].filter(Boolean).join(' '),
    },
    {
      header: 'Created',
      accessor: (v) => formatDateWithOffset(v.created_at),
      sortValue: (v) => v.created_at,
      filterValue: (v) => v.created_at,
    },
    {
      header: 'Updated',
      accessor: (v) => formatDateWithOffset(v.updated_at),
      sortValue: (v) => v.updated_at ?? '',
      filterValue: (v) => v.updated_at ?? '',
    },
    {
      header: 'Size',
      accessor: (v) => formatBytes(v.size_bytes),
      sortValue: (v) => v.size_bytes,
      filterValue: (v) => formatBytes(v.size_bytes),
      className: 'w-[90px]',
    },
    {
      header: 'Key',
      accessor: (v) => (
        <Badge
          variant="outline"
          title={
            v.key_source === 'platform'
              ? "Stored encrypted; the version's data key is wrapped with the platform key (HEGEMONY_TF_STATE_ENCRYPTION_KEY)"
              : "Stored encrypted; the version's data key is wrapped with a secret backend's Transit key"
          }
        >
          {v.key_source}
        </Badge>
      ),
      sortValue: (v) => v.key_source,
      filterValue: (v) => v.key_source,
      className: 'w-[100px]',
    },
    {
      header: 'SHA-256',
      accessor: (v) => (
        <code className="text-xs text-muted-foreground" title={v.sha256}>
          {v.sha256.slice(0, 12)}
        </code>
      ),
      sortValue: (v) => v.sha256,
      filterValue: (v) => v.sha256,
      className: 'w-[130px]',
    },
    {
      header: 'Actions',
      accessor: (v) => {
        const actions: RowAction[] = [];
        if (canDownload) {
          actions.push({
            label: 'Download (may hold secrets)',
            icon: <Download className="h-4 w-4" />,
            onClick: () => handleDownload(v.version),
          });
        }
        if (canRollback) {
          actions.push({
            label: 'Roll back to this version',
            icon: <RotateCcw className="h-4 w-4" />,
            onClick: () => setRollbackVersion(v.version),
            disabled: locked || v.version === state.latest_version,
          });
        }
        return <RowActions actions={actions} />;
      },
      className: 'w-[50px]',
      sortable: false,
      filterable: false,
    },
  ];

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="Terraform State"
        itemName={state.name}
        backTo={{ label: 'Terraform States', to: '/tf-states' }}
      >
        {canDelete && (
          <Button
            variant="outline"
            onClick={() => setShowDeleteDialog(true)}
            disabled={locked}
            title={locked ? 'Unlock the state (or end its hold) before deleting it' : undefined}
            className="gap-2 text-destructive hover:text-destructive"
          >
            <Trash2 className="h-4 w-4" />
            Delete state
          </Button>
        )}
      </PageHeader>

      <div className="grid gap-6 md:grid-cols-2">
        <SummaryCard
          state={state}
          keySource={versions.find((v) => v.version === state.latest_version)?.key_source}
        />
        <LockCard
          lock={state.lock}
          hold={state.hold ?? null}
          canForceUnlock={canForceUnlock}
          onForceUnlock={() => setShowUnlockDialog(true)}
        />
      </div>

      <ActivityCard
        events={activity}
        isLoading={activityLoading}
        error={activityError}
        hasOlder={activityHasOlder}
        loadingOlder={activityLoadingOlder}
        onLoadOlder={() => void loadOlderActivity()}
      />

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <History className="h-5 w-5" />
            Versions
          </CardTitle>
        </CardHeader>
        <CardContent>
          {versionsError ? (
            <p className="text-sm text-destructive">
              {versionsError instanceof Error ? versionsError.message : 'Failed to load versions'}
            </p>
          ) : versionsLoading ? (
            <p className="text-sm text-muted-foreground">Loading versions…</p>
          ) : (
            <DataTable
              columns={columns}
              data={versions}
              keyAccessor={(v) => String(v.version)}
              emptyMessage="No versions stored."
            />
          )}
        </CardContent>
      </Card>

      <ResourceAuditHistory resourceType="tf_state" resourceId={state.id} />

      <ConfirmDialog
        open={rollbackVersion !== null}
        onOpenChange={(open) => !open && setRollbackVersion(null)}
        title={`Roll Back to Version ${rollbackVersion ?? ''}`}
        description={`Make version ${rollbackVersion ?? ''} of "${state.name}" current again? It is saved as a new version ${state.latest_version + 1}, so no version is lost. The next plan compares your real resources with this older state.`}
        confirmLabel="Roll back"
        onConfirm={handleRollback}
      />

      <ConfirmDialog
        open={showUnlockDialog}
        onOpenChange={setShowUnlockDialog}
        title="Force Unlock State"
        description={
          state.hold && !state.lock
            ? `End the hold on "${state.name}"? Other runs and people can then lock and change the state before run ${state.hold.run_id.slice(0, 8)} applies; its apply then refuses its plan as out of date, and the run has to plan again.`
            : `Release the lock on "${state.name}" whoever holds it${state.hold ? ", and end the run's hold" : ''}? Only do this when the holder is gone, for example a crashed run or a closed laptop. If it is still working, two writers can change the state at once and leave it out of step with your real resources.`
        }
        confirmLabel="Force unlock"
        variant="destructive"
        onConfirm={handleForceUnlock}
      />

      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={setShowDeleteDialog}
        title="Delete State"
        description={`Delete "${state.name}" and all its versions (${versions.length} stored)? There is no restore. A plan that uses this name again starts from an empty state and plans to create every resource.`}
        confirmLabel="Delete Permanently"
        variant="destructive"
        onConfirm={handleDelete}
      />
    </div>
  );
}
