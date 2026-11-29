// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Lazy-loadable default export wraps FlowInterfaceBuilder in a ReactFlowProvider
 * so that useReactFlow() hooks work correctly.
 *
 * When embedded=true (inside FlowDetail/FlowGraphPage tabs), the builder fills
 * its container without the -m-8 override and hides the back arrow.
 *
 * When managed=true (inside the flow editor's Form tab), the builder has no
 * Save/Validate controls of its own — edits bubble up via onGraphChange and are
 * persisted as part of the flow draft.
 */

import { ReactFlowProvider } from '@xyflow/react';

import { FlowInterfaceBuilder } from './FlowInterfaceBuilder';
import type { InterfaceGraph } from '../../api/contract';

interface Props {
  embedded?: boolean;
  managed?: boolean;
  onGraphChange?: (graph: InterfaceGraph, dirty: boolean) => void;
  reseedNonce?: number;
  readOnly?: boolean;
}

export default function FlowInterfaceBuilderPage({
  embedded,
  managed,
  onGraphChange,
  reseedNonce,
  readOnly,
}: Props = {}) {
  return (
    <ReactFlowProvider>
      <FlowInterfaceBuilder
        embedded={embedded}
        managed={managed}
        onGraphChange={onGraphChange}
        reseedNonce={reseedNonce}
        readOnly={readOnly}
      />
    </ReactFlowProvider>
  );
}
