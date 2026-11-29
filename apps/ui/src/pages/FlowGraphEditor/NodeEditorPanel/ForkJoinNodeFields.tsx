// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ForkNodeFields and JoinNodeFields - the editor fields for parallel branches.
 *
 * A fork and its join are configured separately but only make sense together:
 * the join decides how many branches must arrive, what to do when one fails,
 * and whether the rest are cancelled.
 */

import { useState } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import type { FlowGraphNodeData, ForkNodeData, JoinNodeData } from '../types';
import { NodeIdOverrideField, NodeNameField, useAutoNodeIdState } from './shared';
import { FieldLabel, ReadOnlySelectValue, useReadOnlyMode } from './readOnly';

// Join options, labelled once so the editor's dropdown and the read-only badge
// cannot disagree about what a stored value means.
const JOIN_MODE_LABELS = [
  { value: 'all', label: 'All Branches (AND)' },
  { value: 'any', label: 'Any Branch (OR)' },
] as const;

const JOIN_FAILURE_POLICY_LABELS = [
  { value: 'propagate', label: 'Propagate Failure' },
  { value: 'fail_fast', label: 'Fail Immediately' },
  { value: 'ignore_failures', label: 'Ignore Failures' },
] as const;

const JOIN_CANCEL_POLICY_LABELS = [
  { value: 'cancel_others', label: 'Cancel Remaining' },
  { value: 'wait', label: 'Let Finish' },
] as const;

// Fork node specific fields
export function ForkNodeFields({
  nodeId,
  data,
  allNodeIds,
  onUpdate,
  onRenameNode,
}: {
  nodeId: string;
  data: ForkNodeData;
  allNodeIds: string[];
  onUpdate: (nodeId: string, updates: Partial<FlowGraphNodeData>) => void;
  onRenameNode: (nodeId: string, newNodeId: string) => void;
}) {
  const [advancedExpanded, setAdvancedExpanded] = useState(false);
  const readOnly = useReadOnlyMode();
  const {
    autoNodeIdPreview,
    nodeIdOverrideDraft,
    setNodeIdOverrideDraft,
    commitNodeIdOverride,
    resetNodeIdOverrideDraft,
    autoRenameForName,
  } = useAutoNodeIdState({
    nodeId,
    nodeType: 'fork',
    name: data.name,
    allNodeIds,
    onRenameNode,
  });

  const handleNameChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const nextName = e.target.value;
    onUpdate(nodeId, { name: nextName });
    autoRenameForName(nextName);
  };

  return (
    <>
      <NodeNameField id="fork-name" nodeId={nodeId} name={data.name} onChange={handleNameChange} />

      {!readOnly && (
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
      )}

      <div className="text-sm text-muted-foreground space-y-1.5">
        <p>
          A <strong>Fork</strong> node splits execution into parallel branches.
        </p>
        <p>Connect the fork output to multiple step nodes to run them in parallel.</p>
        <p className="text-xs">
          Tip: Use a Join node to wait for the parallel branches to complete.
        </p>
      </div>
    </>
  );
}

