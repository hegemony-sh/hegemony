// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * YAML transport panel for Configuration Exchange.
 *
 * Two sub-modes:
 *   - download → trigger an export, save to file
 *   - upload   → pick a file OR paste YAML, then preview/apply or direct import
 *
 * Both paths route through `POST /config-exchange/operations` with
 * `layout=single_yaml`. Upload exposes the Plan → Apply two-step flow borrowed
 * from the original SettingsImport page. Inline mode was removed because the
 * upload textarea already accepts pasted content.
 */
import { useEffect, useRef, useState } from 'react';
import {
  ChevronRight,
  ClipboardCopy,
  Download,
  Eye,
  FileCheck,
  FileUp,
  Loader2,
} from 'lucide-react';

import { getConfigExchangeSchema } from '@/api/client';
import { useDispatchConfigExchangeOperation } from '@/api/hooks/configExchange';
import type {
  ConfigExchangeApplyResponse,
  ConfigExchangeOperationRequest,
  ConfigExchangePlanCounts,
  ConfigExchangePlanResponse,
  EntityDiff,
} from '@/api/contract';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { ErrorBanner } from '@/components/ui/error-banner';
import { Label } from '@/components/ui/label';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Textarea } from '@/components/ui/textarea';
import { cn } from '@/lib/utils';

// ── Constants ─────────────────────────────────────────────────────────────────

type YamlMode = 'download' | 'upload';

const SECTION_LABELS: Record<string, string> = {
  sites: 'Sites',
  devices: 'Devices',
  flows: 'Flows',
  variables: 'Variables',
  flow_attachments: 'Flow Attachments',
  notification_destinations: 'Notification Destinations',
  schedules: 'Schedules',
  webhooks: 'Webhooks',
  flow_subscriptions: 'Flow Subscriptions',
  git_repositories: 'Git Repositories',
};

// ── Root panel ────────────────────────────────────────────────────────────────

export function YamlPanel() {
  const [mode, setMode] = useState<YamlMode>('download');

  return (
    <div className="space-y-4">
      <Tabs value={mode} onValueChange={(v) => setMode(v as YamlMode)}>
        <TabsList aria-label="YAML transport">
          <TabsTrigger value="download">Download</TabsTrigger>
          <TabsTrigger value="upload">Upload</TabsTrigger>
        </TabsList>

        <TabsContent value="download">
          <DownloadPane />
        </TabsContent>

        {/* key resets component state when switching back to upload */}
        <TabsContent value="upload">
          <ImportPane key="upload" />
        </TabsContent>
      </Tabs>
    </div>
  );
}

// ── Download ──────────────────────────────────────────────────────────────────

