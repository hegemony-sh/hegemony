// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Node Editor Panel - Right-side panel for a node's properties.
 *
 * Edits step nodes using handler schemas. With `readOnly` set it renders the
 * same sections with static values instead of controls, which is what the flow
 * detail page, the run graph and a git-readonly flow show - one panel, so the
 * read-only screens cannot fall behind the editor.
 */
import { useCallback, useMemo } from 'react';
import { X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import type { FlowGraphNodeData, GroupNodeData, TargetRoleHint, ExecutionAffinity } from '../types';
import { ResizableSidePanel } from '../ResizableSidePanel';
import { EmptyValue, ReadOnlyModeProvider } from './readOnly';
import { ApprovalNodeFields } from './ApprovalNodeFields';
import { BranchNodeFields } from './BranchNodeFields';
import { LoopNodeFields } from './LoopNodeFields';
import { SetVarsNodeFields } from './SetVarsNodeFields';
import { PauseNodeFields } from './PauseNodeFields';
import { WaitWindowNodeFields } from './WaitWindowNodeFields';
import { ForkNodeFields, JoinNodeFields } from './ForkJoinNodeFields';
import { StepNodeFields } from './StepNodeFields';
import { TerminalNodeFields } from './TerminalNodeFields';
import { AnnotationNodeFields } from './AnnotationNodeFields';
import type { NodeSummary } from './shared';

export interface NodeEditorPanelBodyProps {
  nodeId: string;
  nodeData: FlowGraphNodeData;
  allNodes: NodeSummary[];
  flowId?: string;
  flowExecutionAffinity: ExecutionAffinity;
  flowStepTimeoutSeconds?: number;
  flowTargetRoles: TargetRoleHint[];
  /** In-memory flow definition for picker overrides (unsaved graph). Caller must memoize. */
  definitionOverride?: Record<string, unknown>;
  /** The node as last saved, so the step panel can mark fields edited since then. */
  savedNodeData?: FlowGraphNodeData;
  /** View the node without any way to change it. Callbacks are then optional. */
  readOnly?: boolean;
  onUpdate?: (nodeId: string, updates: Partial<FlowGraphNodeData>) => void;
  onRenameNode?: (nodeId: string, newNodeId: string, updates?: Partial<FlowGraphNodeData>) => void;
}

interface NodeEditorPanelProps extends NodeEditorPanelBodyProps {
  onClose: () => void;
  onDelete?: (nodeId: string) => void;
  /** Panel width is remembered per surface; the run graph keeps its own. */
  widthStorageKey?: string;
}

const noopUpdate = () => {};

/**
 * The panel's fields without its side-panel chrome.
 *
 * The run detail page embeds this in a tab beside the step's execution info,
 * so the same fields describe the step in both places.
 */
export function NodeEditorPanelBody({
  nodeId,
  nodeData,
  allNodes,
  flowId,
  flowExecutionAffinity,
  flowStepTimeoutSeconds,
  flowTargetRoles,
  definitionOverride,
  savedNodeData,
  readOnly = false,
  onUpdate = noopUpdate,
  onRenameNode = noopUpdate,
}: NodeEditorPanelBodyProps) {
  const allNodeIds = useMemo(() => {
    const ids = allNodes.map((node) => node.id);
    return ids.includes(nodeId) ? ids : [nodeId, ...ids];
  }, [allNodes, nodeId]);

  const handleNameChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      onUpdate(nodeId, { name: e.target.value });
    },
    [nodeId, onUpdate],
  );

  // Get other step nodes for handler field selectors (exclude current node)
  const stepNodes = allNodes.filter((n) => n.id !== nodeId && n.type === 'step');

  // Render different fields based on node type
  const renderNodeFields = () => {
    switch (nodeData.type) {
      case 'step':
        return (
          <StepNodeFields
            nodeId={nodeId}
            data={nodeData}
            onUpdate={onUpdate}
            stepNodes={stepNodes}
            allNodeIds={allNodeIds}
            flowId={flowId}
            flowExecutionAffinity={flowExecutionAffinity}
            flowStepTimeoutSeconds={flowStepTimeoutSeconds}
            flowTargetRoles={flowTargetRoles}
            definitionOverride={definitionOverride}
            onRenameNode={onRenameNode}
            savedData={savedNodeData?.type === 'step' ? savedNodeData : undefined}
          />
        );
      case 'approval':
      case 'decision':
        return (
          <ApprovalNodeFields
            nodeId={nodeId}
            data={nodeData}
            allNodeIds={allNodeIds}
            onUpdate={onUpdate}
            onRenameNode={onRenameNode}
            flowId={flowId}
            definitionOverride={definitionOverride}
          />
        );
      case 'pause':
        return (
          <PauseNodeFields
            nodeId={nodeId}
            data={nodeData}
            allNodeIds={allNodeIds}
            onUpdate={onUpdate}
            onRenameNode={onRenameNode}
          />
        );
      case 'wait_window':
        return (
          <WaitWindowNodeFields
            nodeId={nodeId}
            data={nodeData}
            flowId={flowId}
            allNodeIds={allNodeIds}
            onUpdate={onUpdate}
            onRenameNode={onRenameNode}
          />
        );
      case 'terminal':
        return (
          <TerminalNodeFields
            nodeId={nodeId}
            data={nodeData}
            allNodeIds={allNodeIds}
            onUpdate={onUpdate}
            onRenameNode={onRenameNode}
          />
        );
      case 'fork':
        return (
          <ForkNodeFields
            nodeId={nodeId}
            data={nodeData}
            allNodeIds={allNodeIds}
            onUpdate={onUpdate}
            onRenameNode={onRenameNode}
          />
        );
      case 'join':
        return (
          <JoinNodeFields
            nodeId={nodeId}
            data={nodeData}
            allNodeIds={allNodeIds}
            onUpdate={onUpdate}
            onRenameNode={onRenameNode}
          />
        );
      case 'branch':
        return (
          <BranchNodeFields
            nodeId={nodeId}
            data={nodeData}
            allNodeIds={allNodeIds}
            flowId={flowId}
            definitionOverride={definitionOverride}
            onUpdate={onUpdate}
            onRenameNode={onRenameNode}
          />
        );
      case 'loop':
        return (
          <LoopNodeFields
            nodeId={nodeId}
            data={nodeData}
            allNodeIds={allNodeIds}
            flowId={flowId}
            definitionOverride={definitionOverride}
            onUpdate={onUpdate}
            onRenameNode={onRenameNode}
          />
        );
      case 'loop_end':
        // Nothing to edit: the end port is auto-paired with its loop, so the
        // editor never opens it. A read-only graph still lets it be selected,
        // and an empty panel would read as a missing one.
        return (
          <p className="text-sm text-muted-foreground">
            The Loop End node marks the end of{' '}
            <span className="font-mono text-foreground">{nodeData.loop_ref ?? 'its loop'}</span>
            &apos;s body. It carries no settings of its own.
          </p>
        );
      case 'set_vars':
        return (
          <SetVarsNodeFields
            nodeId={nodeId}
            data={nodeData}
            allNodeIds={allNodeIds}
            flowId={flowId}
            definitionOverride={definitionOverride}
            onUpdate={onUpdate}
            onRenameNode={onRenameNode}
          />
        );
      case 'group':
        return <GroupNodeFields nodeId={nodeId} data={nodeData} onUpdate={onUpdate} />;
      case 'annotation':
        return <AnnotationNodeFields nodeId={nodeId} data={nodeData} onUpdate={onUpdate} />;
      case 'start':
        return (
          <div className="space-y-2 text-sm text-muted-foreground">
            <p>
              Node ID: <span className="font-mono text-foreground">{nodeId}</span>
            </p>
            <p>The Start node marks the beginning of the flow and cannot be configured.</p>
            {!readOnly && (
              <p className="text-xs">
                The default start node keeps a stable auto-managed ID so the initial graph wiring
                stays deterministic.
              </p>
            )}
          </div>
        );
      default:
        return null;
    }
  };

  return (
    <ReadOnlyModeProvider readOnly={readOnly}>
      <div className="space-y-3">
        {/* Name field - groups keep it inline; other node types manage identity in
          their panels */}
        {nodeData.type === 'group' &&
          (readOnly ? (
            <div className="space-y-0.5">
              <p className="text-xs font-medium text-muted-foreground">Name</p>
              <p className="text-sm">{nodeData.name || <EmptyValue />}</p>
            </div>
          ) : (
            <div className="space-y-1.5">
              <Label htmlFor="node-name">Name</Label>
              <Input
                id="node-name"
                value={nodeData.name}
                onChange={handleNameChange}
                placeholder="Node name"
              />
            </div>
          ))}

        {/* Type-specific fields */}
        {renderNodeFields()}
      </div>
    </ReadOnlyModeProvider>
  );
}

