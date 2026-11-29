// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Shared React Flow node-type registry for flow graphs.
 *
 * Single source of truth for every surface that renders a flow graph
 * (editor, run detail, version dialogs) so a new node kind cannot be
 * registered in one canvas and silently fall back to the default renderer
 * in another.
 */
import { StartNode } from './StartNode';
import { StepNode } from './StepNode';
import { ApprovalNode } from './ApprovalNode';
import { BranchNode } from './BranchNode';
import { DecisionNode } from './DecisionNode';
import { LoopNode } from './LoopNode';
import { LoopEndNode } from './LoopEndNode';
import { SetVarsNode } from './SetVarsNode';
import { PauseNode } from './PauseNode';
import { WaitWindowNode } from './WaitWindowNode';
import { TerminalNode } from './TerminalNode';
import { ForkNode } from './ForkNode';
import { JoinNode } from './JoinNode';
import { GroupNode } from './GroupNode';
import { AnnotationNode } from './AnnotationNode';

export const flowNodeTypes = {
  startNode: StartNode,
  stepNode: StepNode,
  approvalNode: ApprovalNode,
  decisionNode: DecisionNode,
  branchNode: BranchNode,
  loopNode: LoopNode,
  loopEndNode: LoopEndNode,
  setVarsNode: SetVarsNode,
  pauseNode: PauseNode,
  waitWindowNode: WaitWindowNode,
  terminalNode: TerminalNode,
  forkNode: ForkNode,
  joinNode: JoinNode,
  groupNode: GroupNode,
  // Canvas notes (graph.annotations): purely visual, not graph nodes.
  annotationNode: AnnotationNode,
};