function DownloadPane() {
  // Use the mutation hook so onSuccess invalidates the Operations History cache.
  const dispatch = useDispatchConfigExchangeOperation();
  const [error, setError] = useState<string | null>(null);
  const [includeFileCatalog, setIncludeFileCatalog] = useState(false);

  const handleDownload = async () => {
    setError(null);
    try {
      const request: ConfigExchangeOperationRequest = {
        operation: 'export',
        layout: 'single_yaml',
        transport: 'download',
        scope: 'platform',
        confirm_destructive: false,
        include_file_catalog: includeFileCatalog,
      };
      const response = await dispatch.mutateAsync(request);
      const yaml = await response.text();
      const blob = new Blob([yaml], { type: 'application/x-yaml' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'hegemony-export.yaml';
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Export failed');
    }
  };

  return (
    <div className="space-y-4">
      <div className="rounded-md border border-accent/20 bg-accent/5 p-4 space-y-2">
        <h2 className="font-medium text-foreground">YAML Export</h2>
        <p className="text-sm text-muted-foreground">
          Export sites, devices, flows, variables, attachments, notification destinations,
          schedules, webhooks, subscriptions, and git repositories to a YAML file.
        </p>
        <p className="text-sm text-muted-foreground">
          The exported file can be reviewed, stored as a backup, or re-imported into another
          Hegemony environment.
        </p>
      </div>
      <div className="flex items-start gap-2">
        <Checkbox
          id="cx-export-file-catalog"
          checked={includeFileCatalog}
          onCheckedChange={(checked) => setIncludeFileCatalog(checked === true)}
          disabled={dispatch.isPending}
          className="mt-0.5"
        />
        <Label htmlFor="cx-export-file-catalog" className="font-normal leading-snug">
          Include file catalog
          <span className="text-muted-foreground">
            {' '}
            — lists each file repository&apos;s files and folders, not their contents. An import
            claims the files it finds in the target&apos;s bucket.
          </span>
        </Label>
      </div>
      {error && <ErrorBanner error={error} />}
      <div className="flex justify-end border-t border-border pt-3">
        <Button onClick={handleDownload} disabled={dispatch.isPending} className="gap-2">
          {dispatch.isPending ? (
            <Loader2 className="h-4 w-4 animate-spin" />
          ) : (
            <Download className="h-4 w-4" />
          )}
          {dispatch.isPending ? 'Exporting…' : 'Download YAML'}
        </Button>
      </div>
    </div>
  );
}

// ── Import (Upload + Inline) ──────────────────────────────────────────────────

type ImportPhase =
  | { phase: 'idle' }
  | { phase: 'planning' }
  | { phase: 'planned'; plan: ConfigExchangePlanResponse }
  | { phase: 'applying'; plan: ConfigExchangePlanResponse }
  | { phase: 'applied'; result: ConfigExchangeApplyResponse }
  | { phase: 'failed'; error: string };

function ImportPane() {
  const [yaml, setYaml] = useState('');
  const [template, setTemplate] = useState('');
  const [templateError, setTemplateError] = useState<string | null>(null);
  const [state, setState] = useState<ImportPhase>({ phase: 'idle' });
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const dispatch = useDispatchConfigExchangeOperation();

  useEffect(() => {
    getConfigExchangeSchema()
      .then((schema) => {
        setTemplate(schema);
        setTemplateError(null);
      })
      .catch((err: unknown) => {
        setTemplateError(
          err instanceof Error ? err.message : 'Failed to load YAML template instructions',
        );
      });
  }, []);

  // ── File picker (upload only) ────────────────────────────────────────────
  const handleFileChange = (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = (e) => {
      setYaml(e.target?.result as string);
      setState({ phase: 'idle' });
    };
    reader.readAsText(file);
    // Reset so the same file can be re-selected later.
    event.target.value = '';
  };

  // ── Dispatch helpers ─────────────────────────────────────────────────────
  const makeRequest = (
    operation: ConfigExchangeOperationRequest['operation'],
    extra: Partial<ConfigExchangeOperationRequest> = {},
  ): ConfigExchangeOperationRequest => ({
    operation,
    layout: 'single_yaml',
    transport: 'upload',
    scope: 'platform',
    yaml_content: operation !== 'apply' ? yaml : undefined,
    confirm_destructive: false,
    include_file_catalog: false,
    ...extra,
  });

  const handlePlan = async () => {
    if (!yaml.trim()) return;
    setState({ phase: 'planning' });
    try {
      const response = await dispatch.mutateAsync(makeRequest('plan'));
      const plan = (await response.json()) as ConfigExchangePlanResponse;
      setState({ phase: 'planned', plan });
    } catch (err) {
      setState({ phase: 'failed', error: err instanceof Error ? err.message : 'Preview failed' });
    }
  };

  const handleApply = async (plan: ConfigExchangePlanResponse) => {
    setState({ phase: 'applying', plan });
    try {
      const response = await dispatch.mutateAsync(
        makeRequest('apply', {
          plan_id: plan.plan_id,
          content_sha256: plan.content_sha256,
        }),
      );
      const result = (await response.json()) as ConfigExchangeApplyResponse;
      setState({ phase: 'applied', result });
    } catch (err) {
      setState({ phase: 'failed', error: err instanceof Error ? err.message : 'Apply failed' });
    }
  };

  const handleImportDirect = async () => {
    if (!yaml.trim()) return;
    setState({ phase: 'planning' }); // reuse spinner
    try {
      const response = await dispatch.mutateAsync(makeRequest('import'));
      const result = (await response.json()) as ConfigExchangeApplyResponse;
      setState({ phase: 'applied', result });
    } catch (err) {
      setState({ phase: 'failed', error: err instanceof Error ? err.message : 'Import failed' });
    }
  };

  const handleReset = () => setState({ phase: 'idle' });

  // ── Derived display flags ────────────────────────────────────────────────
  const busy = state.phase === 'planning' || state.phase === 'applying';
  const showEditor =
    state.phase === 'idle' || state.phase === 'planning' || state.phase === 'failed';

  return (
    <div className="space-y-4">
      {/* ── Instructions + template loader ── */}
      <div className="rounded-md border border-accent/20 bg-accent/5 p-4 space-y-3">
        <h2 className="font-medium text-foreground">YAML Import Instructions</h2>
        <p className="text-sm text-muted-foreground">
          Import sites, devices, flows, variables, attachments, notification destinations,
          schedules, webhooks, subscriptions, and git repositories from a YAML file.
        </p>
        <ul className="list-disc space-y-1 pl-5 text-sm text-muted-foreground">
          <li>
            Entities are upserted by{' '}
            <code className="rounded bg-muted px-1 py-0.5 text-xs">name</code> — existing entries
            are updated.
          </li>
          <li>Devices reference sites by path and define access refs in access_config.</li>
          <li>
            Import order: sites → devices → flows → variables → attachments → destinations →
            schedules → webhooks → subscriptions → git repositories.
          </li>
        </ul>
        {templateError && <ErrorBanner error={templateError} />}
        {template && !templateError && (
          <Button
            variant="secondary"
            size="sm"
            disabled={busy}
            onClick={() => {
              setYaml(template);
              setState({ phase: 'idle' });
            }}
            className="gap-2"
          >
            <ClipboardCopy className="h-4 w-4" />
            Load Template
          </Button>
        )}
      </div>

      {/* ── Editor area (idle / planning / failed) ── */}
      {showEditor && (
        <>
          {/* File picker — always shown in upload mode */}
          <div className="flex items-center gap-4">
            {/* Hidden native input — styled button triggers it */}
            <input
              type="file"
              ref={fileInputRef}
              accept=".yaml,.yml"
              onChange={handleFileChange}
              className="hidden"
              aria-label="Upload YAML file"
            />
            <Button
              variant="secondary"
              onClick={() => fileInputRef.current?.click()}
              disabled={busy}
              className="gap-2"
            >
              <FileUp className="h-4 w-4" />
              Choose File
            </Button>
            <span className="text-sm text-muted-foreground">or paste YAML below</span>
          </div>

          <div>
            <Label htmlFor="cx-yaml-content" className="sr-only">
              YAML content
            </Label>
            <Textarea
              id="cx-yaml-content"
              value={yaml}
              onChange={(e) => setYaml(e.target.value)}
              rows={14}
              spellCheck={false}
              placeholder="# Paste YAML configuration here…"
              className="resize-y font-mono text-xs"
              disabled={busy}
            />
          </div>

          {state.phase === 'failed' && <ErrorBanner error={state.error} />}

          <div className="flex justify-end gap-3 border-t border-border pt-3">
            <Button
              variant="outline"
              onClick={handlePlan}
              disabled={busy || !yaml.trim()}
              className="gap-2"
            >
              {state.phase === 'planning' ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : (
                <Eye className="h-4 w-4" />
              )}
              {state.phase === 'planning' ? 'Previewing…' : 'Preview Changes'}
            </Button>
            <Button onClick={handleImportDirect} disabled={busy || !yaml.trim()}>
              Import
            </Button>
          </div>
        </>
      )}

      {/* ── Plan result (planned / applying) ── */}
      {(state.phase === 'planned' || state.phase === 'applying') && (
        <PlanResultPanel
          plan={state.plan}
          isApplying={state.phase === 'applying'}
          onApply={() => handleApply(state.plan)}
          onBack={handleReset}
        />
      )}

      {/* ── Apply result (applied) ── */}
      {state.phase === 'applied' && <ApplyResultPanel result={state.result} onBack={handleReset} />}
    </div>
  );
}

// ── Plan result panel ─────────────────────────────────────────────────────────

export function PlanResultPanel({
  plan,
  isApplying,
  onApply,
  onBack,
  applyLabel = 'Apply Import',
}: {
  plan: ConfigExchangePlanResponse;
  isApplying: boolean;
  onApply: () => void;
  onBack: () => void;
  applyLabel?: string;
}) {
  const hasChanges = plan.counts.created > 0 || plan.counts.updated > 0;
  const hasErrors = plan.counts.errors > 0;

  return (
    <div className="rounded-md border border-accent/30 bg-accent/5 p-4 space-y-4">
      <h3 className="flex items-center gap-2 font-medium text-foreground">
        <Eye className="h-4 w-4" />
        Preview — No changes applied yet
      </h3>

      <SummaryGrid summary={plan.summary ?? {}} diffs={plan.diffs ?? {}} />

      {hasErrors && (
        <p className="text-sm text-destructive">
          {plan.counts.errors} error{plan.counts.errors > 1 ? 's' : ''} detected — fix your YAML
          before applying.
        </p>
      )}
      <MessageList messages={plan.errors} tone="error" testId="cx-plan-errors" />
      <MessageList messages={plan.warnings} tone="warning" testId="cx-plan-warnings" />

      {!hasChanges && !hasErrors && (
        <p className="text-sm text-muted-foreground">Nothing to import — YAML is up to date.</p>
      )}

      <div className="flex justify-center gap-3 pt-2">
        <Button variant="outline" onClick={onBack} disabled={isApplying}>
          Back
        </Button>
        {hasChanges && !hasErrors && (
          <Button onClick={onApply} disabled={isApplying} className="gap-2">
            {isApplying && <Loader2 className="h-4 w-4 animate-spin" />}
            {isApplying ? 'Applying…' : applyLabel}
          </Button>
        )}
      </div>
    </div>
  );
}

// ── Apply result panel ────────────────────────────────────────────────────────

export function ApplyResultPanel({
  result,
  onBack,
  backLabel = 'Import more',
}: {
  result: ConfigExchangeApplyResponse;
  onBack: () => void;
  backLabel?: string;
}) {
  const normalizedStatus = (result.status ?? '').toLowerCase();
  const success =
    normalizedStatus === 'consumed' ||
    normalizedStatus === 'success' ||
    normalizedStatus === 'noop';

  return (
    <div
      className={cn(
        'rounded-md border p-4 space-y-4',
        success ? 'border-success/30 bg-success/5' : 'border-warning/30 bg-warning/5',
      )}
    >
      <h3
        className={cn(
          'flex items-center gap-2 font-medium',
          success ? 'text-success' : 'text-warning',
        )}
      >
        <FileCheck className="h-4 w-4" />
        {success ? 'Import Successful' : 'Import Completed with Issues'}
      </h3>

      <SummaryGrid summary={result.summary ?? {}} diffs={{}} />

      <MessageList messages={result.errors} tone="error" testId="cx-apply-errors" />
      <MessageList messages={result.warnings} tone="warning" testId="cx-apply-warnings" />

      <div className="flex justify-center pt-2">
        <Button variant="outline" onClick={onBack}>
          {backLabel}
        </Button>
      </div>
    </div>
  );
}

// ── Errors and warnings ───────────────────────────────────────────────────────

/** The item errors or warnings of a preview or import, one line each. */
function MessageList({
  messages,
  tone,
  testId,
}: {
  messages: string[] | undefined;
  tone: 'error' | 'warning';
  testId: string;
}) {
  if (!messages || messages.length === 0) return null;
  return (
    <ul
      data-testid={testId}
      className={cn(
        'list-disc space-y-0.5 pl-4 text-xs break-words',
        tone === 'error' ? 'text-destructive' : 'text-warning',
      )}
    >
      {messages.map((message, i) => (
        <li key={i}>{message}</li>
      ))}
    </ul>
  );
}

// ── Summary grid ──────────────────────────────────────────────────────────────

function SummaryGrid({
  summary,
  diffs,
}: {
  summary: Record<string, ConfigExchangePlanCounts>;
  diffs: Record<string, EntityDiff[]>;
}) {
  const sections = Object.keys(summary).filter((k) => {
    const s = summary[k];
    return s && s.created + s.updated + s.skipped + s.errors > 0;
  });

  if (sections.length === 0) {
    return <p className="text-sm text-muted-foreground">No entities matched this configuration.</p>;
  }

  return (
    <div className="grid grid-cols-2 gap-3">
      {sections.map((key) => (
        <ResultSection
          key={key}
          title={SECTION_LABELS[key] ?? key}
          summary={summary[key]!}
          diffs={diffs[key] ?? []}
        />
      ))}
    </div>
  );
}

// ── Per-section result ────────────────────────────────────────────────────────

function ResultSection({
  title,
  summary,
  diffs,
}: {
  title: string;
  summary: ConfigExchangePlanCounts;
  diffs: EntityDiff[];
}) {
  const total = summary.created + summary.updated + summary.skipped;
  if (total === 0 && summary.errors === 0) return null;

  return (
    <div className="space-y-2 rounded-md bg-muted/30 p-3">
      <h4 className="text-sm font-medium text-muted-foreground">{title}</h4>
      <div className="flex flex-wrap gap-2">
        {summary.created > 0 && (
          <span className="rounded bg-success/20 px-2 py-0.5 text-xs text-success">
            +{summary.created} created
          </span>
        )}
        {summary.updated > 0 && (
          <span className="rounded bg-info/20 px-2 py-0.5 text-xs text-info">
            ~{summary.updated} updated
          </span>
        )}
        {summary.skipped > 0 && (
          <span className="rounded bg-muted px-2 py-0.5 text-xs text-muted-foreground">
            {summary.skipped} skipped
          </span>
        )}
        {summary.errors > 0 && (
          <span className="rounded bg-destructive/20 px-2 py-0.5 text-xs text-destructive">
            {summary.errors} error{summary.errors > 1 ? 's' : ''}
          </span>
        )}
      </div>
      {diffs.length > 0 && (
        <ul className="mt-1 space-y-0.5 text-xs text-muted-foreground">
          {diffs.map((diff, i) => (
            <DiffItem key={i} diff={diff} />
          ))}
        </ul>
      )}
    </div>
  );
}

// ── Per-entity diff row ───────────────────────────────────────────────────────

function formatDiffValue(value: unknown): string {
  if (value == null) return '';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function DiffItem({ diff }: { diff: EntityDiff }) {
  const changes = diff.field_changes ?? [];
  const hasDetails = changes.length > 0;
  const [expanded, setExpanded] = useState(false);

  return (
    <li className="space-y-0.5">
      <button
        type="button"
        className={cn(
          'flex w-full items-start gap-1.5 text-left',
          hasDetails && 'cursor-pointer rounded px-1 -mx-1 hover:bg-muted/50',
        )}
        onClick={() => hasDetails && setExpanded(!expanded)}
        disabled={!hasDetails}
      >
        {hasDetails && (
          <ChevronRight
            className={cn(
              'mt-0.5 h-3 w-3 shrink-0 text-muted-foreground transition-transform',
              expanded && 'rotate-90',
            )}
          />
        )}
        <span
          className={cn(
            'mt-0.5 inline-block h-1.5 w-1.5 shrink-0 rounded-full',
            diff.action === 'create' ? 'bg-success' : 'bg-info',
          )}
        />
        <span>
          <span className="font-medium text-foreground">{diff.name}</span>
          {(diff.fields ?? []).length > 0 && (
            <span className="text-muted-foreground"> ({diff.fields!.join(', ')})</span>
          )}
        </span>
      </button>
      {expanded && (
        <div className="ml-6 mt-1 space-y-0.5 border-l-2 border-border pl-2">
          {changes.map((fc, i) => {
            const oldVal = fc.old != null ? formatDiffValue(fc.old) : null;
            const newVal = fc.new != null ? formatDiffValue(fc.new) : null;
            return (
              <div key={i} className="text-[11px] leading-relaxed">
                <span className="font-medium text-muted-foreground">{fc.field}:</span>{' '}
                {oldVal != null && <span className="text-destructive line-through">{oldVal}</span>}
                {oldVal != null && newVal != null && ' → '}
                {newVal != null && <span className="text-success">{newVal}</span>}
              </div>
            );
          })}
        </div>
      )}
    </li>
  );
}