/** The node panel as the flow graph shows it: chrome, fields, and a footer. */
export function NodeEditorPanel({
  onClose,
  onDelete,
  widthStorageKey,
  ...bodyProps
}: NodeEditorPanelProps) {
  const { nodeData, readOnly = false, nodeId } = bodyProps;
  // Canvas notes are "notes" to people, whatever their data type is called.
  const typeLabel = nodeData.type === 'annotation' ? 'note' : nodeData.type;

  return (
    <ResizableSidePanel storageKey={widthStorageKey}>
      {/* Header */}
      <div className="flex items-center justify-between px-3 py-2 border-b">
        <h3 className="font-semibold text-sm">
          {readOnly ? (
            <>
              <span className="capitalize">{typeLabel}</span> details
            </>
          ) : (
            `Edit ${typeLabel}`
          )}
        </h3>
        <Button
          variant="ghost"
          size="icon"
          onClick={onClose}
          aria-label={readOnly ? 'Close node details' : 'Close node editor'}
          title={readOnly ? 'Close node details' : 'Close node editor'}
        >
          <X className="w-4 h-4" />
        </Button>
      </div>

      {/* Content */}
      <div className="flex-1 overflow-y-auto p-3">
        <NodeEditorPanelBody {...bodyProps} />
      </div>

      {/* Footer with delete. The parent's requestNodeDelete shows a
        ConfirmDialog and closes this panel on confirm, so do neither here. */}
      {!readOnly && nodeData.type !== 'start' && (
        <div className="p-3 border-t">
          <Button variant="destructive" className="w-full" onClick={() => onDelete?.(nodeId)}>
            {nodeData.type === 'annotation' ? 'Delete Note' : 'Delete Node'}
          </Button>
        </div>
      )}
    </ResizableSidePanel>
  );
}

// Group node specific fields
function GroupNodeFields({
  // Props kept for interface consistency with other node type editors
  // but not used since groups are visual-only containers
  nodeId: _nodeId,
  data: _data,
  onUpdate: _onUpdate,
}: {
  nodeId: string;
  data: GroupNodeData;
  onUpdate: (nodeId: string, updates: Partial<FlowGraphNodeData>) => void;
}) {
  return (
    <div className="text-sm text-muted-foreground space-y-1.5">
      <p>
        A <strong>Group</strong> is a visual container for organizing related nodes.
      </p>
      <p className="text-xs">
        Drag nodes into this group to organize them. Groups are visual-only — runtime execution
        ignores group boundaries.
      </p>
    </div>
  );
}
