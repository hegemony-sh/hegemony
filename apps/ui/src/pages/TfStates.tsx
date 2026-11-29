// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * TfStates - the organization's managed Terraform/OpenTofu states.
 *
 * Metadata only: the API never returns state content here. A state appears
 * the first time a tf.plan step with managed state, or someone using the HTTP
 * backend, writes it. Import state creates one from an existing state file,
 * to move a configuration into Hegemony; it never changes a state that exists.
 * The list polls so a lock taken by a running plan or apply, or a run's hold
 * from its plan until its apply, shows up without a reload.
 */

import { useEffect, useRef, useState, type ChangeEvent, type FormEvent } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { FileUp, Layers } from 'lucide-react';
import { toast } from 'sonner';

import { importTfState, listTfStates } from '@/api/client';
import type { TfStateHold, TfStateLock, TfStateRead } from '@/api/contract';
import { usePermissions } from '@/auth';
import { DataTable, type Column } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { PageHeader } from '@/layout/PageHeader';
import { formatBytes, formatDateWithOffset, formatTimeAgo } from '@/lib/formatters';
import { MutedCell, NameCell } from '@/lib/table-cells';

/** Who holds the lock, and since when; a run holder links to the run. */
function LockCell({ lock }: { lock: TfStateLock }) {
  const runId = lock.locked_by_run_id;
  // "OperationTypeApply" (what the tools send) reads as "Apply".
  const operation = lock.operation?.replace(/^OperationType/, '');
  return (
    <div className="space-y-1">
      <Badge variant="warning" title={`Lock ID ${lock.id}`}>
        Locked
      </Badge>
      <p className="text-xs text-muted-foreground">
        {operation ? `${operation} by ` : 'By '}
        {runId ? (
          <Link
            to={`/runs/${runId}`}
            className="text-primary hover:underline"
            onClick={(e) => e.stopPropagation()}
          >
            run {runId.slice(0, 8)}
          </Link>
        ) : (
          (lock.locked_by ?? lock.who ?? 'unknown')
        )}
        {lock.locked_at && (
          <span title={formatDateWithOffset(lock.locked_at)}>
            {' '}
            · {formatTimeAgo(lock.locked_at)}
          </span>
        )}
      </p>
    </div>
  );
}

/** The run holding the state from its plan until its apply, and since when. */
function HoldCell({ hold }: { hold: TfStateHold }) {
  return (
    <div className="space-y-1">
      <Badge
        variant="secondary"
        title={`Only this run can lock or write the state until it applies or ends (${hold.id})`}
      >
        Held until apply
      </Badge>
      <p className="text-xs text-muted-foreground">
        For{' '}
        <Link
          to={`/runs/${hold.run_id}`}
          className="text-primary hover:underline"
          onClick={(e) => e.stopPropagation()}
        >
          run {hold.run_id.slice(0, 8)}
        </Link>
        {hold.held_at && (
          <span title={formatDateWithOffset(hold.held_at)}> · {formatTimeAgo(hold.held_at)}</span>
        )}
      </p>
    </div>
  );
}

/** The state names the API accepts. */
const STATE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;

/** A state name from a file name: `network-core.tfstate` gives `network-core`. */
function nameFromFile(fileName: string): string {
  return fileName
    .replace(/\.(tfstate(\.backup)?|json)$/i, '')
    .replace(/[^A-Za-z0-9._-]+/g, '-')
    .replace(/^[^A-Za-z0-9]+/, '')
    .slice(0, 128);
}

