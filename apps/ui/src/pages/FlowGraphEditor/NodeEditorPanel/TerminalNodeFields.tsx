// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * TerminalNodeFields - the editor fields for a terminal node.
 *
 * A terminal ends the run and declares its outcome, which is what the run
 * list, notifications, and any parent flow all read.
 */

import { useId, useState } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { BooleanSegmentedControl } from '@/components/ui/boolean-segmented-control';
import type { FlowGraphNodeData, TerminalNodeData } from '../types';
import { NodeIdOverrideField, NodeNameField, useAutoNodeIdState } from './shared';
import { FieldLabel, useReadOnlyMode } from './readOnly';
import { Badge } from '@/components/ui/badge';

// Terminal node specific fields
export function TerminalNodeFields({
  nodeId,
  data,
  allNodeIds,
  onUpdate,
  onRenameNode,
}: {
  nodeId: string;
  data: TerminalNodeData;
  allNodeIds: string[];
  onUpdate: (nodeId: string, updates: Partial<FlowGraphNodeData>) => void;
  onRenameNode: (nodeId: string, newNodeId: string, updates?: Partial<FlowGraphNodeData>) => void;
}) {
  const [advancedExpanded, setAdvancedExpanded] = useState(false);
  const terminalStatusLabelId = useId();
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
    nodeType: 'terminal',
    name: data.name,
    allNodeIds,
    onRenameNode,
  });

  const handleNameChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const nextName = e.target.value;
    onUpdate(nodeId, { name: nextName });
    autoRenameForName(nextName);
  };

  const handleStatusChange = (isSuccess: boolean) => {
    const previousStatus = data.terminal_status || 'success';
    const nextStatus = isSuccess ? 'success' : 'failure';
    const defaultNames = { success: 'Success', failure: 'Failure' } as const;
    const shouldUpdateName = data.name === defaultNames[previousStatus];
    const nextName = shouldUpdateName ? defaultNames[nextStatus] : data.name;
    const updates = {
      terminal_status: nextStatus,
      ...(shouldUpdateName ? { name: nextName } : {}),
    };

    if (shouldUpdateName) {
      autoRenameForName(nextName, updates);
      return;
    }

    onUpdate(nodeId, updates);
  };

  return (
    <>
      <NodeNameField
        id="terminal-name"
        nodeId={nodeId}
        name={data.name}
        onChange={handleNameChange}
      />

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

      {/* Terminal Status */}
      <div className="space-y-1.5">
        <FieldLabel id={terminalStatusLabelId}>Status</FieldLabel>
        {readOnly ? (
          <div>
            <Badge
              variant={
                (data.terminal_status || 'success') === 'success' ? 'default' : 'destructive'
              }
            >
              {(data.terminal_status || 'success') === 'success' ? 'Success' : 'Failure'}
            </Badge>
          </div>
        ) : (
          <BooleanSegmentedControl
            value={(data.terminal_status || 'success') === 'success'}
            onValueChange={handleStatusChange}
            trueLabel="Success"
            falseLabel="Failure"
            ariaLabelledBy={terminalStatusLabelId}
          />
        )}
        <p className="text-xs text-muted-foreground">
          The run status when this terminal node is reached
        </p>
      </div>

      <div className="text-sm text-muted-foreground space-y-1.5 pt-2 border-t">
        <p>
          <strong>Terminal</strong> nodes end the flow execution with the specified status.
        </p>
        <p className="text-xs">
          Multiple branches can connect to a terminal node. The first branch to arrive will end the
          run, and all remaining in-flight steps will be cancelled.
        </p>
      </div>
    </>
  );
}
