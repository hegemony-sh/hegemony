// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * PauseNodeFields - the editor fields for a pause node.
 *
 * A pause holds the run until someone resumes it, or until its optional
 * timeout expires; the message shown here is what the person who finds the
 * paused run will read.
 */

import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { Button } from '@/components/ui/button';
import { BooleanSegmentedControl } from '@/components/ui/boolean-segmented-control';
import { getFlowNotificationDefaults } from '@/api/client';
import type { FlowGraphNodeData, PauseNodeData } from '../types';
import { NotificationTemplateFields } from './NotificationTemplateFields';
import { NodeIdOverrideField, NodeNameField, useAutoNodeIdState } from './shared';
import { FieldLabel, ReadOnlyBoolean, ReadOnlyText, useReadOnlyMode } from './readOnly';

// Pause node specific fields
export function PauseNodeFields({
  nodeId,
  data,
  allNodeIds,
  onUpdate,
  onRenameNode,
}: {
  nodeId: string;
  data: PauseNodeData;
  allNodeIds: string[];
  onUpdate: (nodeId: string, updates: Partial<FlowGraphNodeData>) => void;
  onRenameNode: (nodeId: string, newNodeId: string) => void;
}) {
  const [advancedExpanded, setAdvancedExpanded] = useState(false);
  const readOnly = useReadOnlyMode();
  // Pause notifications use the shared run-event templates (RUN_PAUSED); the
  // backend owns the defaults - fetch them for prefill/reset. A read-only panel
  // only reports whether this node overrides them, so it needs no fetch.
  const {
    data: nodeDefaults,
    isLoading: defaultsLoading,
    isError: defaultsError,
    refetch: refetchDefaults,
  } = useQuery({
    queryKey: ['flow-notification-defaults'],
    queryFn: getFlowNotificationDefaults,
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
    nodeType: 'pause',
    name: data.name,
    allNodeIds,
    onRenameNode,
  });

  const handleNameChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const nextName = e.target.value;
    onUpdate(nodeId, { name: nextName });
    autoRenameForName(nextName);
  };

  // Pause message is stored in params.message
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

  return (
    <>
      <NodeNameField id="pause-name" nodeId={nodeId} name={data.name} onChange={handleNameChange} />

      <p className="text-xs text-muted-foreground">
        The run pauses when it reaches this node and continues on the &quot;success&quot; outcome
        when a user resumes it.
      </p>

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
              <div className="flex items-center gap-2">
                <p className="text-xs text-destructive">
                  Failed to load default notification templates.
                </p>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => void refetchDefaults()}
                >
                  Retry
                </Button>
              </div>
            )}

            <NotificationTemplateFields
              idPrefix="pause-notification"
              defaultTitle={defaultTitleTemplate}
              defaultBody={defaultBodyTemplate}
              defaultsLoading={defaultsLoading}
              titleOverride={data.params?.notification_title_template as string | undefined}
              bodyOverride={data.params?.notification_body_template as string | undefined}
              pickerContext="notification_template"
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
        <FieldLabel htmlFor="pause-message">Message</FieldLabel>
        {readOnly ? (
          <ReadOnlyText value={message} multiline />
        ) : (
          <Textarea
            id="pause-message"
            value={message}
            onChange={handleMessageChange}
            placeholder="Why the run is paused and what to do before resuming..."
            className="min-h-15"
          />
        )}
        <p className="text-xs text-muted-foreground">
          Message recorded in the run timeline while paused
        </p>
      </div>

      {/* Timeout */}
      <div className="space-y-1.5">
        <FieldLabel htmlFor="pause-timeout">Timeout (seconds, optional)</FieldLabel>
        {readOnly ? (
          <p className="text-sm">
            {timeoutSeconds != null ? `${timeoutSeconds}s` : 'Wait indefinitely'}
          </p>
        ) : (
          <Input
            id="pause-timeout"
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
            placeholder="Wait indefinitely"
          />
        )}
        <p className="text-xs text-muted-foreground">
          Leave empty to wait indefinitely. If set, the step fails and routes to the
          &quot;failure&quot; outcome when nobody resumes in time
        </p>
      </div>

      {/* Pause Monitors */}
      <div className="space-y-1.5 pt-2">
        <div className="space-y-1">
          <FieldLabel className="font-normal">Pause monitors while paused</FieldLabel>
          <p className="text-xs text-muted-foreground">
            When enabled, running monitors will be paused while the run waits and resumed after the
            run continues.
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
            ariaLabel="Pause monitors while paused"
          />
        )}
      </div>
    </>
  );
}
