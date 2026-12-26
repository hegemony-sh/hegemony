// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * SettingsAuditStreaming - the destinations the audit log is streamed to.
 *
 * Platform admins only: a sink receives every organization's entries. Each
 * sink is a type an installed audit sink plugin provides (syslog, HTTPS, a
 * Splunk or Elastic preset, ...); its settings form is rendered from the
 * type's config schema, and credential fields take secret references, never
 * values. The API dispatcher sends entries in order and at least once; this
 * page shows how far each sink has got (`pending`), its state (healthy,
 * retrying, failing) and the last error. Saving a change makes a failing sink
 * due again. Adding, changing and deleting need a fresh sign-in (step-up),
 * which the API client asks for when the server requires it.
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { Pencil, PlugZap, Plus, Trash2 } from 'lucide-react';
import { toast } from 'sonner';

import {
  createAuditSink,
  deleteAuditSink,
  listAuditSinkTypes,
  listAuditSinks,
  testAuditSink,
  updateAuditSink,
} from '@/api/client';
import type { AuditSinkRead, AuditSinkTypeRead } from '@/api/contract';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { DataTable, type Column } from '@/components/DataTable';
import { EmptyState } from '@/components/EmptyState';
import { PermissionButton } from '@/components/PermissionButton';
import {
  SchemaForm,
  buildInitialConfig,
  hydrateConfig,
  type JsonSchema,
} from '@/components/SchemaForm';
import { StatusBadge } from '@/components/StatusBadge';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { Checkbox } from '@/components/ui/checkbox';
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
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { PageHeader } from '@/layout/PageHeader';
import { formatDateWithOffset } from '@/lib/formatters';

const FORMAT_LABELS: Record<string, string> = {
  'hegemony.v1': 'Hegemony JSON (hegemony.v1)',
  'cloudevents.v1': 'CloudEvents JSON',
  cef: 'CEF (ArcSight Common Event Format)',
  ocsf: 'OCSF',
  ecs: 'ECS',
};

/** The badge for a sink: disabled first, then the dispatcher's state. */
export function sinkState(sink: Pick<AuditSinkRead, 'enabled' | 'status'>): {
  label: string;
  status: 'success' | 'paused' | 'failed' | 'inactive';
} {
  if (!sink.enabled) return { label: 'Disabled', status: 'inactive' };
  if (sink.status === 'failing') return { label: 'Failing', status: 'failed' };
  if (sink.status === 'retrying') return { label: 'Retrying', status: 'paused' };
  return { label: 'Healthy', status: 'success' };
}

interface SinkDialogProps {
  open: boolean;
  sink: AuditSinkRead | null;
  types: AuditSinkTypeRead[];
  onOpenChange: (open: boolean) => void;
  onSaved: (sink: AuditSinkRead) => void;
}

