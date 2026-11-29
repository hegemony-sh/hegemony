// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * AuditEntryDetailDialog - everything one audit entry recorded, laid out as
 * the questions an auditor asks: WHEN, WHO, WHAT, DETAILS, CHANGES.
 *
 * Read-only by design. The dialog is reachable from the audit log table and
 * from a resource page's History card, and every entry has a shareable link
 * (`/settings/audit-log?entry=<id>`).
 */

import { useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { Check, Copy, Link2 } from 'lucide-react';
import type { AuditLogEntry } from '@/api/client';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { DiffViewer } from '@/components/DiffViewer';
import { FieldDiffTable } from './FieldDiffTable';
import { DefinitionDiff } from './DefinitionDiff';
import { formatDateWithOffset, formatTimeAgo } from '@/lib/formatters';
import { formatValue, parseAuditDetails } from '@/lib/auditDiff';
import {
  actionBadgeVariant,
  actorLabel,
  humanizeAction,
  humanizeAuthMethod,
  humanizeResourceType,
  outcomeBadgeVariant,
  resourceRoute,
} from '@/lib/auditPresentation';
import { useCopyToClipboard } from '@/lib/useCopyToClipboard';

interface AuditEntryDetailDialogProps {
  entry: AuditLogEntry | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Org id → display name, for the WHAT card. */
  orgNameById?: Map<string, string>;
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="space-y-0.5">
      <dt className="text-xs uppercase tracking-wide text-muted-foreground">{label}</dt>
      <dd className="text-sm break-all">{children}</dd>
    </div>
  );
}

function CopyButton({ text, label }: { text: string; label: string }) {
  const { copy, state } = useCopyToClipboard();
  return (
    <Button
      type="button"
      variant="ghost"
      size="sm"
      className="h-6 px-1.5"
      onClick={() => void copy(text)}
      aria-label={label}
      title={label}
    >
      {state === 'copied' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
    </Button>
  );
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="rounded-lg border border-border bg-card p-4">
      <h3 className="mb-3 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        {title}
      </h3>
      {children}
    </section>
  );
}

export function entryLink(entryId: string): string {
  return `/settings/audit-log?entry=${encodeURIComponent(entryId)}`;
}