/** Pick a state file and a name for the new state, then upload the file as it is. */
function ImportStateDialog({
  open,
  onOpenChange,
  existingNames,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  existingNames: ReadonlySet<string>;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [name, setName] = useState('');
  // Until the name is typed, it follows the chosen file's name.
  const [nameEdited, setNameEdited] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setFile(null);
    setName('');
    setNameEdited(false);
    setError(null);
  }, [open]);

  const trimmed = name.trim();
  let nameProblem: string | null = null;
  if (trimmed && !STATE_NAME_RE.test(trimmed)) {
    nameProblem = "Use 1-128 letters, digits, '.', '_' or '-', starting with a letter or digit";
  } else if (existingNames.has(trimmed)) {
    nameProblem = `A state called "${trimmed}" already exists`;
  }

  const handleFileChange = (e: ChangeEvent<HTMLInputElement>) => {
    const chosen = e.target.files?.[0];
    // Cleared so choosing the same file again still fires a change.
    e.target.value = '';
    if (!chosen) return;
    setFile(chosen);
    setError(null);
    if (!nameEdited) setName(nameFromFile(chosen.name));
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (!file || !trimmed || nameProblem) return;
    setSaving(true);
    setError(null);
    try {
      const created = await importTfState(trimmed, file);
      toast.success(`State "${created.name}" imported`);
      onOpenChange(false);
      navigate(`/tf-states/${encodeURIComponent(created.name)}`);
      void queryClient.invalidateQueries({ queryKey: ['tf-states'] });
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to import the state');
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => !saving && onOpenChange(next)}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Import State</DialogTitle>
          <DialogDescription>
            Move an existing Terraform or OpenTofu configuration into Hegemony: its state file
            becomes the first version of a new managed state.
          </DialogDescription>
        </DialogHeader>

        {error && (
          <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-2 text-sm text-destructive">
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit} className="space-y-4 mt-2">
          <div className="space-y-2">
            <Label htmlFor="tf-state-import-file">State file</Label>
            <input
              id="tf-state-import-file"
              type="file"
              ref={fileInputRef}
              accept=".tfstate,.json,.backup,application/json"
              onChange={handleFileChange}
              className="hidden"
            />
            <div className="flex items-center gap-3">
              <Button
                type="button"
                variant="secondary"
                onClick={() => fileInputRef.current?.click()}
                disabled={saving}
                className="gap-2"
              >
                <FileUp className="h-4 w-4" />
                Choose File
              </Button>
              <span className="min-w-0 truncate text-sm text-muted-foreground">
                {file ? `${file.name} (${formatBytes(file.size)})` : 'No file chosen'}
              </span>
            </div>
            <p className="text-xs text-muted-foreground">
              Get it from the current backend with{' '}
              <code className="whitespace-nowrap">terraform state pull &gt; core.tfstate</code> or{' '}
              <code className="whitespace-nowrap">tofu state pull &gt; core.tfstate</code>.
            </p>
          </div>

          <div className="space-y-2">
            <Label htmlFor="tf-state-import-name">Name</Label>
            <Input
              id="tf-state-import-name"
              value={name}
              onChange={(e) => {
                setName(e.target.value);
                setNameEdited(true);
              }}
              placeholder="network-core"
              aria-invalid={nameProblem ? true : undefined}
            />
            <p className={`text-xs ${nameProblem ? 'text-destructive' : 'text-muted-foreground'}`}>
              {nameProblem ?? 'The State name to give the tf.plan step.'}
            </p>
          </div>

          <p className="text-xs text-muted-foreground">
            A state file can hold secrets: Hegemony stores it encrypted and records the import in
            the audit log. Once it is imported, stop using the old backend, so the two copies do not
            drift apart.
          </p>

          <DialogFooter>
            <Button
              type="button"
              variant="ghost"
              onClick={() => onOpenChange(false)}
              disabled={saving}
            >
              Cancel
            </Button>
            <Button type="submit" disabled={saving || !file || !trimmed || nameProblem !== null}>
              {saving ? 'Importing...' : 'Import'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

/** Locked (a plan or apply is running), held for a run until it applies, or neither. */
function lockStatus(state: TfStateRead): 'Locked' | 'Held' | 'Unlocked' {
  if (state.lock) return 'Locked';
  return state.hold ? 'Held' : 'Unlocked';
}

export default function TfStates() {
  const navigate = useNavigate();
  // can() fails open without data, so Import waits for a real answer and stays
  // hidden when none comes.
  const { can, isLoading: permissionsLoading, isError: permissionsFailed } = usePermissions();
  const canImport =
    !permissionsLoading && !permissionsFailed && can('POST', '/tf-states/{name}/import');
  const [showImport, setShowImport] = useState(false);
  const {
    data: states = [],
    isLoading,
    error,
  } = useQuery({
    queryKey: ['tf-states'],
    queryFn: listTfStates,
    refetchInterval: 15000,
    refetchIntervalInBackground: false,
  });

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  const columns: Column<TfStateRead>[] = [
    {
      header: 'Name',
      accessor: (s) => (
        <span className="inline-flex items-center gap-2 whitespace-nowrap">
          <Link
            to={`/tf-states/${encodeURIComponent(s.name)}`}
            className="hover:underline"
            onClick={(e) => e.stopPropagation()}
          >
            <NameCell>{s.name}</NameCell>
          </Link>
          {s.client_encrypted && (
            <Badge
              variant="outline"
              title="OpenTofu also encrypts this state before sending it, so Hegemony cannot read its serial or lineage. Every state is stored encrypted either way."
            >
              OpenTofu-encrypted
            </Badge>
          )}
        </span>
      ),
      sortValue: (s) => s.name,
      filterValue: (s) => s.name,
    },
    {
      header: 'Version',
      accessor: (s) => s.latest_version,
      sortValue: (s) => s.latest_version,
      filterValue: (s) => String(s.latest_version),
      className: 'w-[90px]',
    },
    {
      header: 'Serial',
      accessor: (s) => (s.serial === null ? <MutedCell>—</MutedCell> : s.serial),
      sortValue: (s) => s.serial ?? -1,
      filterValue: (s) => (s.serial === null ? '' : String(s.serial)),
      className: 'w-[90px]',
    },
    {
      header: 'Size',
      accessor: (s) => formatBytes(s.size_bytes),
      sortValue: (s) => s.size_bytes ?? 0,
      filterValue: (s) => formatBytes(s.size_bytes),
      className: 'w-[100px]',
    },
    {
      header: 'Updated',
      accessor: (s) => formatDateWithOffset(s.updated_at ?? s.created_at),
      sortValue: (s) => s.updated_at ?? s.created_at,
      filterValue: (s) => s.updated_at ?? s.created_at,
    },
    {
      header: 'Lock',
      accessor: (s) =>
        s.lock || s.hold ? (
          <div className="space-y-2">
            {s.lock && <LockCell lock={s.lock} />}
            {s.hold && <HoldCell hold={s.hold} />}
          </div>
        ) : (
          <MutedCell>Unlocked</MutedCell>
        ),
      sortValue: (s) => ({ Locked: 2, Held: 1, Unlocked: 0 })[lockStatus(s)],
      filterValue: lockStatus,
      filterType: 'select',
      className: 'min-w-[200px]',
    },
  ];

  return (
    <div>
      <PageHeader title="Terraform States">
        {canImport && (
          <Button onClick={() => setShowImport(true)} className="gap-2">
            <FileUp className="h-4 w-4" />
            Import state
          </Button>
        )}
      </PageHeader>

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error instanceof Error ? error.message : 'Failed to load states'}
        </div>
      )}

      <Card>
        <CardContent className="pt-6">
          {states.length === 0 && !error ? (
            <EmptyState
              icon={<Layers className="h-12 w-12" />}
              title="No Terraform states yet"
              description="A state appears here when a tf.plan step with managed state runs, when someone uses the HTTP backend from their machine, or when you import an existing state file."
            />
          ) : states.length > 0 ? (
            <DataTable
              columns={columns}
              data={states}
              keyAccessor="name"
              onRowClick={(s) => navigate(`/tf-states/${encodeURIComponent(s.name)}`)}
            />
          ) : null}
        </CardContent>
      </Card>

      <ImportStateDialog
        open={showImport}
        onOpenChange={setShowImport}
        existingNames={new Set(states.map((s) => s.name))}
      />
    </div>
  );
}