function SinkDialog({ open, sink, types, onOpenChange, onSaved }: SinkDialogProps) {
  const editing = sink !== null;
  const [name, setName] = useState('');
  const [sinkType, setSinkType] = useState('');
  const [eventFormat, setEventFormat] = useState('hegemony.v1');
  const [config, setConfig] = useState<Record<string, unknown>>({});
  const [enabled, setEnabled] = useState(true);
  const [startFrom, setStartFrom] = useState<'now' | 'beginning'>('now');
  const [configErrors, setConfigErrors] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const typeInfo = useMemo(
    () => types.find((item) => item.sink_type === sinkType),
    [types, sinkType],
  );

  // Without its plugin a sink can only be turned off: the server cannot check any other change.
  const pluginMissing = sink !== null && !types.some((item) => item.sink_type === sink.sink_type);

  useEffect(() => {
    if (!open) return;
    setError(null);
    setStartFrom('now');
    if (sink) {
      const info = types.find((item) => item.sink_type === sink.sink_type);
      setName(sink.name);
      setSinkType(sink.sink_type);
      setEventFormat(sink.event_format);
      setEnabled(sink.enabled);
      setConfig(
        info
          ? hydrateConfig(info.config_schema as JsonSchema, {}, sink.config)
          : { ...sink.config },
      );
    } else {
      setName('');
      setSinkType('');
      setEventFormat('hegemony.v1');
      setEnabled(true);
      setConfig({});
    }
  }, [open, sink, types]);

  const chooseType = (next: string) => {
    const info = types.find((item) => item.sink_type === next);
    setSinkType(next);
    setConfig(info ? buildInitialConfig(info.config_schema as JsonSchema, {}) : {});
    if (info && !info.formats.includes(eventFormat)) {
      setEventFormat(info.formats[0] ?? 'hegemony.v1');
    }
  };

  const canSubmit =
    !saving &&
    (pluginMissing
      ? sink.enabled && !enabled
      : name.trim() !== '' &&
        sinkType !== '' &&
        typeInfo !== undefined &&
        Object.keys(configErrors).length === 0);

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!canSubmit) return;
    setSaving(true);
    setError(null);
    try {
      const saved = sink
        ? await updateAuditSink(
            sink.id,
            pluginMissing
              ? { enabled }
              : { name: name.trim(), event_format: eventFormat, config, enabled },
          )
        : await createAuditSink({
            name: name.trim(),
            sink_type: sinkType,
            event_format: eventFormat,
            config,
            enabled,
            start_from: startFrom,
          });
      onSaved(saved);
      onOpenChange(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save the sink');
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => !saving && onOpenChange(next)}>
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>{editing ? `Edit ${sink.name}` : 'Add Audit Sink'}</DialogTitle>
          <DialogDescription>
            Credentials are secret references such as {"{{ secret('openbao://siem/token') }}"} or{' '}
            {"{{ env('SIEM_TOKEN') }}"}, never the value itself.
          </DialogDescription>
        </DialogHeader>

        {error && (
          <div
            role="alert"
            className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-2 text-sm text-destructive"
          >
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit} className="mt-2 space-y-4">
          <div>
            <Label htmlFor="audit-sink-name">
              Name <span className="text-destructive">*</span>
            </Label>
            <Input
              id="audit-sink-name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="Corporate SIEM"
              maxLength={100}
              disabled={pluginMissing}
              required
            />
          </div>

          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            <div>
              <Label htmlFor="audit-sink-type">
                Type <span className="text-destructive">*</span>
              </Label>
              <Select value={sinkType} onValueChange={chooseType} disabled={editing}>
                <SelectTrigger id="audit-sink-type" aria-label="Type">
                  <SelectValue placeholder="Choose a type" />
                </SelectTrigger>
                <SelectContent>
                  {types.map((item) => (
                    <SelectItem key={item.sink_type} value={item.sink_type}>
                      {item.display_name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {typeInfo && (
                <p className="mt-1 text-xs text-muted-foreground">{typeInfo.description}</p>
              )}
            </div>
            <div>
              <Label htmlFor="audit-sink-format">Event format</Label>
              <Select value={eventFormat} onValueChange={setEventFormat} disabled={!typeInfo}>
                <SelectTrigger id="audit-sink-format" aria-label="Event format">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {(typeInfo?.formats ?? [eventFormat]).map((format) => (
                    <SelectItem key={format} value={format}>
                      {FORMAT_LABELS[format] ?? format}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>

          {pluginMissing && (
            <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-2 text-sm text-destructive">
              The plugin that provides &apos;{sink.sink_type}&apos; is not installed, so this sink
              cannot be edited or deliver until it is.
              {sink.enabled && ' You can only turn it off.'}
            </div>
          )}

          {typeInfo && (
            <div className="space-y-3 border-t border-border pt-4">
              <h4 className="text-sm font-medium text-foreground">Connection</h4>
              <SchemaForm
                schema={typeInfo.config_schema as JsonSchema}
                value={config}
                onChange={setConfig}
                onValidityChange={setConfigErrors}
                allowEnvAndFile
              />
            </div>
          )}

          <div className="space-y-3 border-t border-border pt-4">
            {!editing && (
              <div>
                <Label htmlFor="audit-sink-start">First delivery</Label>
                <Select
                  value={startFrom}
                  onValueChange={(value) => setStartFrom(value as 'now' | 'beginning')}
                >
                  <SelectTrigger id="audit-sink-start" aria-label="First delivery">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="now">New entries only</SelectItem>
                    <SelectItem value="beginning">Every entry still held</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            )}
            <div className="flex items-center gap-2">
              <Checkbox
                id="audit-sink-enabled"
                checked={enabled}
                disabled={pluginMissing && !sink.enabled}
                onCheckedChange={(value) => setEnabled(value === true)}
              />
              <Label htmlFor="audit-sink-enabled">Enabled</Label>
            </div>
            <p className="text-xs text-muted-foreground">
              While a sink is enabled, retention keeps the entries it has not received, for at most
              the hold the platform sets. A disabled sink holds nothing.
            </p>
          </div>

          <DialogFooter>
            <Button
              type="button"
              variant="ghost"
              disabled={saving}
              onClick={() => onOpenChange(false)}
            >
              Cancel
            </Button>
            <Button type="submit" disabled={!canSubmit}>
              {saving ? 'Saving…' : editing ? 'Save' : 'Add sink'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

export default function SettingsAuditStreaming() {
  const [sinks, setSinks] = useState<AuditSinkRead[]>([]);
  const [types, setTypes] = useState<AuditSinkTypeRead[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editing, setEditing] = useState<AuditSinkRead | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<AuditSinkRead | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [testing, setTesting] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    try {
      const [nextSinks, nextTypes] = await Promise.all([listAuditSinks(), listAuditSinkTypes()]);
      setSinks(nextSinks);
      setTypes(nextTypes);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load audit sinks');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const handleDelete = async () => {
    if (!deleteTarget) return;
    setDeleting(true);
    try {
      await deleteAuditSink(deleteTarget.id);
      toast.success(`${deleteTarget.name} no longer receives the audit log`);
      setDeleteTarget(null);
      await loadData();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to delete');
    } finally {
      setDeleting(false);
    }
  };

  const handleTest = async (sink: AuditSinkRead) => {
    setTesting(sink.id);
    try {
      const result = await testAuditSink(sink.id);
      if (result.success) {
        toast.success(`${sink.name}: connection works`);
      } else {
        toast.error(`${sink.name}: ${result.message ?? 'connection test failed'}`);
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Connection test failed');
    } finally {
      setTesting(null);
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  const typeName = (sinkType: string) =>
    types.find((item) => item.sink_type === sinkType)?.display_name ?? sinkType;
  const canCheck = (sinkType: string) =>
    types.find((item) => item.sink_type === sinkType)?.can_check ?? false;

  const columns: Column<AuditSinkRead>[] = [
    {
      header: 'Name',
      accessor: (sink) => <span className="font-medium text-foreground">{sink.name}</span>,
      sortValue: (sink) => sink.name,
      filterValue: (sink) => sink.name,
    },
    {
      header: 'Type',
      accessor: (sink) => (
        <div className="text-sm">
          <div>{typeName(sink.sink_type)}</div>
          <div className="text-xs text-muted-foreground">
            {FORMAT_LABELS[sink.event_format] ?? sink.event_format}
          </div>
        </div>
      ),
      sortValue: (sink) => sink.sink_type,
      filterValue: (sink) => `${sink.sink_type} ${sink.event_format}`,
    },
    {
      header: 'State',
      accessor: (sink) => {
        const state = sinkState(sink);
        return (
          <div className="space-y-1">
            <StatusBadge status={state.status} showDot>
              {state.label}
            </StatusBadge>
            {sink.enabled && sink.status !== 'healthy' && sink.last_error && (
              <p className="max-w-xs text-xs text-destructive break-words">{sink.last_error}</p>
            )}
            {sink.enabled && sink.status === 'retrying' && sink.next_attempt_at && (
              <p className="text-xs text-muted-foreground">
                Next attempt {formatDateWithOffset(sink.next_attempt_at)}
              </p>
            )}
          </div>
        );
      },
      sortValue: (sink) => sinkState(sink).label,
      filterValue: (sink) => sinkState(sink).label,
    },
    {
      header: 'Pending',
      accessor: (sink) => <span className="tabular-nums">{sink.pending.toLocaleString()}</span>,
      sortValue: (sink) => sink.pending,
      filterable: false,
    },
    {
      header: 'Last delivery',
      accessor: (sink) => (
        <span className="text-sm">
          {sink.last_delivered_at ? formatDateWithOffset(sink.last_delivered_at) : 'Never'}
        </span>
      ),
      sortValue: (sink) => sink.last_delivered_at ?? '',
      filterable: false,
    },
    {
      header: 'Actions',
      accessor: (sink) => (
        <div className="flex items-center gap-1">
          {canCheck(sink.sink_type) && (
            <PermissionButton
              requires={{ method: 'POST', path: '/settings/audit-sinks/{sink_id}/test' }}
              size="sm"
              variant="ghost"
              aria-label={`Test ${sink.name}`}
              disabled={testing === sink.id}
              onClick={() => handleTest(sink)}
            >
              <PlugZap className="mr-2 h-4 w-4" />
              {testing === sink.id ? 'Testing…' : 'Test'}
            </PermissionButton>
          )}
          <PermissionButton
            requires={{ method: 'PATCH', path: '/settings/audit-sinks/{sink_id}' }}
            size="sm"
            variant="ghost"
            aria-label={`Edit ${sink.name}`}
            onClick={() => {
              setEditing(sink);
              setDialogOpen(true);
            }}
          >
            <Pencil className="mr-2 h-4 w-4" />
            Edit
          </PermissionButton>
          <PermissionButton
            requires={{ method: 'DELETE', path: '/settings/audit-sinks/{sink_id}' }}
            size="sm"
            variant="ghost"
            className="text-destructive hover:text-destructive"
            aria-label={`Delete ${sink.name}`}
            onClick={() => setDeleteTarget(sink)}
          >
            <Trash2 className="mr-2 h-4 w-4" />
            Delete
          </PermissionButton>
        </div>
      ),
      className: 'w-[260px]',
      sortable: false,
      filterable: false,
    },
  ];

  return (
    <div>
      <PageHeader title="Audit Streaming" backTo={{ label: 'Settings', to: '/settings' }}>
        <PermissionButton
          requires={{ method: 'POST', path: '/settings/audit-sinks' }}
          disabled={types.length === 0}
          onClick={() => {
            setEditing(null);
            setDialogOpen(true);
          }}
        >
          <Plus className="mr-2 h-4 w-4" />
          Add sink
        </PermissionButton>
      </PageHeader>

      <p className="mb-4 text-sm text-muted-foreground">
        Every audit entry of every organization goes to each enabled sink, in order and at least
        once; receivers drop repeats by the entry&apos;s id. A sink that cannot be reached retries
        with growing delays; one whose configuration is refused stops until you change it. Changes
        are audited and need a fresh sign-in.
      </p>

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      {!error && types.length === 0 && (
        <div className="mb-4 rounded-md border border-border bg-muted px-4 py-3 text-sm text-muted-foreground">
          No audit sink types are available, so no sink can be added. A sink needs a plugin release
          that registers a sink type (syslog, HTTPS, OTLP or a preset) in the API image.
        </div>
      )}

      <Card>
        <CardContent className="pt-6">
          {sinks.length === 0 && !error ? (
            <EmptyState
              title="No audit sinks"
              description="The audit log stays in Hegemony. Add a sink to stream it to your SIEM or log collector."
            />
          ) : sinks.length > 0 ? (
            <DataTable columns={columns} data={sinks} keyAccessor="id" />
          ) : null}
        </CardContent>
      </Card>

      <SinkDialog
        open={dialogOpen}
        sink={editing}
        types={types}
        onOpenChange={(open) => {
          setDialogOpen(open);
          if (!open) setEditing(null);
        }}
        onSaved={(saved) => {
          toast.success(editing ? `${saved.name} saved` : `${saved.name} added`);
          loadData();
        }}
      />
      <ConfirmDialog
        open={deleteTarget !== null}
        onOpenChange={(open) => !open && setDeleteTarget(null)}
        title="Delete Audit Sink"
        description="The sink stops receiving the audit log, and retention no longer keeps entries for it."
        confirmLabel="Delete"
        onConfirm={handleDelete}
        loading={deleting}
        variant="destructive"
      />
    </div>
  );
}