export function AuditEntryDetailDialog({
  entry,
  open,
  onOpenChange,
  orgNameById,
}: AuditEntryDetailDialogProps) {
  const [changesTab, setChangesTab] = useState<'fields' | 'text'>('fields');
  const details = useMemo(() => parseAuditDetails(entry?.details_json ?? null), [entry]);

  if (!entry) {
    return <Dialog open={open} onOpenChange={onOpenChange} />;
  }

  const route = resourceRoute(entry.resource_type, entry.resource_id, entry.action);
  const authMethod = humanizeAuthMethod(entry.actor_auth_method);
  const orgLabel = entry.org_id ? (orgNameById?.get(entry.org_id) ?? entry.org_id) : 'Platform';
  const absoluteLink =
    typeof window !== 'undefined'
      ? `${window.location.origin}${entryLink(entry.id)}`
      : entryLink(entry.id);
  const hasBefore = details.before !== null;
  const hasAfter = details.after !== null;
  const extraEntries = Object.entries(details.extra);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        className="sm:max-w-5xl max-h-[85vh] overflow-auto"
        data-testid="audit-entry-dialog"
      >
        <DialogHeader>
          <DialogTitle className="flex flex-wrap items-center gap-2">
            <Badge variant={actionBadgeVariant(entry.action)}>{humanizeAction(entry.action)}</Badge>
            <span>{humanizeResourceType(entry.resource_type)}</span>
            {entry.resource_name && (
              <span className="font-normal text-muted-foreground">
                {route ? (
                  <Link to={route} className="underline-offset-2 hover:underline">
                    {entry.resource_name}
                  </Link>
                ) : (
                  entry.resource_name
                )}
              </span>
            )}
            <Badge variant={outcomeBadgeVariant(entry.outcome)} className="capitalize">
              {entry.outcome}
            </Badge>
            {details.truncated && (
              <Badge
                variant="outline"
                title="Snapshots were replaced by digests to fit the size limit"
              >
                truncated
              </Badge>
            )}
          </DialogTitle>
          <DialogDescription>
            {formatDateWithOffset(entry.ts, { seconds: true })} · {formatTimeAgo(entry.ts)} · by{' '}
            {actorLabel(entry)}
          </DialogDescription>
        </DialogHeader>

        <div className="grid gap-4 md:grid-cols-3">
          <Section title="When">
            <dl className="space-y-2">
              <Field label="UTC">
                {new Date(entry.ts)
                  .toISOString()
                  .replace('T', ' ')
                  .replace(/\.\d+Z$/, ' UTC')}
              </Field>
              <Field label="Local">
                {new Date(entry.ts).toLocaleString(undefined, {
                  timeZoneName: 'short',
                })}
              </Field>
              <Field label="Relative">{formatTimeAgo(entry.ts)}</Field>
              <Field label="Raw">
                <span className="font-mono text-xs">{entry.ts}</span>
              </Field>
            </dl>
          </Section>

          <Section title="Who">
            <dl className="space-y-2">
              <Field label="Actor">{actorLabel(entry)}</Field>
              {entry.actor_sub && (
                <Field label="Subject">
                  <span className="font-mono text-xs">{entry.actor_sub}</span>
                </Field>
              )}
              <Field label="Authenticated via">
                {authMethod ? (
                  <Badge variant="outline" data-testid="audit-auth-method">
                    {authMethod}
                  </Badge>
                ) : (
                  <span className="text-muted-foreground">Not recorded</span>
                )}
              </Field>
              <Field label="Client address">
                {entry.client_ip ?? <span className="text-muted-foreground">Not recorded</span>}
              </Field>
              <Field label="User agent">
                {entry.user_agent ? (
                  <span className="text-xs" data-testid="audit-user-agent">
                    {entry.user_agent}
                  </span>
                ) : (
                  <span className="text-muted-foreground">Not recorded</span>
                )}
              </Field>
            </dl>
          </Section>

          <Section title="What">
            <dl className="space-y-2">
              <Field label="Object">
                {humanizeResourceType(entry.resource_type)}
                {entry.resource_name ? ` · ${entry.resource_name}` : ''}
              </Field>
              <Field label="Object id">
                {entry.resource_id ? (
                  <span className="inline-flex max-w-full items-center gap-1">
                    <span className="font-mono text-xs">{entry.resource_id}</span>
                    <CopyButton text={entry.resource_id} label="Copy object id" />
                  </span>
                ) : (
                  <span className="text-muted-foreground">None</span>
                )}
              </Field>
              <Field label="Organization">{orgLabel}</Field>
              <Field label="Event">
                <span className="font-mono text-xs">{entry.event_type}</span>
              </Field>
              {details.request && (
                <Field label="Request">
                  <span className="font-mono text-xs" data-testid="audit-request">
                    {details.request.method} {details.request.path}
                  </span>
                </Field>
              )}
              <Field label="Entry id">
                <span className="inline-flex max-w-full items-center gap-1">
                  <span className="font-mono text-xs">{entry.id}</span>
                  <CopyButton text={entry.id} label="Copy entry id" />
                </span>
              </Field>
            </dl>
          </Section>
        </div>

        {extraEntries.length > 0 && (
          <Section title="Details">
            <dl className="grid gap-x-6 gap-y-2 sm:grid-cols-2" data-testid="audit-details">
              {extraEntries.map(([key, value]) => (
                <Field key={key} label={key}>
                  {typeof value === 'object' && value !== null ? (
                    <pre className="max-h-40 overflow-auto rounded bg-muted px-2 py-1 text-xs">
                      {formatValue(value)}
                    </pre>
                  ) : (
                    <span className="font-mono text-xs">{formatValue(value)}</span>
                  )}
                </Field>
              ))}
            </dl>
          </Section>
        )}

        <Section title="Changes">
          {hasBefore && hasAfter ? (
            <Tabs
              value={changesTab}
              onValueChange={(value) => setChangesTab(value as 'fields' | 'text')}
            >
              <TabsList>
                <TabsTrigger value="fields">Fields</TabsTrigger>
                <TabsTrigger value="text">Text diff</TabsTrigger>
              </TabsList>
              <TabsContent value="fields" className="mt-3 space-y-4">
                {details.definitionDiff && <DefinitionDiff diff={details.definitionDiff} />}
                <FieldDiffTable changes={details.changes} />
              </TabsContent>
              <TabsContent value="text" className="mt-3">
                <div className="h-[400px]">
                  <DiffViewer
                    beforeText={JSON.stringify(details.before, null, 2)}
                    afterText={JSON.stringify(details.after, null, 2)}
                    beforeTitle="Before"
                    afterTitle="After"
                  />
                </div>
              </TabsContent>
            </Tabs>
          ) : hasBefore || hasAfter ? (
            <div>
              <h4 className="mb-2 text-sm font-medium">
                {hasBefore ? 'State before' : 'State after'}
              </h4>
              <pre
                className="max-h-[300px] overflow-auto rounded bg-muted p-3 text-xs"
                data-testid="audit-single-snapshot"
              >
                {JSON.stringify(hasBefore ? details.before : details.after, null, 2)}
              </pre>
            </div>
          ) : (
            <p className="text-sm text-muted-foreground" data-testid="audit-no-snapshot">
              No snapshot recorded for this entry.
            </p>
          )}
        </Section>

        <div className="flex flex-wrap justify-end gap-2 border-t border-border pt-3">
          <CopyJsonButton entry={entry} />
          <CopyLinkButton link={absoluteLink} />
        </div>
      </DialogContent>
    </Dialog>
  );
}

function CopyJsonButton({ entry }: { entry: AuditLogEntry }) {
  const { copy, state } = useCopyToClipboard();
  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      onClick={() => void copy(JSON.stringify(entry, null, 2))}
      className="gap-2"
    >
      {state === 'copied' ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}
      Copy JSON
    </Button>
  );
}

function CopyLinkButton({ link }: { link: string }) {
  const { copy, state } = useCopyToClipboard();
  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      onClick={() => void copy(link)}
      className="gap-2"
      data-testid="audit-copy-link"
    >
      {state === 'copied' ? <Check className="h-4 w-4" /> : <Link2 className="h-4 w-4" />}
      Copy link
    </Button>
  );
}
