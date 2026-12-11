// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ApprovalNodeFields - the editor fields for an approval or decision node.
 *
 * Who may approve, what they are told, and what happens if nobody answers in
 * time - the expiry path is a real outcome edge, not an error. A decision
 * node is the same human gate with named options instead of approve/reject,
 * so it shares these fields and adds its option list. Either can instead be
 * decided by an external system (see ExternalApprovalFields).
 */

import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { BooleanSegmentedControl } from '@/components/ui/boolean-segmented-control';
import { getApprovalNodeDefaults } from '@/api/client';
import type { FlowGraphNodeData, ApprovalNodeData, DecisionNodeData } from '../types';
import { NotificationTemplateFields } from './NotificationTemplateFields';
import { DecisionOptionsField } from './DecisionOptionsField';
import { ExternalApprovalFields } from './ExternalApprovalFields';
import { NodeIdOverrideField, NodeNameField, useAutoNodeIdState } from './shared';
import { FieldLabel, ReadOnlyBoolean, ReadOnlyText, useReadOnlyMode } from './readOnly';

// Approval and decision node fields
export function ApprovalNodeFields({
  nodeId,
  data,
  allNodeIds,
  onUpdate,
  onRenameNode,
  flowId,
  definitionOverride,
}: {
  nodeId: string;
  data: ApprovalNodeData | DecisionNodeData;
  allNodeIds: string[];
  onUpdate: (nodeId: string, updates: Partial<FlowGraphNodeData>) => void;
  onRenameNode: (nodeId: string, newNodeId: string) => void;
  /** For the provider fields' variable picker (flow inputs, earlier steps' outputs). */
  flowId?: string;
  /** In-memory flow definition, so unsaved steps' outputs are offered. Memoized. */
  definitionOverride?: Record<string, unknown>;
}) {
  const [advancedExpanded, setAdvancedExpanded] = useState(false);
  const readOnly = useReadOnlyMode();
  const isDecision = data.type === 'decision';
  const gateNoun = isDecision ? 'decision' : 'approval';
  // Notification template defaults are owned by the backend (single source of
  // truth shared with the worker renderer); fetch them for prefill/reset. A
  // read-only panel only reports whether this node overrides them.
  const {
    data: nodeDefaults,
    isLoading: defaultsLoading,
    isError: defaultsError,
  } = useQuery({
    queryKey: ['approval-node-defaults'],
    queryFn: getApprovalNodeDefaults,
    staleTime: Number.POSITIVE_INFINITY,
    enabled: !readOnly,
  });
  const defaultTitleTemplate = nodeDefaults?.notification_templates.title ?? '';
  const defaultBodyTemplate = nodeDefaults?.notification_templates.body ?? '';
  const {
    autoNodeIdPreview,
    nodeIdOverrideDraft,
    setNodeIdOverrideDraft,
    commitNodeIdOverride,
    resetNodeIdOverrideDraft,
    autoRenameForName,
  } = useAutoNodeIdState({
    nodeId,
    nodeType: data.type,
    name: data.name,
    allNodeIds,
    onRenameNode,
  });

  const handleNameChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const nextName = e.target.value;
    onUpdate(nodeId, { name: nextName });
    autoRenameForName(nextName);
  };

  // Approval message is stored in params.message
  const message = (data.params?.message as string) || '';
  // Pause monitors setting in params - defaults to false
  const pauseMonitors = data.params?.pause_monitors === true;
  const timeoutSeconds = data.params?.timeout_seconds as number | undefined;

  const handleMessageChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    const newParams: Record<string, unknown> = {
      ...data.params,
      message: e.target.value || undefined,
    };
    // Clean up empty message
    if (!newParams.message) delete newParams.message;
    onUpdate(nodeId, { params: Object.keys(newParams).length > 0 ? newParams : undefined });
  };

  const handlePauseMonitorsChange = (checked: boolean) => {
    // Only store if true (false is default) - filter out undefined values
    const newParams: Record<string, unknown> = { ...data.params };
    if (checked) {
      newParams.pause_monitors = true;
    } else {
      delete newParams.pause_monitors;
    }
    onUpdate(nodeId, { params: Object.keys(newParams).length > 0 ? newParams : undefined });
  };

  const handleTemplateParamChange = (
    key: 'notification_title_template' | 'notification_body_template',
    value: string,
    defaultValue: string,
  ) => {
    const newParams: Record<string, unknown> = { ...data.params };
    if (!value || value === defaultValue) {
      delete newParams[key];
    } else {
      newParams[key] = value;
    }
    onUpdate(nodeId, { params: Object.keys(newParams).length > 0 ? newParams : undefined });
  };

  return (
    <>
      <NodeNameField
        id={`${gateNoun}-name`}
        nodeId={nodeId}
        name={data.name}
        onChange={handleNameChange}
      />

      {data.type === 'decision' && (
        <DecisionOptionsField
          options={data.options ?? []}
          onChange={(options) => onUpdate(nodeId, { options })}
        />
      )}

      <ExternalApprovalFields
        params={data.params}
        isDecision={isDecision}
        flowId={flowId}
        nodeId={nodeId}
        definitionOverride={definitionOverride}
        config={data.config}
        onChange={(updates) => onUpdate(nodeId, updates)}
      />

      <div className="space-y-1.5 pt-2 border-t">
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
          Advanced Options
        </button>

        {advancedExpanded && (
          <div className="space-y-3 pl-2">
            <NodeIdOverrideField
              nodeIdOverrideDraft={nodeIdOverrideDraft}
              setNodeIdOverrideDraft={setNodeIdOverrideDraft}
              autoNodeIdPreview={autoNodeIdPreview}
              commitNodeIdOverride={commitNodeIdOverride}
              resetNodeIdOverrideDraft={resetNodeIdOverrideDraft}
            />

            {!readOnly && defaultsError && (
              <p className="text-xs text-destructive">
                Failed to load default notification templates. Please retry.
              </p>
            )}

            <NotificationTemplateFields
              idPrefix="approval-notification"
              defaultTitle={defaultTitleTemplate}
              defaultBody={defaultBodyTemplate}
              defaultsLoading={defaultsLoading || defaultsError}
              titleOverride={data.params?.notification_title_template as string | undefined}
              bodyOverride={data.params?.notification_body_template as string | undefined}
              pickerContext="approval_template"
              bodyRows={18}
              onChange={(field, value) =>
                handleTemplateParamChange(
                  field === 'title' ? 'notification_title_template' : 'notification_body_template',
                  value,
                  field === 'title' ? defaultTitleTemplate : defaultBodyTemplate,
                )
              }
            />
          </div>
        )}
      </div>

      {/* Message / Description */}
      <div className="space-y-1.5">
        <FieldLabel htmlFor="message">Message</FieldLabel>
        {readOnly ? (
          <ReadOnlyText value={message} multiline />
        ) : (
          <Textarea
            id="message"
            value={message}
            onChange={handleMessageChange}
            placeholder={
              isDecision
                ? 'Decision request message shown to the people deciding...'
                : 'Approval request message shown to approvers...'
            }
            className="min-h-15"
          />
        )}
        <p className="text-xs text-muted-foreground">Message displayed in the {gateNoun} request</p>
      </div>

      {/* Timeout */}
      <div className="space-y-1.5">
        <FieldLabel htmlFor="timeout">Timeout (seconds, optional)</FieldLabel>
        {readOnly ? (
          <p className="text-sm">{timeoutSeconds != null ? `${timeoutSeconds}s` : 'No timeout'}</p>
        ) : (
          <Input
            id="timeout"
            type="number"
            min={1}
            step={1}
            value={timeoutSeconds ?? ''}
            onChange={(e) => {
              const parsed = e.target.value === '' ? undefined : e.target.valueAsNumber;
              let timeout: number | undefined;
              if (parsed !== undefined && Number.isInteger(parsed) && parsed > 0) {
                timeout = parsed;
              }
              const newParams: Record<string, unknown> = { ...data.params };
              if (timeout === undefined) {
                delete newParams.timeout_seconds;
              } else {
                newParams.timeout_seconds = timeout;
              }
              onUpdate(nodeId, {
                params: Object.keys(newParams).length > 0 ? newParams : undefined,
              });
            }}
            placeholder="No timeout"
          />
        )}
        <p className="text-xs text-muted-foreground">
          Leave empty for no timeout. If set, the {gateNoun} expires and routes to
          &quot;expired&quot; outcome
        </p>
      </div>

      {/* Pause Monitors */}
      <div className="space-y-1.5 pt-2">
        <div className="space-y-1">
          <FieldLabel className="font-normal">Pause monitors during {gateNoun}</FieldLabel>
          <p className="text-xs text-muted-foreground">
            When enabled, running monitors will be paused while waiting for the {gateNoun} and
            resumed after it is decided.
          </p>
        </div>
        {readOnly ? (
          <ReadOnlyBoolean value={pauseMonitors} />
        ) : (
          <BooleanSegmentedControl
            value={pauseMonitors}
            onValueChange={handlePauseMonitorsChange}
            trueLabel="Yes"
            falseLabel="No"
            ariaLabel={`Pause monitors during ${gateNoun}`}
          />
        )}
      </div>
    </>
  );
}