// Join node specific fields
export function JoinNodeFields({
  nodeId,
  data,
  allNodeIds,
  onUpdate,
  onRenameNode,
}: {
  nodeId: string;
  data: JoinNodeData;
  allNodeIds: string[];
  onUpdate: (nodeId: string, updates: Partial<FlowGraphNodeData>) => void;
  onRenameNode: (nodeId: string, newNodeId: string) => void;
}) {
  const [advancedExpanded, setAdvancedExpanded] = useState(false);
  const readOnly = useReadOnlyMode();
  const {
    autoNodeIdPreview,
    nodeIdOverrideDraft,
    setNodeIdOverrideDraft,
    commitNodeIdOverride,
    resetNodeIdOverrideDraft,
    autoRenameForName,
  } = useAutoNodeIdState({
    nodeId,
    nodeType: 'join',
    name: data.name,
    allNodeIds,
    onRenameNode,
  });

  const handleNameChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const nextName = e.target.value;
    onUpdate(nodeId, { name: nextName });
    autoRenameForName(nextName);
  };

  return (
    <>
      <NodeNameField id="join-name" nodeId={nodeId} name={data.name} onChange={handleNameChange} />

      {!readOnly && (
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
      )}

      {/* Join Mode - Primary setting */}
      <div className="space-y-1.5">
        <FieldLabel id="join-mode-label" htmlFor="join-mode">
          Join Mode
        </FieldLabel>
        {readOnly ? (
          <ReadOnlySelectValue value={data.join_mode || 'all'} options={JOIN_MODE_LABELS} />
        ) : (
          <Select
            value={data.join_mode || 'all'}
            onValueChange={(value) => onUpdate(nodeId, { join_mode: value })}
          >
            <SelectTrigger id="join-mode" aria-labelledby="join-mode-label">
              <SelectValue placeholder="Select mode" />
            </SelectTrigger>
            <SelectContent>
              {JOIN_MODE_LABELS.map((option) => (
                <SelectItem key={option.value} value={option.value}>
                  {option.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
        <p className="text-xs text-muted-foreground">
          {data.join_mode === 'any'
            ? '⚡ Fast path: Continues as soon as ONE branch succeeds'
            : '🔒 Safe path: Waits for ALL branches to complete before continuing'}
        </p>
      </div>

      {/* Failure Policy */}
      <div className="space-y-1.5">
        <FieldLabel id="failure-policy-label" htmlFor="failure-policy">
          When a Branch Fails
        </FieldLabel>
        {readOnly ? (
          <ReadOnlySelectValue
            value={data.failure_policy || 'propagate'}
            options={JOIN_FAILURE_POLICY_LABELS}
          />
        ) : (
          <Select
            value={data.failure_policy || 'propagate'}
            onValueChange={(value) => onUpdate(nodeId, { failure_policy: value })}
          >
            <SelectTrigger id="failure-policy" aria-labelledby="failure-policy-label">
              <SelectValue placeholder="Select policy" />
            </SelectTrigger>
            <SelectContent>
              {JOIN_FAILURE_POLICY_LABELS.map((option) => (
                <SelectItem key={option.value} value={option.value}>
                  {option.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
        <p className="text-xs text-muted-foreground">
          {data.failure_policy === 'fail_fast'
            ? '🛑 Stop immediately when any branch fails'
            : data.failure_policy === 'ignore_failures'
              ? '✓ Continue even if branches fail (success if any succeed)'
              : '⏳ Wait for all branches, then fail if any failed'}
        </p>
      </div>

      {/* Cancel Policy - only relevant for 'any' mode */}
      <div className="space-y-1.5">
        <FieldLabel id="cancel-policy-label" htmlFor="cancel-policy">
          After Join Completes
        </FieldLabel>
        {readOnly ? (
          <ReadOnlySelectValue
            value={data.cancel_policy || 'wait'}
            options={JOIN_CANCEL_POLICY_LABELS}
          />
        ) : (
          <Select
            value={data.cancel_policy || 'wait'}
            onValueChange={(value) => onUpdate(nodeId, { cancel_policy: value })}
          >
            <SelectTrigger id="cancel-policy" aria-labelledby="cancel-policy-label">
              <SelectValue placeholder="Select policy" />
            </SelectTrigger>
            <SelectContent>
              {JOIN_CANCEL_POLICY_LABELS.map((option) => (
                <SelectItem key={option.value} value={option.value}>
                  {option.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
        <p className="text-xs text-muted-foreground">
          {data.cancel_policy === 'cancel_others'
            ? '🚫 Cancel still-running branches once join condition is met'
            : '⏳ Let remaining branches complete in background'}
        </p>
      </div>

      <div className="text-sm text-muted-foreground mt-2 pt-2 border-t">
        <p>
          A <strong>Join</strong> node waits for parallel branches to complete.
        </p>
        <p className="text-xs mt-1">Branch count is auto-detected from incoming edges.</p>
      </div>
    </>
  );
}
