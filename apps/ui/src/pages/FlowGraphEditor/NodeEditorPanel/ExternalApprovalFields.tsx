// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ExternalApprovalFields - who decides an approval or decision node: people
 * in Hegemony, or an external system such as Jira.
 *
 * The choice is the node's `params.external` ({provider, config,
 * poll_interval_seconds}). The provider's settings are rendered from its
 * config schema with the same fields a step's settings use, so the Jira
 * provider's form reads like the `jira.*` steps' forms. A decision node offers
 * only providers that can answer with one of its options.
 */

import { useCallback, useMemo, useRef, useState } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { Input } from '@/components/ui/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import type { ApprovalProviderResponse } from '@/api/contract';
import { useApprovalProviders } from '@/lib/queries';
import { GraphSchemaField } from '../GraphSchemaField';
import { fieldSchemasFromConfigSchema } from '../handlerTypes';
import type { StepNodeData } from '../types';
import { FieldLabel, ReadOnlyText, useReadOnlyMode } from './readOnly';

/** The Select value for "people in Hegemony decide" (no provider). */
const PEOPLE = '__people__';

export interface ExternalApprovalSetting {
  provider: string;
  config?: Record<string, unknown>;
  poll_interval_seconds?: number;
}

/** The node's external setting, or null when people decide it. */
export function readExternalSetting(
  params: Record<string, unknown> | undefined,
): ExternalApprovalSetting | null {
  const external = params?.external;
  if (!external || typeof external !== 'object' || Array.isArray(external)) return null;
  const provider = (external as { provider?: unknown }).provider;
  if (typeof provider !== 'string' || !provider) return null;
  return external as ExternalApprovalSetting;
}

/** Providers a node may use: a decision node needs one that answers with options. */
export function providersForNode(
  providers: ApprovalProviderResponse[],
  isDecision: boolean,
): ApprovalProviderResponse[] {
  return isDecision ? providers.filter((p) => p.supports_options) : providers;
}

