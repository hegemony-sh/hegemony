// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Organization-to-organization panel for Configuration Exchange.
 *
 * Copies flows, with the objects they use, from one organization to another:
 * pick the two organizations and the flows, then preview and apply. The API
 * builds an ordinary bundle for the target (`POST /config-exchange/transfer/bundle`,
 * which writes nothing); preview and apply are the YAML import's own Plan →
 * Apply steps, so the same rules and the same history apply. Nothing is
 * removed from the source.
 */
import { useMemo, useState } from 'react';
import { ArrowRight, Eye, Loader2 } from 'lucide-react';

import {
  useBuildConfigExchangeTransferBundle,
  useConfigExchangeTransferFlows,
  useConfigExchangeTransferOrganizations,
  useDispatchConfigExchangeOperation,
} from '@/api/hooks/configExchange';
import type {
  ConfigExchangeApplyResponse,
  ConfigExchangePlanResponse,
  ConfigExchangeTransferItem,
  ConfigExchangeTransferResponse,
} from '@/api/contract';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { ErrorBanner } from '@/components/ui/error-banner';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

import { ApplyResultPanel, PlanResultPanel } from './YamlPanel';

type TransferPhase =
  | { phase: 'idle' }
  | { phase: 'planning' }
  | { phase: 'planned'; bundle: ConfigExchangeTransferResponse; plan: ConfigExchangePlanResponse }
  | { phase: 'applying'; bundle: ConfigExchangeTransferResponse; plan: ConfigExchangePlanResponse }
  | { phase: 'applied'; result: ConfigExchangeApplyResponse }
  | { phase: 'failed'; error: string };

const SECTION_LABELS: Record<string, string> = {
  flows: 'Flows',
  flow_attachments: 'Flow attachments',
  variables: 'Variables',
  notification_destinations: 'Notification destinations',
  schedules: 'Schedules',
  webhooks: 'Webhooks',
  flow_subscriptions: 'Notification subscriptions',
  devices: 'Devices',
  sites: 'Sites',
};

const REASON_LABELS: Record<ConfigExchangeTransferItem['reason'], string> = {
  selected: 'picked',
  required: 'used by a copied object',
  attached: 'belongs to a copied flow',
};

