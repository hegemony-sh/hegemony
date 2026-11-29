// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Shared TypeScript types for the Flow Interface Builder.
 *
 * All API-facing types come from api/contract.ts.
 * UI-only types live here and are annotated @contract-manual.
 */

import type { InterfaceGraph, ValidationProblem } from '../../api/contract';

/** @contract-manual — active designer view (canvas, runtime preview, or problems overlay) */
export type DesignerTab = 'designer' | 'preview' | 'problems';

/** @contract-manual — palette category grouping */
export interface PaletteCategory {
  id: string;
  label: string;
  items: PaletteItem[];
}

/** @contract-manual — single draggable item in the palette */
export interface PaletteItem {
  fieldType: string;
  label: string;
  icon: string;
  category: string;
}

/** @contract-manual — React Flow node data for a section node (serialized shape) */
export interface SectionNodeData {
  label: string;
  description?: string;
  runtime_layout: 'card' | 'fieldset' | 'tabs' | 'accordion';
  collapsible: boolean;
}

/** @contract-manual — React Flow node data for a field node (serialized shape) */
export interface FieldNodeData {
  field_id: string;
  field_type: string;
  label: string;
  description?: string;
  required: boolean;
  default_value?: unknown;
  config: Record<string, unknown>;
}

/** @contract-manual — editor state */
export interface InterfaceBuilderState {
  graph: InterfaceGraph;
  isDirty: boolean;
  activeTab: DesignerTab;
  problems: ValidationProblem[];
  selectedNodeId: string | null;
  selectedEdgeId: string | null;
}
