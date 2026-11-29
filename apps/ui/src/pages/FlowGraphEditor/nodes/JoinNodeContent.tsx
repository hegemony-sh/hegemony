// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * JoinNodeContent - how a join node draws itself on the graph canvas.
 *
 * Renders the join marker, its mode label, and a badge when the join carries a
 * termination edge, so the branch-merging rules are readable from the canvas
 * without opening the node.
 */

import React from 'react';
import { X } from 'lucide-react';
import type { JoinNodeData } from '../types';

export const JoinNodeContent: React.FC<{ data: JoinNodeData }> = ({ data }) => {
  return (
    <div className="relative w-full h-full flex items-center justify-center">
      {/* Main join node circle */}
      <div className="w-10 h-10 bg-blue-50 border-2 border-blue-500 rounded-full flex items-center justify-center">
        <span className="text-xs font-bold text-blue-600">∧</span>
      </div>

      {/* Termination edge indicator - red X mark */}
      {data.hasTerminationEdge && (
        <div className="absolute -bottom-3 -right-3 w-5 h-5 bg-red-100 border border-red-400 rounded-full flex items-center justify-center">
          <X size={12} className="text-red-500" strokeWidth={3} />
        </div>
      )}

      {/* Join mode label */}
      <div className="absolute -bottom-8 left-1/2 transform -translate-x-1/2 text-xs font-semibold text-gray-700 whitespace-nowrap">
        {data.join_mode}
      </div>
    </div>
  );
};