export function ExternalApprovalFields({
  params,
  isDecision,
  flowId,
  nodeId,
  definitionOverride,
  onParamsChange,
}: {
  params: Record<string, unknown> | undefined;
  isDecision: boolean;
  /** Variable picker context, as the step editor passes it. */
  flowId?: string;
  nodeId?: string;
  definitionOverride?: Record<string, unknown>;
  /** Writes the node's whole params (undefined when empty). */
  onParamsChange: (params: Record<string, unknown> | undefined) => void;
}) {
  const readOnly = useReadOnlyMode();
  const gateNoun = isDecision ? 'decision node' : 'approval';
  const { data: providers, isLoading, isError } = useApprovalProviders();
  const [advancedExpanded, setAdvancedExpanded] = useState(false);
  const setting = readExternalSetting(params);
  const usable = providersForNode(providers ?? [], isDecision);
  const provider = setting ? providers?.find((p) => p.id === setting.provider) : undefined;
  const providerUsable = !!provider && usable.includes(provider);

  // Several fields can change before the parent re-renders (one choice may
  // set two keys); each write starts from the latest params, not this render's.
  const latestParams = useRef(params);
  latestParams.current = params;

  const writeExternal = useCallback(
    (next: ExternalApprovalSetting | null) => {
      const newParams: Record<string, unknown> = { ...latestParams.current };
      if (next) newParams.external = next;
      else delete newParams.external;
      latestParams.current = newParams;
      onParamsChange(Object.keys(newParams).length > 0 ? newParams : undefined);
    },
    [onParamsChange],
  );

  const writeConfig = useCallback(
    (patch: Record<string, unknown>) => {
      const current = readExternalSetting(latestParams.current);
      if (!current) return;
      const config: Record<string, unknown> = { ...current.config, ...patch };
      for (const [key, value] of Object.entries(patch)) {
        if (value === undefined || value === null || value === '') delete config[key];
      }
      writeExternal({ ...current, config });
    },
    [writeExternal],
  );

  const fields = useMemo(
    () => (provider ? fieldSchemasFromConfigSchema(provider.config_schema) : []),
    [provider],
  );
  const mainFields = fields.filter((f) => !f.advanced);
  const advancedFields = fields.filter((f) => f.advanced);

  // GraphSchemaField reads a step node's params bag; the provider config is one.
  const configNode = useMemo(
    () => ({ type: 'step', name: '', params: setting?.config ?? {} }) as StepNodeData,
    [setting?.config],
  );

  const handleProviderChange = (value: string) => {
    if (value === PEOPLE) {
      writeExternal(null);
    } else if (value !== setting?.provider) {
      // Another provider's settings mean nothing to this one: start empty.
      writeExternal({ provider: value, config: {} });
    }
  };

  const handlePollChange = (raw: string) => {
    const current = readExternalSetting(latestParams.current);
    if (!current) return;
    const parsed = raw === '' ? undefined : Number(raw);
    const next: ExternalApprovalSetting = { ...current };
    if (parsed !== undefined && Number.isInteger(parsed) && parsed > 0) {
      next.poll_interval_seconds = parsed;
    } else {
      delete next.poll_interval_seconds;
    }
    writeExternal(next);
  };

  const renderFields = (list: typeof fields) =>
    list.map((field) => (
      <GraphSchemaField
        key={field.key}
        field={field}
        data={configNode}
        bag="params"
        onChange={(key, value) => writeConfig({ [key]: value })}
        onPatch={writeConfig}
        allFields={fields}
        flowId={flowId}
        nodeId={nodeId}
        definitionOverride={definitionOverride}
      />
    ));

  const providerLabel = (id: string) => providers?.find((p) => p.id === id)?.title ?? id;
  const pollInterval = setting?.poll_interval_seconds;
  const minPoll = provider?.min_poll_interval_seconds;
  const pollTooLow = pollInterval !== undefined && minPoll !== undefined && pollInterval < minPoll;

  return (
    <div className="space-y-3 pt-2 border-t" data-testid="external-approval-fields">
      <div className="space-y-1.5">
        <FieldLabel htmlFor="approval-decided-by">Decided by</FieldLabel>
        {readOnly ? (
          <ReadOnlyText value={setting ? providerLabel(setting.provider) : 'People in Hegemony'} />
        ) : (
          <Select value={setting?.provider ?? PEOPLE} onValueChange={handleProviderChange}>
            <SelectTrigger id="approval-decided-by" aria-label="Decided by">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={PEOPLE}>People in Hegemony</SelectItem>
              {usable.map((p) => (
                <SelectItem key={p.id} value={p.id}>
                  {p.title}
                </SelectItem>
              ))}
              {setting && !providerUsable && (
                <SelectItem value={setting.provider}>{setting.provider}</SelectItem>
              )}
            </SelectContent>
          </Select>
        )}
        {isLoading && <p className="text-xs text-muted-foreground">Loading providers...</p>}
        {isError && (
          <p className="text-xs text-destructive">
            Failed to load the approval providers. Reload the page to retry.
          </p>
        )}
        {!isLoading && !isError && !readOnly && usable.length === 0 && !setting && (
          <p className="text-xs text-muted-foreground">
            No approval provider is installed
            {isDecision ? ' that can answer a decision node' : ''}, so people in Hegemony decide.
          </p>
        )}
        {setting && providers && !provider && (
          <p className="text-xs text-destructive">
            No installed provider has the id &quot;{setting.provider}&quot;. The flow cannot be
            committed until it is changed.
          </p>
        )}
        {setting && provider && !providerUsable && (
          <p className="text-xs text-destructive">
            {provider.title} cannot answer a decision node: it decides only approve or reject.
          </p>
        )}
        <p className="text-xs text-muted-foreground">
          {setting
            ? `${providerLabel(setting.provider)} decides this ${gateNoun}: Hegemony checks it and continues the run when it is decided there. Only an admin can override it in Hegemony.`
            : `People with an approver or admin role decide this ${gateNoun} in Hegemony.`}
        </p>
      </div>

      {provider && (
        <>
          {provider.description && (
            <p className="text-xs text-muted-foreground">{provider.description}</p>
          )}
          {renderFields(mainFields)}

          <div className="space-y-1.5">
            <FieldLabel htmlFor="approval-poll-interval">
              Check every (seconds, optional)
            </FieldLabel>
            {readOnly ? (
              <ReadOnlyText
                value={`${pollInterval ?? provider.default_poll_interval_seconds}s${
                  pollInterval === undefined ? ' (default)' : ''
                }`}
              />
            ) : (
              <Input
                id="approval-poll-interval"
                type="number"
                min={provider.min_poll_interval_seconds}
                step={1}
                value={pollInterval ?? ''}
                onChange={(e) => handlePollChange(e.target.value)}
                placeholder={`${provider.default_poll_interval_seconds} (default)`}
              />
            )}
            {pollTooLow ? (
              <p className="text-xs text-destructive">
                {provider.title} is checked at most every {provider.min_poll_interval_seconds}{' '}
                seconds.
              </p>
            ) : (
              <p className="text-xs text-muted-foreground">
                At least {provider.min_poll_interval_seconds} seconds. Empty uses{' '}
                {provider.default_poll_interval_seconds}.
              </p>
            )}
          </div>

          {advancedFields.length > 0 && (
            <div className="space-y-1.5">
              <button
                type="button"
                className="flex items-center gap-1 text-sm font-medium w-full"
                onClick={() => setAdvancedExpanded(!advancedExpanded)}
                aria-expanded={advancedExpanded}
              >
                {advancedExpanded ? (
                  <ChevronDown className="w-4 h-4" />
                ) : (
                  <ChevronRight className="w-4 h-4" />
                )}
                {provider.title} connection options
              </button>
              {advancedExpanded && (
                <div className="space-y-3 pl-2">{renderFields(advancedFields)}</div>
              )}
            </div>
          )}
        </>
      )}
    </div>
  );
}
