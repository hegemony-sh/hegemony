// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Shared pieces for the node editor field components: the node summary
 * shape used by pickers, the name/node-id header every node type carries, and
 * the auto/managed node-id state + override field used by every editable node
 * type.
 */
import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import type { FlowGraphNodeData, FlowGraphNodeType } from '../types';
import { createAutoNodeIdForType, isLikelyAutoNodeIdForType } from '../nodeIds';
import { EmptyValue, FieldLabel, useReadOnlyMode } from './readOnly';

/**
 * Collapsible "Advanced Options" section shared by the node field editors
 * (previously copy-pasted per editor). Collapsed by default.
 */
export function AdvancedOptionsSection({ children }: { children: React.ReactNode }) {
  const [expanded, setExpanded] = useState(false);
  const contentId = useId();
  return (
    <div className="space-y-1.5 pt-2 border-t">
      <button
        type="button"
        className="flex items-center gap-1 text-sm font-medium w-full"
        onClick={() => setExpanded(!expanded)}
        aria-expanded={expanded}
        aria-controls={contentId}
      >
        {expanded ? <ChevronDown className="w-4 h-4" /> : <ChevronRight className="w-4 h-4" />}
        Advanced Options
      </button>
      {expanded && (
        <div id={contentId} className="space-y-3 pl-2">
          {children}
        </div>
      )}
    </div>
  );
}

// Node summary for dropdowns
export interface NodeSummary {
  id: string;
  name: string;
  type: string;
  handler?: string;
  params?: Record<string, unknown>;
  target_selectors?: Array<Record<string, unknown>>;
}

type AutoNodeIdNodeType =
  | 'step'
  | 'approval'
  | 'decision'
  | 'pause'
  | 'wait_window'
  | 'terminal'
  | 'fork'
  | 'join'
  | 'branch'
  | 'loop'
  | 'loop_end'
  | 'set_vars';

export function useAutoNodeIdState({
  nodeId,
  nodeType,
  name,
  allNodeIds,
  onRenameNode,
}: {
  nodeId: string;
  nodeType: AutoNodeIdNodeType;
  name: string;
  allNodeIds: string[];
  onRenameNode: (nodeId: string, newNodeId: string, updates?: Partial<FlowGraphNodeData>) => void;
}) {
  const isAutoNodeId = useMemo(
    () => isLikelyAutoNodeIdForType(nodeId, nodeType as FlowGraphNodeType, name),
    [name, nodeId, nodeType],
  );

  const autoNodeIdPreview = useMemo(
    () =>
      isAutoNodeId
        ? nodeId
        : createAutoNodeIdForType(nodeType as FlowGraphNodeType, name, allNodeIds, {
            excludeId: nodeId,
          }),
    [allNodeIds, isAutoNodeId, name, nodeId, nodeType],
  );

  const [nodeIdOverrideDraft, setNodeIdOverrideDraft] = useState('');

  useEffect(() => {
    setNodeIdOverrideDraft(isAutoNodeId ? '' : nodeId);
  }, [isAutoNodeId, nodeId]);

  const autoRenameForName = useCallback(
    (nextName: string, updates?: Partial<FlowGraphNodeData>): string => {
      if (!isAutoNodeId) {
        return nodeId;
      }

      const newNodeId = createAutoNodeIdForType(
        nodeType as FlowGraphNodeType,
        nextName,
        allNodeIds,
        {
          excludeId: nodeId,
        },
      );
      onRenameNode(nodeId, newNodeId, updates);
      return newNodeId;
    },
    [allNodeIds, isAutoNodeId, nodeId, nodeType, onRenameNode],
  );

  const commitNodeIdOverride = useCallback(() => {
    const trimmed = nodeIdOverrideDraft.trim();
    const nextNodeId =
      trimmed === ''
        ? autoNodeIdPreview
        : createAutoNodeIdForType(nodeType as FlowGraphNodeType, trimmed, allNodeIds, {
            excludeId: nodeId,
          });

    onRenameNode(nodeId, nextNodeId);
  }, [allNodeIds, autoNodeIdPreview, nodeId, nodeIdOverrideDraft, nodeType, onRenameNode]);

  const resetNodeIdOverrideDraft = useCallback(() => {
    setNodeIdOverrideDraft(isAutoNodeId ? '' : nodeId);
  }, [isAutoNodeId, nodeId]);

  return {
    autoNodeIdPreview,
    nodeIdOverrideDraft,
    setNodeIdOverrideDraft,
    commitNodeIdOverride,
    resetNodeIdOverrideDraft,
    autoRenameForName,
  };
}

/**
 * The name field every node type opens with, and the node id beside it.
 *
 * Read-only panels show the name as text: the id stays in the same place so a
 * reader moving between the flow editor and the flow detail page finds it where
 * they left it.
 */
export function NodeNameField({
  id,
  nodeId,
  name,
  required = false,
  onChange,
}: {
  id: string;
  nodeId: string;
  name: string;
  required?: boolean;
  onChange: (e: React.ChangeEvent<HTMLInputElement>) => void;
}) {
  const readOnly = useReadOnlyMode();

  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between gap-3">
        <FieldLabel htmlFor={id}>
          Name {required && !readOnly && <span className="text-destructive">*</span>}
        </FieldLabel>
        <span className="text-xs text-muted-foreground">
          Node ID: <span className="font-mono text-foreground">{nodeId}</span>
        </span>
      </div>
      {readOnly ? (
        <p className="text-sm">{name || <EmptyValue />}</p>
      ) : (
        <Input id={id} value={name} onChange={onChange} placeholder="Node name" />
      )}
    </div>
  );
}

/**
 * The node's id, when the author wants one that is not derived from the name.
 *
 * Edit-only: a read-only panel has nothing to override, and shows the id
 * beside the name instead.
 */
export function NodeIdOverrideField({
  nodeIdOverrideDraft,
  setNodeIdOverrideDraft,
  autoNodeIdPreview,
  commitNodeIdOverride,
  resetNodeIdOverrideDraft,
}: {
  nodeIdOverrideDraft: string;
  setNodeIdOverrideDraft: (value: string) => void;
  autoNodeIdPreview: string;
  commitNodeIdOverride: () => void;
  resetNodeIdOverrideDraft: () => void;
}) {
  const suppressNextBlurCommitRef = useRef(false);
  const readOnly = useReadOnlyMode();

  // Nothing to override on a read-only panel, and the id already sits next to
  // the name above.
  if (readOnly) {
    return null;
  }

  return (
    <div className="space-y-1.5">
      <div className="space-y-0.5">
        <Label htmlFor="node-id-override">Node ID override</Label>
        <p className="text-xs text-muted-foreground">
          Leave empty to auto-generate from the node name. References to this node are renamed
          automatically.
        </p>
      </div>
      <Input
        id="node-id-override"
        value={nodeIdOverrideDraft}
        placeholder={autoNodeIdPreview}
        onChange={(e) => setNodeIdOverrideDraft(e.target.value)}
        onBlur={() => {
          if (suppressNextBlurCommitRef.current) {
            suppressNextBlurCommitRef.current = false;
            return;
          }
          commitNodeIdOverride();
        }}
        onKeyDown={(e) => {
          if (e.key === 'Enter') {
            e.preventDefault();
            suppressNextBlurCommitRef.current = true;
            commitNodeIdOverride();
            e.currentTarget.blur();
          }
          if (e.key === 'Escape') {
            e.preventDefault();
            suppressNextBlurCommitRef.current = true;
            resetNodeIdOverrideDraft();
            e.currentTarget.blur();
          }
        }}
      />
    </div>
  );
}
