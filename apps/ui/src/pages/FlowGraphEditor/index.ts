// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FlowGraphEditor module exports
 */

// Main component
export { FlowGraphEditor } from './FlowGraphEditor';

// Node components (shared between editor and run visualization)
export { StartNode } from './StartNode';
export { StepNode } from './StepNode';
export { ApprovalNode } from './ApprovalNode';
export { BranchNode } from './BranchNode';
export { DecisionNode } from './DecisionNode';
export { LoopNode } from './LoopNode';
export { LoopEndNode } from './LoopEndNode';
export { SetVarsNode } from './SetVarsNode';
export { PauseNode } from './PauseNode';
export { TerminalNode } from './TerminalNode';
export { ForkNode } from './ForkNode';
export { JoinNode } from './JoinNode';
export { GroupNode } from './GroupNode';
export { AnnotationNode } from './AnnotationNode';

// Node status utilities (for run visualization)
export { getStatusStyle, isRunningStatus, formatMonitorDuration, statusStyles } from './nodeStatus';
export type { NodeStatus, NodeExecutionStatus, MonitorInfo, StatusStyle } from './nodeStatus';

// Editor components
export { NodeToolbar } from './NodeToolbar';
export { NodeEditorPanel } from './NodeEditorPanel';
export { FlowEditorShell } from './FlowEditorShell';
export type { FlowEditorTab } from './FlowEditorShell';
export { FlowSettingsPanel } from './FlowSettingsPanel';
export { FilesTab } from './FilesTab';

// Versioning components
export { VersioningToolbar } from './VersioningToolbar';
export { CommitDialog } from './CommitDialog';
export { HistoryDrawer } from './HistoryDrawer';

// Mapping utilities
export {
  apiToReactFlow,
  reactFlowToApi,
  buildEdgeVisuals,
  generateNodeId,
  edgeKey,
  createStartNode,
  createStepNode,
  createApprovalNode,
  createPauseNode,
  createTerminalNode,
  createForkNode,
  createJoinNode,
  createGroupNode,
  createAnnotationNode,
  createBranchNode,
  createDecisionNode,
  createLoopNode,
  createLoopWithEnd,
  createLoopEndNode,
  createSetVarsNode,
} from './mapping';

// Types
export type {
  FlowGraphNodeType,
  FlowGraphNodeData,
  StartNodeData,
  StepNodeData,
  ApprovalNodeData,
  DecisionNodeData,
  PauseNodeData,
  TerminalNodeData,
  ForkNodeData,
  JoinNodeData,
  GroupNodeData,
  BranchNodeData,
  LoopNodeData,
  LoopEndNodeData,
  SetVarsNodeData,
  JoinMode,
  JoinFailurePolicy,
  JoinCancelPolicy,
  FlowGraphEdgeData,
  FlowGraphNode,
  FlowGraphEdge,
  FlowGraphDefinition,
  FlowGraphEditorProps,
  FlowSavePayload,
  FlowVersioningInfo,
  FlowVersionSummary,
  FlowVersionComparison,
  FlowEditorSettingsState,
  Outcome,
  StepOutcome,
  ApprovalOutcome,
  ForkOutcome,
  JoinOutcome,
  BranchOutcome,
  DecisionOutcome,
  LoopOutcome,
  SetVarsOutcome,
  SelectedElement,
} from './types';

export {
  getNodeOutcomes,
  getOutcomeLabel,
  getOutcomeColor,
  caseOutcome,
  TERMINATION_STROKE,
} from './types';