export function TransferPanel() {
  const organizations = useConfigExchangeTransferOrganizations();
  const [source, setSource] = useState('');
  const [target, setTarget] = useState('');
  const [picked, setPicked] = useState<string[]>([]);
  const [filter, setFilter] = useState('');
  const [includeAttached, setIncludeAttached] = useState(false);
  const [includeTargets, setIncludeTargets] = useState(false);
  const [state, setState] = useState<TransferPhase>({ phase: 'idle' });

  const flows = useConfigExchangeTransferFlows(source);
  const buildBundle = useBuildConfigExchangeTransferBundle();
  const dispatch = useDispatchConfigExchangeOperation();

  const visibleFlows = useMemo(() => {
    const needle = filter.trim().toLowerCase();
    const all = flows.data?.flows ?? [];
    return needle ? all.filter((flow) => flow.name.toLowerCase().includes(needle)) : all;
  }, [flows.data, filter]);

  const changeSource = (slug: string) => {
    setSource(slug);
    setPicked([]);
    setFilter('');
    if (slug === target) setTarget('');
  };

  const togglePicked = (name: string, checked: boolean) => {
    setPicked((prev) => (checked ? [...prev, name] : prev.filter((item) => item !== name)));
  };

  const handlePreview = async () => {
    setState({ phase: 'planning' });
    try {
      const bundle = await buildBundle.mutateAsync({
        source_organization: source,
        target_organization: target,
        flows: picked,
        include_attached: includeAttached,
        include_targets: includeTargets,
      });
      const response = await dispatch.mutateAsync({
        operation: 'plan',
        layout: 'single_yaml',
        transport: 'inline',
        scope: 'platform',
        yaml_content: bundle.yaml_content,
        confirm_destructive: false,
        include_file_catalog: false,
      });
      const plan = (await response.json()) as ConfigExchangePlanResponse;
      setState({ phase: 'planned', bundle, plan });
    } catch (err) {
      setState({ phase: 'failed', error: err instanceof Error ? err.message : 'Preview failed' });
    }
  };

  const handleApply = async (
    bundle: ConfigExchangeTransferResponse,
    plan: ConfigExchangePlanResponse,
  ) => {
    setState({ phase: 'applying', bundle, plan });
    try {
      const response = await dispatch.mutateAsync({
        operation: 'apply',
        layout: 'single_yaml',
        transport: 'inline',
        scope: 'platform',
        plan_id: plan.plan_id,
        content_sha256: plan.content_sha256,
        confirm_destructive: false,
        include_file_catalog: false,
      });
      const result = (await response.json()) as ConfigExchangeApplyResponse;
      setState({ phase: 'applied', result });
    } catch (err) {
      setState({ phase: 'failed', error: err instanceof Error ? err.message : 'Copy failed' });
    }
  };

  const handleReset = () => setState({ phase: 'idle' });

  const busy = state.phase === 'planning' || state.phase === 'applying';
  const showForm = state.phase === 'idle' || state.phase === 'planning' || state.phase === 'failed';
  const ready = Boolean(source && target && picked.length > 0);
  const organizationItems = organizations.data ?? [];

  return (
    <div className="space-y-4">
      <div className="rounded-md border border-accent/20 bg-accent/5 p-4 space-y-2">
        <h2 className="font-medium text-foreground">Copy flows to another organization</h2>
        <p className="text-sm text-muted-foreground">
          Copies the flows you pick, with their attachments, the flows they start, and the
          variables, notification destinations and devices they use. Objects with the same name in
          the target are updated; the preview shows what would change before anything is applied.
          Nothing is removed from the source.
        </p>
        <p className="text-sm text-muted-foreground">
          Secret values and Git links are not copied. Run history stays in the source.
        </p>
      </div>

      {organizations.error && (
        <ErrorBanner
          error={
            organizations.error instanceof Error
              ? organizations.error.message
              : 'Failed to load organizations'
          }
        />
      )}

      {showForm && (
        <>
          <div className="grid gap-4 sm:grid-cols-[1fr_auto_1fr] sm:items-end">
            <div className="space-y-2">
              <Label htmlFor="cx-transfer-source">Copy from</Label>
              <Select
                value={source}
                onValueChange={(value) => value && changeSource(value)}
                disabled={busy}
              >
                <SelectTrigger id="cx-transfer-source">
                  <SelectValue placeholder="Select organization" />
                </SelectTrigger>
                <SelectContent>
                  {organizationItems.map((org) => (
                    <SelectItem key={org.id} value={org.slug}>
                      {org.name} ({org.slug})
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <ArrowRight className="mb-2.5 hidden h-4 w-4 text-muted-foreground sm:block" />
            <div className="space-y-2">
              <Label htmlFor="cx-transfer-target">Copy to</Label>
              <Select
                value={target}
                onValueChange={(value) => value && setTarget(value)}
                disabled={busy}
              >
                <SelectTrigger id="cx-transfer-target">
                  <SelectValue placeholder="Select organization" />
                </SelectTrigger>
                <SelectContent>
                  {organizationItems
                    .filter((org) => org.slug !== source)
                    .map((org) => (
                      <SelectItem key={org.id} value={org.slug}>
                        {org.name} ({org.slug})
                      </SelectItem>
                    ))}
                </SelectContent>
              </Select>
            </div>
          </div>

          {source && (
            <div className="space-y-2">
              <div className="flex items-center justify-between gap-3">
                <Label htmlFor="cx-transfer-filter">
                  Flows to copy{picked.length > 0 ? ` (${picked.length} picked)` : ''}
                </Label>
                <Input
                  id="cx-transfer-filter"
                  value={filter}
                  onChange={(e) => setFilter(e.target.value)}
                  placeholder="Filter by name"
                  className="h-8 max-w-xs"
                  disabled={busy}
                />
              </div>
              {flows.isLoading && <p className="text-sm text-muted-foreground">Loading flows…</p>}
              {flows.error && (
                <ErrorBanner
                  error={
                    flows.error instanceof Error ? flows.error.message : 'Failed to load flows'
                  }
                />
              )}
              {flows.data && (flows.data.flows ?? []).length === 0 && (
                <p className="text-sm text-muted-foreground">This organization has no flows.</p>
              )}
              {visibleFlows.length > 0 && (
                <ul
                  className="max-h-72 space-y-1 overflow-y-auto rounded-md border border-border p-2"
                  aria-label="Flows to copy"
                >
                  {visibleFlows.map((flow) => {
                    const id = `cx-transfer-flow-${flow.name}`;
                    return (
                      <li key={flow.name} className="flex items-start gap-2 px-1 py-0.5">
                        <Checkbox
                          id={id}
                          checked={picked.includes(flow.name)}
                          onCheckedChange={(checked) => togglePicked(flow.name, checked === true)}
                          disabled={busy}
                          className="mt-0.5"
                        />
                        <Label htmlFor={id} className="font-normal leading-snug">
                          <span className="text-foreground">{flow.name}</span>
                          {flow.description && (
                            <span className="text-muted-foreground"> — {flow.description}</span>
                          )}
                        </Label>
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>
          )}

          <div className="space-y-2">
            <div className="flex items-start gap-2">
              <Checkbox
                id="cx-transfer-attached"
                checked={includeAttached}
                onCheckedChange={(checked) => setIncludeAttached(checked === true)}
                disabled={busy}
                className="mt-0.5"
              />
              <Label htmlFor="cx-transfer-attached" className="font-normal leading-snug">
                Also copy schedules, webhooks and notification subscriptions of these flows
                <span className="text-muted-foreground"> — schedules arrive turned off</span>
              </Label>
            </div>
            <div className="flex items-start gap-2">
              <Checkbox
                id="cx-transfer-targets"
                checked={includeTargets}
                onCheckedChange={(checked) => setIncludeTargets(checked === true)}
                disabled={busy}
                className="mt-0.5"
              />
              <Label htmlFor="cx-transfer-targets" className="font-normal leading-snug">
                Also replace devices the target already has
                <span className="text-muted-foreground">
                  {' '}
                  — devices these flows and schedules use are copied when the target lacks them
                </span>
              </Label>
            </div>
          </div>

          {state.phase === 'failed' && <ErrorBanner error={state.error} />}

          <div className="flex justify-end border-t border-border pt-3">
            <Button onClick={handlePreview} disabled={busy || !ready} className="gap-2">
              {state.phase === 'planning' ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : (
                <Eye className="h-4 w-4" />
              )}
              {state.phase === 'planning' ? 'Previewing…' : 'Preview Changes'}
            </Button>
          </div>
        </>
      )}

      {(state.phase === 'planned' || state.phase === 'applying') && (
        <>
          <BundleContents bundle={state.bundle} />
          <PlanResultPanel
            plan={state.plan}
            isApplying={state.phase === 'applying'}
            onApply={() => handleApply(state.bundle, state.plan)}
            onBack={handleReset}
            applyLabel="Copy"
          />
        </>
      )}

      {state.phase === 'applied' && (
        <ApplyResultPanel result={state.result} onBack={handleReset} backLabel="Copy more" />
      )}
    </div>
  );
}

function BundleContents({ bundle }: { bundle: ConfigExchangeTransferResponse }) {
  const sections = useMemo(() => {
    const grouped = new Map<string, ConfigExchangeTransferItem[]>();
    for (const item of bundle.items ?? []) {
      grouped.set(item.section, [...(grouped.get(item.section) ?? []), item]);
    }
    return [...grouped.entries()];
  }, [bundle.items]);
  const warnings = bundle.warnings ?? [];

  return (
    <div className="space-y-3 rounded-md border border-border p-4">
      <h3 className="font-medium text-foreground">
        From {bundle.source_organization} to {bundle.target_organization}
      </h3>
      <div className="grid gap-3 sm:grid-cols-2">
        {sections.map(([section, items]) => (
          <div key={section} className="space-y-1">
            <h4 className="text-sm font-medium text-muted-foreground">
              {SECTION_LABELS[section] ?? section}
            </h4>
            <ul className="space-y-0.5 text-xs">
              {items.map((item) => (
                <li key={item.name}>
                  <span className="font-medium text-foreground">{item.name}</span>
                  <span className="text-muted-foreground"> — {REASON_LABELS[item.reason]}</span>
                </li>
              ))}
            </ul>
          </div>
        ))}
      </div>
      {warnings.length > 0 && (
        <div className="space-y-1">
          <h4 className="text-sm font-medium text-warning">Check before you copy</h4>
          <ul className="list-disc space-y-0.5 pl-4 text-xs text-warning">
            {warnings.map((warning, index) => (
              <li key={index}>{warning}</li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
