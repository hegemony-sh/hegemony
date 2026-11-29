// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * WaitWindowNodeFields - the editor fields for a wait-for-window node.
 *
 * The node holds the run until the maintenance window in one of the flow's
 * "Maintenance window" form fields opens. The person starting the run picks
 * the window; this panel only says which field holds it.
 */

import { useState } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { Textarea } from '@/components/ui/textarea';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { useInterfaceGraph } from '@/lib/queries';
import type { FlowGraphNodeData, WaitWindowNodeData } from '../types';
import { NodeIdOverrideField, NodeNameField, useAutoNodeIdState } from './shared';
import { FieldLabel, ReadOnlyText, useReadOnlyMode } from './readOnly';

const TIME_WINDOW_FIELD_TYPE = 'core.time_window';

export function WaitWindowNodeFields({
  nodeId,
  data,
  flowId,
  allNodeIds,
  onUpdate,
  onRenameNode,
}: {
  nodeId: string;
  data: WaitWindowNodeData;
  flowId?: string;
  allNodeIds: string[];
  onUpdate: (nodeId: string, updates: Partial<FlowGraphNodeData>) => void;
  onRenameNode: (nodeId: string, newNodeId: string) => void;
}) {
  const [advancedExpanded, setAdvancedExpanded] = useState(false);
  const readOnly = useReadOnlyMode();
  // The form's saved fields: a window field added in the form designer shows
  // up here once the form is saved.
  const { data: formData, isLoading: formLoading } = useInterfaceGraph(flowId);
  const windowFields = Object.entries(formData?.compiled_contract?.fields ?? {})
    .filter(([, field]) => field.type === TIME_WINDOW_FIELD_TYPE)
    .map(([fieldId, field]) => ({ value: fieldId, label: field.label || fieldId }));

  const {
    autoNodeIdPreview,
    nodeIdOverrideDraft,
    setNodeIdOverrideDraft,
    commitNodeIdOverride,
    resetNodeIdOverrideDraft,
    autoRenameForName,
  } = useAutoNodeIdState({
    nodeId,
    nodeType: 'wait_window',
    name: data.name,
    allNodeIds,
    onRenameNode,
  });

  const windowInput = (data.params?.window_input as string) || '';
  const message = (data.params?.message as string) || '';
  const selectedKnown = windowFields.some((f) => f.value === windowInput);

  const setParam = (key: string, value: string | undefined) => {
    const newParams: Record<string, unknown> = { ...data.params };
    if (value) {
      newParams[key] = value;
    } else {
      delete newParams[key];
    }
    onUpdate(nodeId, { params: Object.keys(newParams).length > 0 ? newParams : undefined });
  };

  const handleNameChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const nextName = e.target.value;
    onUpdate(nodeId, { name: nextName });
    autoRenameForName(nextName);
  };

  return (
    <>
      <NodeNameField
        id="wait-window-name"
        nodeId={nodeId}
        name={data.name}
        onChange={handleNameChange}
      />

      <p className="text-xs text-muted-foreground">
        The run waits here until its maintenance window opens, then continues on the
        &quot;success&quot; outcome. If the window has already ended, it takes the
        &quot;failure&quot; outcome instead. While it waits, the run does not count toward the
        flow&apos;s run limit.
      </p>

      <div className="space-y-1.5">
        <FieldLabel id="wait-window-input-label" htmlFor="wait-window-input">
          Maintenance window input
        </FieldLabel>
        {readOnly ? (
          <ReadOnlyText value={windowInput} mono />
        ) : (
          <Select value={windowInput} onValueChange={(value) => setParam('window_input', value)}>
            <SelectTrigger id="wait-window-input" aria-labelledby="wait-window-input-label">
              <SelectValue
                placeholder={formLoading ? 'Loading form fields...' : 'Choose a window field'}
              />
            </SelectTrigger>
            <SelectContent>
              {windowFields.map((field) => (
                <SelectItem key={field.value} value={field.value}>
                  {field.label}
                </SelectItem>
              ))}
              {windowInput && !selectedKnown && (
                <SelectItem value={windowInput}>{windowInput} (not in the form)</SelectItem>
              )}
            </SelectContent>
          </Select>
        )}
        {!readOnly && !formLoading && windowFields.length === 0 ? (
          <p className="text-xs text-warning">
            The flow&apos;s form has no Maintenance window field. Add one in the form designer and
            save the form, then choose it here.
          </p>
        ) : (
          <p className="text-xs text-muted-foreground">
            The person who starts the run picks the window in this form field.
          </p>
        )}
      </div>

      <div className="space-y-1.5">
        <FieldLabel htmlFor="wait-window-message">Message</FieldLabel>
        {readOnly ? (
          <ReadOnlyText value={message} multiline />
        ) : (
          <Textarea
            id="wait-window-message"
            value={message}
            onChange={(e) => setParam('message', e.target.value || undefined)}
            placeholder="What happens in the window, e.g. Change {{ inputs.change_ticket }}"
            className="min-h-15"
          />
        )}
        <p className="text-xs text-muted-foreground">
          Shown on the run page and in the Runs list while the run waits. Use{' '}
          <code className="font-mono">{'{{ inputs.<field> }}'}</code> for each run&apos;s own
          values, such as its change ticket from a text field in the form.
        </p>
      </div>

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
          </div>
        )}
      </div>
    </>
  );
}
