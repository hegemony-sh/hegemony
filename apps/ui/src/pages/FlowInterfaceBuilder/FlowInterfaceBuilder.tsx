// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Flow Interface Builder — visual form designer.
 *
 * Layout mirrors the FlowGraphEditor: a single ReactFlow canvas (dotted
 * background, snap-to-grid, no minimap) with an in-canvas top-left toolbar
 * Panel (Add ▾ / Fit View) and a top-right action Panel (Preview / Validate /
 * Save). The inspector lives in a ResizableSidePanel. Preview and Problems
 * open as overlays over the canvas. The full graph JSON is visible in the
 * flow's YAML tab.
 */

import {
  Background,
  BackgroundVariant,
  Controls,
  Panel,
  ReactFlow,
  useEdgesState,
  useNodesInitialized,
  useNodesState,
  useReactFlow,
  type Connection,
  type Edge,
  type Node,
  type XYPosition,
} from '@xyflow/react';
import {
  AlertCircle,
  ArrowLeft,
  CalendarClock,
  CheckCircle2,
  ChevronDown,
  Eye,
  Hash,
  LayoutGrid,
  List,
  Maximize,
  Plus,
  StickyNote,
  ToggleLeft,
  Type,
  X,
} from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { toast } from 'sonner';

import { Badge } from '../../components/ui/badge';
import { Button } from '../../components/ui/button';
import { ConfirmDialog } from '../../components/ConfirmDialog';
import { Popover, PopoverContent, PopoverTrigger } from '../../components/ui/popover';
import {
  useFieldTypes,
  useFlowAttachments,
  useInterfaceGraph,
  useOptionSources,
  useValidateInterface,
} from '../../lib/queries';
import { ResizableSidePanel } from '../FlowGraphEditor/ResizableSidePanel';
import { FieldNode } from './FieldNode';
import { InspectorPanel, type ConditionKind } from './InspectorPanel';
import { EdgeInspectorPanel } from './EdgeInspectorPanel';
import { ProblemsPanel } from './ProblemsPanel';
import { RuntimeFormPreview } from './RuntimeFormRenderer';
import { SemanticEdge } from './SemanticEdge';
import { SectionNode } from './SectionNode';
import { NoteNode, NOTE_DEFAULT_HEIGHT, NOTE_DEFAULT_WIDTH } from './NoteNode';
import { apiGraphToReactFlow, reactFlowToApiGraph, type EdgeRelationUI } from './mapping';
import { csvDelimiter, csvHasHeader, useCsvAttachmentPreview } from './optionSourceAuthoring';
import type { DesignerTab } from './types';
import type { CompiledInterfaceContract, InterfaceGraph } from '../../api/contract';

import '@xyflow/react/dist/style.css';
import { FLOW_MIN_ZOOM } from '@/lib/flowZoom';

const NODE_TYPES = {
  section: SectionNode,
  field: FieldNode,
  note: NoteNode,
};

const EDGE_TYPES = {
  semanticEdge: SemanticEdge,
};

// Stable structural signature used purely for dirty-detection. Excludes the
// volatile measured dimensions and selection state that React Flow mutates
// without a user edit, rounds positions to whole pixels to ignore sub-pixel
// drift, and normalises node/edge order by id so reordering (e.g. sections are
// sorted first on load) never reads as a change.
function buildGraphDirtySignature(nodes: Node[], edges: Edge[]): string {
  const nodeSig = nodes
    .map((n) => ({
      id: n.id,
      type: n.type ?? null,
      x: Math.round(n.position.x),
      y: Math.round(n.position.y),
      parentId: n.parentId ?? null,
      width: n.width ?? null,
      height: n.height ?? null,
      data: n.data ?? {},
    }))
    .sort((a, b) => a.id.localeCompare(b.id));
  const edgeSig = edges
    .map((e) => ({
      id: e.id,
      source: e.source,
      target: e.target,
      relations: e.data?.relations ?? [],
    }))
    .sort((a, b) => a.id.localeCompare(b.id));
  return JSON.stringify({ nodes: nodeSig, edges: edgeSig });
}

// Map a field-type manifest icon name to a lucide component for the Add menu.
const ADD_MENU_ICONS: Record<string, React.ComponentType<{ className?: string }>> = {
  type: Type,
  hash: Hash,
  'toggle-left': ToggleLeft,
  'chevron-down': ChevronDown,
  list: List,
  'calendar-clock': CalendarClock,
};

export function FlowInterfaceBuilder({
  embedded = false,
  managed = false,
  onGraphChange,
  reseedNonce = 0,
  readOnly = false,
}: {
  embedded?: boolean;
  /** When true, the form has no Save/Validate controls of its own; edits bubble
   *  up via onGraphChange and are persisted as part of the flow draft. */
  managed?: boolean;
  onGraphChange?: (graph: InterfaceGraph, dirty: boolean) => void;
  /** Bump to force the canvas to reseed from the latest persisted graph even
   *  when React Query hands back an unchanged data reference (e.g. after a
   *  revert/restore that only discarded unsaved in-memory edits). */
  reseedNonce?: number;
  /** View-only mode (git-synced readonly flows): the canvas and preview remain
   *  usable but every mutation affordance is removed and nothing is bubbled up. */
  readOnly?: boolean;
}) {
  const { flowId } = useParams<{ flowId: string }>();
  const navigate = useNavigate();
  const reactFlowWrapper = useRef<HTMLDivElement>(null);
  const didFitRef = useRef(false);
  const { getViewport, setCenter, fitView, screenToFlowPosition } = useReactFlow();
  const nodesInitialized = useNodesInitialized();
  // Keep the canvas hidden until the first fit completes. Mirrors the flow
  // graph editor: avoids the content "flying in" from the top-left corner when
  // the tab mounts hidden (0×0) and React Flow later measures + centers.
  const [canvasReady, setCanvasReady] = useState(false);

  const [nodes, setNodes, onNodesChange] = useNodesState<Node>([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>([]);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [selectedEdgeId, setSelectedEdgeId] = useState<string | null>(null);
  // Editing state drives the inspector panel. Mirrors FlowGraphEditor: single
  // click selects (highlight + toolbar), double click (or the toolbar Edit
  // button) opens the inspector.
  const [editingNodeId, setEditingNodeId] = useState<string | null>(null);
  const [editingEdgeId, setEditingEdgeId] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<DesignerTab>('designer');
  // Baseline signature of the last loaded/seeded graph. Dirty is derived by
  // comparing the live graph against this baseline (recomputed on every edit),
  // so undoing an edit back to the original state correctly clears dirty — a
  // one-way boolean could never un-dirty.
  const baselineSignatureRef = useRef<string | null>(null);
  // Whether a dirty state has been reported to the parent, so we bubble only
  // the first dirty transition and the eventual clear — never the initial seed.
  const hasReportedDirtyRef = useRef(false);
  const [validatedCompiledContract, setValidatedCompiledContract] =
    useState<CompiledInterfaceContract | null>(null);
  const lastValidatedGraphSignatureRef = useRef<string | null>(null);
  // Controlled "Add" palette. A Popover (not a menu) is used so it stays open
  // while a drag is in progress — a menu would close on pointer-move and
  // unmount the drag source, aborting the drop onto the canvas background.
  const [addMenuOpen, setAddMenuOpen] = useState(false);
  // pending-delete: queues item to confirm before destroying
  const [pendingDelete, setPendingDelete] = useState<
    | { kind: 'node'; nodeKind: 'section' | 'field' | 'note'; id: string; label: string }
    | { kind: 'edge'; id: string; label: string }
    | null
  >(null);

  // API hooks
  const { data: fieldTypesData } = useFieldTypes();
  const { data: optionSourcesData } = useOptionSources();
  const { data: attachmentsData } = useFlowAttachments(flowId);
  const { data: graphData, isLoading } = useInterfaceGraph(flowId);
  const validateMutation = useValidateInterface();

  const fieldTypes = fieldTypesData ?? [];
  const optionSources = optionSourcesData ?? [];
  const attachments = useMemo(
    () => (attachmentsData ?? []).map((a) => ({ id: a.id, filename: a.filename })),
    [attachmentsData],
  );
  const contract = validatedCompiledContract ?? graphData?.compiled_contract ?? null;
  const currentGraphSignature = useMemo(
    () => JSON.stringify(reactFlowToApiGraph(nodes, edges) as InterfaceGraph),
    [edges, nodes],
  );
  // Normalised signature used purely for dirty-detection (ignores volatile
  // measured dimensions / selection so it only changes on real edits).
  const currentDirtySignature = useMemo(
    () => buildGraphDirtySignature(nodes, edges),
    [edges, nodes],
  );
  const isDirty =
    baselineSignatureRef.current !== null && currentDirtySignature !== baselineSignatureRef.current;
  const validationIsCurrent = lastValidatedGraphSignatureRef.current === currentGraphSignature;
  const problems = validationIsCurrent ? (validateMutation.data?.problems ?? []) : [];
  const errorCount = problems.filter((p) => p.severity === 'error').length;
  const warningCount = problems.filter((p) => p.severity === 'warning').length;

  // Load graph into React Flow when data arrives
  useEffect(() => {
    if (!graphData?.graph) return;
    const { nodes: rfNodes, edges: rfEdges } = apiGraphToReactFlow(graphData.graph);
    setNodes(rfNodes);
    setEdges(rfEdges);
    // Reset the dirty baseline to the freshly seeded graph. `reseedNonce` forces
    // this to re-run after a revert/restore even when React Query's structural
    // sharing returns the same data reference.
    baselineSignatureRef.current = buildGraphDirtySignature(rfNodes, rfEdges);
    hasReportedDirtyRef.current = false;
    lastValidatedGraphSignatureRef.current = null;
    didFitRef.current = false; // re-fit the freshly loaded graph
  }, [graphData, reseedNonce, setNodes, setEdges]);

  // In managed mode, bubble graph + dirty state up to the parent (flow editor),
  // which persists the graph as part of the flow draft. We report the first
  // dirty transition and the eventual return to clean, but never the no-op
  // initial seed. Nodes/edges are read from refs so measurement-only churn
  // (which doesn't change the dirty signature) never re-bubbles.
  const nodesRef = useRef(nodes);
  const edgesRef = useRef(edges);
  nodesRef.current = nodes;
  edgesRef.current = edges;
  useEffect(() => {
    // readOnly is the hard backstop: a view-only form must never persist a
    // graph mutation, regardless of any other affordance.
    if (readOnly || !managed || !onGraphChange || baselineSignatureRef.current === null) return;
    if (!isDirty && !hasReportedDirtyRef.current) return;
    hasReportedDirtyRef.current = isDirty;
    onGraphChange(
      reactFlowToApiGraph(nodesRef.current, edgesRef.current) as InterfaceGraph,
      isDirty,
    );
  }, [currentDirtySignature, isDirty, managed, onGraphChange, readOnly]);

  // Auto-fit the view once nodes are measured. When the form lives in a tab
  // that mounts hidden (FlowGraphPage/FlowDetail), the initial `fitView` prop
  // runs while the container is 0×0 and can't center. A ResizeObserver re-fits
  // the moment the canvas gains a size (i.e. the tab becomes visible).
  useEffect(() => {
    const el = reactFlowWrapper.current;
    if (!el) return;

    const tryFit = () => {
      if (el.clientWidth === 0 || el.clientHeight === 0) return;
      // A node-bearing graph must wait until React Flow has measured its nodes
      // before fitting. An empty graph never reports `nodesInitialized` (React
      // Flow only flips it once at least one node is measured), so we must NOT
      // gate on it here — otherwise the canvas (background, controls, and the
      // Add toolbar) would stay hidden forever for a flow with no form yet.
      if (nodes.length > 0) {
        if (!nodesInitialized) return;
        // Instant fit (no animation) so the graph appears already centered
        // rather than animating in from the corner.
        fitView({ padding: 0.2 });
      }
      didFitRef.current = true;
      setCanvasReady(true);
    };

    // Attempt immediately (covers the standalone, already-visible case)
    tryFit();

    const observer = new ResizeObserver(() => {
      // Re-fit when the container transitions to a non-zero size
      if (!didFitRef.current && el.clientWidth > 0 && el.clientHeight > 0) {
        tryFit();
      }
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [nodesInitialized, nodes.length]);

  // Connect edge — if A→B already exists, add a relation to it; else create new edge
  const onConnect = useCallback(
    (connection: Connection) => {
      const existing = edges.find(
        (e) => e.source === connection.source && e.target === connection.target,
      );
      if (existing) {
        // Add a new default relation to the existing edge
        setEdges((eds) =>
          eds.map((e) =>
            e.id === existing.id
              ? {
                  ...e,
                  data: {
                    ...e.data,
                    relations: [
                      ...((e.data?.relations as object[]) ?? []),
                      { semanticType: 'visible_when' },
                    ],
                  },
                }
              : e,
          ),
        );
        setSelectedEdgeId(existing.id);
        setEditingEdgeId(existing.id);
      } else {
        const id = `edge_${crypto.randomUUID().slice(0, 8)}`;
        setEdges((eds) => [
          ...eds,
          {
            ...connection,
            id,
            type: 'semanticEdge',
            data: { relations: [{ semanticType: 'visible_when' }] },
          },
        ]);
        setSelectedEdgeId(id);
        setEditingEdgeId(id);
      }
      setSelectedNodeId(null);
      setEditingNodeId(null);
    },
    [edges, setEdges],
  );

  // Delete a single edge by id — via confirmation dialog
  const handleDeleteEdge = useCallback(
    (edgeId: string) => {
      const edge = edges.find((e) => e.id === edgeId);
      const label =
        (edge?.data?.label as string) || (edge?.data?.semanticType as string) || 'connection';
      setPendingDelete({ kind: 'edge', id: edgeId, label: `"${label}"` });
    },
    [edges],
  );

  // Add a node at the current viewport center (mirrors FlowGraphEditor.addNode).
  // typeId is '__section__', '__note__' or a registered field-type id. When
  // `dropPosition` is supplied (drag-and-drop from the Add menu), the node is
  // placed there instead of the viewport center and the view is not recentered.
  const addNode = useCallback(
    (typeId: string, dropPosition?: XYPosition) => {
      if (readOnly) return;
      const viewport = getViewport();
      const centerX = dropPosition ? dropPosition.x : -viewport.x / viewport.zoom + 400;
      const centerY = dropPosition ? dropPosition.y : -viewport.y / viewport.zoom + 300;
      const id = crypto.randomUUID();

      if (typeId === '__section__') {
        setNodes((nds) => [
          {
            id,
            type: 'section',
            position: { x: centerX, y: centerY },
            data: { label: 'New Section', runtime_layout: 'card', collapsible: false },
            // Explicit pixel dimensions required for React Flow group nodes
            width: 480,
            height: 220,
          },
          ...nds, // sections behind other nodes
        ]);
      } else {
        // Drop inside a section if the viewport center falls within one
        const parentSection = nodes.find((n) => {
          if (n.type !== 'section') return false;
          const w = n.width ?? 480;
          const h = n.height ?? 220;
          return (
            centerX >= n.position.x &&
            centerX <= n.position.x + w &&
            centerY >= n.position.y &&
            centerY <= n.position.y + h
          );
        });

        const nodePosition: XYPosition = parentSection
          ? { x: centerX - parentSection.position.x, y: centerY - parentSection.position.y }
          : { x: centerX, y: centerY };

        if (typeId === '__note__') {
          // A display-only instruction block; it never carries a value.
          setNodes((nds) => [
            ...nds,
            {
              id,
              type: 'note',
              position: nodePosition,
              ...(parentSection ? { parentId: parentSection.id } : {}),
              data: { label: '', description: '' },
              width: NOTE_DEFAULT_WIDTH,
              height: NOTE_DEFAULT_HEIGHT,
            },
          ]);
          setSelectedNodeId(id);
          setSelectedEdgeId(null);
          setEditingNodeId(id);
          setEditingEdgeId(null);
          if (!dropPosition) {
            setTimeout(() => {
              setCenter(centerX + 50, centerY + 30, { zoom: viewport.zoom, duration: 300 });
            }, 50);
          }
          return;
        }

        const manifest = fieldTypes.find((ft) => ft.type === typeId);
        const isTargetRole = manifest?.capabilities?.is_target_role === true;

        setNodes((nds) => [
          ...nds,
          {
            id,
            type: 'field',
            position: nodePosition,
            ...(parentSection ? { parentId: parentSection.id } : {}),
            data: {
              field_id: `field_${id.slice(0, 6)}`,
              field_type: typeId,
              label: manifest?.label ?? typeId,
              required: false,
              config: isTargetRole
                ? { ...manifest?.default_config, role: 'target' }
                : (manifest?.default_config ?? {}),
            },
          },
        ]);
      }
      setSelectedNodeId(id);
      setSelectedEdgeId(null);
      setEditingNodeId(id);
      setEditingEdgeId(null);

      // Center the view on the new node after render — only for menu-click adds.
      // Drag-drop adds are already placed under the cursor.
      if (!dropPosition) {
        setTimeout(() => {
          setCenter(centerX + 50, centerY + 30, { zoom: viewport.zoom, duration: 300 });
        }, 50);
      }
    },
    [readOnly, getViewport, setCenter, fieldTypes, setNodes, nodes],
  );

  // Drag-and-drop from the Add menu: allow dropping onto the canvas.
  const onDragOver = useCallback((e: React.DragEvent) => {
    // Always allow the drop so fields can be dropped anywhere on the canvas
    // (not just over existing nodes). onDrop guards by the payload type.
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
  }, []);

  const onDrop = useCallback(
    (e: React.DragEvent) => {
      const typeId = e.dataTransfer.getData('application/x-hegemony-field');
      if (!typeId) return;
      e.preventDefault();
      const position = screenToFlowPosition({ x: e.clientX, y: e.clientY });
      addNode(typeId, position);
      setAddMenuOpen(false);
    },
    [screenToFlowPosition, addNode],
  );

  // Re-parent a field or note node into a section when its drag ends inside
  // one (replaces the drag-from-palette parent detection now that nodes are
  // added via the toolbar dropdown).
  const onNodeDragStop = useCallback(
    (_e: React.MouseEvent, node: Node) => {
      if (node.type !== 'field' && node.type !== 'note') return;

      // Absolute position of the dragged node
      const absX = node.parentId
        ? (nodes.find((n) => n.id === node.parentId)?.position.x ?? 0) + node.position.x
        : node.position.x;
      const absY = node.parentId
        ? (nodes.find((n) => n.id === node.parentId)?.position.y ?? 0) + node.position.y
        : node.position.y;

      const target = nodes.find((n) => {
        if (n.type !== 'section') return false;
        const w = n.width ?? 480;
        const h = n.height ?? 220;
        return (
          absX >= n.position.x &&
          absX <= n.position.x + w &&
          absY >= n.position.y &&
          absY <= n.position.y + h
        );
      });

      const newParentId = target?.id;
      if (newParentId === node.parentId) return; // no change

      setNodes((nds) =>
        nds.map((n) => {
          if (n.id !== node.id) return n;
          if (newParentId) {
            const section = nds.find((s) => s.id === newParentId)!;
            return {
              ...n,
              parentId: newParentId,
              position: { x: absX - section.position.x, y: absY - section.position.y },
            };
          }
          // Dragged out of all sections → detach to canvas root
          const { parentId: _p, extent: _ext, expandParent: _ep, ...rest } = n;
          return { ...rest, position: { x: absX, y: absY } };
        }),
      );
    },
    [nodes, setNodes],
  );

  // Delete node + its children (if it's a section) + connected edges — via confirmation dialog
  const handleDeleteNode = useCallback(
    (nodeId: string) => {
      const node = nodes.find((n) => n.id === nodeId);
      const children = nodes.filter((n) => n.parentId === nodeId);
      const childCount = children.length;
      // Say "fields" while a section holds only fields, "items" once notes mix in.
      const childNoun = children.every((n) => n.type === 'field') ? 'field' : 'item';
      const label =
        (node?.data?.label as string) ||
        (node?.data?.field_id as string) ||
        (node?.type === 'note' ? 'note' : 'node');
      const suffix =
        node?.type === 'section' && childCount > 0
          ? ` and its ${childCount} ${childNoun}${childCount > 1 ? 's' : ''}`
          : '';
      setPendingDelete({
        kind: 'node',
        nodeKind: node?.type === 'section' ? 'section' : node?.type === 'note' ? 'note' : 'field',
        id: nodeId,
        label: `"${label}"${suffix}`,
      });
    },
    [nodes],
  );

  // Open the inspector for a node (double-click or toolbar Edit button).
  const handleEditNode = useCallback((nodeId: string) => {
    setSelectedNodeId(nodeId);
    setSelectedEdgeId(null);
    setEditingNodeId(nodeId);
    setEditingEdgeId(null);
  }, []);

  // Duplicate a node (field or section). Fields get a fresh field_id and keep
  // their parent section; the clone is offset slightly so it's visible.
  const handleDuplicateNode = useCallback(
    (nodeId: string) => {
      setNodes((nds) => {
        const orig = nds.find((n) => n.id === nodeId);
        if (!orig) return nds;
        const newId = crypto.randomUUID();
        const isSection = orig.type === 'section';
        const data = { ...(orig.data as Record<string, unknown>) };
        if (isSection) {
          data.label = `${(data.label as string) ?? 'Section'} copy`;
        } else if (orig.type === 'note') {
          // Notes have no field id; the copy keeps the same text.
        } else {
          data.field_id = `field_${newId.slice(0, 6)}`;
          data.label = `${(data.label as string) ?? 'Field'} copy`;
        }
        const clone: Node = {
          ...orig,
          id: newId,
          position: { x: orig.position.x + 30, y: orig.position.y + 30 },
          selected: false,
          data,
        };
        // Sections render behind their children, so keep them at the front
        return isSection ? [clone, ...nds] : [...nds, clone];
      });
    },
    [setNodes],
  );

  const _execDeleteNode = useCallback(
    (nodeId: string) => {
      const toRemove = new Set<string>([nodeId]);
      nodes.forEach((n) => {
        if (n.parentId === nodeId) toRemove.add(n.id);
      });

      setNodes((nds) => nds.filter((n) => !toRemove.has(n.id)));
      setEdges((eds) => eds.filter((e) => !toRemove.has(e.source) && !toRemove.has(e.target)));
      setSelectedNodeId((prev) => (prev === nodeId ? null : prev));
      setEditingNodeId((prev) => (prev === nodeId ? null : prev));
    },
    [nodes, setNodes, setEdges],
  );

  const _execDeleteEdge = useCallback(
    (edgeId: string) => {
      setEdges((eds) => eds.filter((e) => e.id !== edgeId));
      setSelectedEdgeId((prev) => (prev === edgeId ? null : prev));
      setEditingEdgeId((prev) => (prev === edgeId ? null : prev));
    },
    [setEdges],
  );

  const handleConfirmDelete = useCallback(() => {
    if (readOnly || !pendingDelete) return;
    if (pendingDelete.kind === 'node') _execDeleteNode(pendingDelete.id);
    else _execDeleteEdge(pendingDelete.id);
    setPendingDelete(null);
  }, [readOnly, pendingDelete, _execDeleteNode, _execDeleteEdge]);

  // Node data update from inspector
  const onNodeDataChange = useCallback(
    (nodeId: string, data: Record<string, unknown>) => {
      if (readOnly) return;
      setNodes((nds) => nds.map((n) => (n.id === nodeId ? { ...n, data } : n)));
    },
    [readOnly, setNodes],
  );

  // Edge data update from inspector — data contains the new relations array
  const onEdgeDataChange = useCallback(
    (edgeId: string, data: Record<string, unknown>) => {
      if (readOnly) return;
      setEdges((eds) => eds.map((e) => (e.id === edgeId ? { ...e, data } : e)));
    },
    [readOnly, setEdges],
  );

  // Validate the current canvas state (no persistence — the flow editor owns
  // saving; validation posts the in-memory graph to the API compiler).
  const handleValidate = useCallback(async () => {
    if (!flowId) return;
    const graph = reactFlowToApiGraph(nodes, edges) as InterfaceGraph;
    const graphSignature = JSON.stringify(graph);
    try {
      const result = await validateMutation.mutateAsync({ flowId, graph });
      lastValidatedGraphSignatureRef.current = graphSignature;
      setValidatedCompiledContract(result.compiled_contract ?? null);
      if (result.valid) {
        toast.success('Interface is valid');
      } else {
        toast.warning(`${result.problems?.length ?? 0} problem(s) found`);
        setActiveTab('problems');
      }
    } catch {
      toast.error('Validation failed');
    }
  }, [flowId, nodes, edges, validateMutation]);

  useEffect(() => {
    if (!validatedCompiledContract) return;
    if (lastValidatedGraphSignatureRef.current === currentGraphSignature) return;
    setValidatedCompiledContract(null);
  }, [currentGraphSignature, validatedCompiledContract]);

  // Inject onDelete into every node's data so FieldNode/SectionNode can call it
  // without props drilling.  Stable because handleDeleteNode is memoized.
  const nodesWithCallbacks = useMemo(
    () =>
      nodes.map((n) => ({
        ...n,
        selected: n.id === selectedNodeId,
        data: {
          ...n.data,
          // No mutation callbacks in read-only mode, so node toolbars render no
          // edit/duplicate/delete buttons.
          onDelete: readOnly ? undefined : handleDeleteNode,
          onEdit: readOnly ? undefined : handleEditNode,
          onDuplicate: readOnly ? undefined : handleDuplicateNode,
        },
      })),
    [nodes, selectedNodeId, readOnly, handleDeleteNode, handleEditNode, handleDuplicateNode],
  );

  // Inject onDelete into every edge's data
  const edgesWithCallbacks = useMemo(
    () =>
      edges.map((e) => ({
        ...e,
        selected: e.id === selectedEdgeId,
        data: { ...e.data, onDelete: readOnly ? undefined : handleDeleteEdge },
      })),
    [edges, selectedEdgeId, readOnly, handleDeleteEdge],
  );

  const editingNode = nodes.find((n) => n.id === editingNodeId) ?? null;
  const editingEdge = edges.find((e) => e.id === editingEdgeId) ?? null;
  // Condition connections into the edited field, by kind: with several of one
  // kind its inspector asks whether all or any must hold.
  const editingNodeConditionCounts = useMemo(() => {
    const counts: Partial<Record<ConditionKind, number>> = {};
    if (!editingNodeId) return counts;
    for (const edge of edges) {
      if (edge.target !== editingNodeId) continue;
      for (const rel of (edge.data?.relations as EdgeRelationUI[] | undefined) ?? []) {
        if (
          rel.semanticType === 'visible_when' ||
          rel.semanticType === 'enabled_when' ||
          rel.semanticType === 'required_when'
        ) {
          counts[rel.semanticType] = (counts[rel.semanticType] ?? 0) + 1;
        }
      }
    }
    return counts;
  }, [edges, editingNodeId]);

  // Option source of the edge's *target* field — drives the filter-key
  // suggestions in the edge inspector (for CSV targets, the file's real
  // column names are offered).
  const editingEdgeTargetSource = useMemo(() => {
    if (!editingEdge) return undefined;
    const targetNode = nodes.find((n) => n.id === editingEdge.target);
    const config = targetNode?.data?.config as Record<string, unknown> | undefined;
    return config?.option_source as { kind?: string; config?: Record<string, unknown> } | undefined;
  }, [editingEdge, nodes]);
  const editingEdgeTargetSourceKind = editingEdgeTargetSource?.kind;
  const editingEdgeSourceSourceKind = useMemo(() => {
    if (!editingEdge) return undefined;
    const sourceNode = nodes.find((n) => n.id === editingEdge.source);
    const config = sourceNode?.data?.config as Record<string, unknown> | undefined;
    return (config?.option_source as { kind?: string } | undefined)?.kind;
  }, [editingEdge, nodes]);
  // Field types at both ends: a file field takes a folder / repository link
  // and offers file name conditions.
  const editingEdgeSourceFieldType = editingEdge
    ? (nodes.find((n) => n.id === editingEdge.source)?.data?.field_type as string | undefined)
    : undefined;
  const editingEdgeTargetFieldType = editingEdge
    ? (nodes.find((n) => n.id === editingEdge.target)?.data?.field_type as string | undefined)
    : undefined;
  const targetCsvConfig =
    editingEdgeTargetSourceKind === 'attachment.csv'
      ? (editingEdgeTargetSource?.config ?? {})
      : undefined;
  const targetCsvDelimiter = csvDelimiter(targetCsvConfig);
  const targetCsvPreview = useCsvAttachmentPreview(
    flowId,
    targetCsvConfig
      ? attachments.find((a) => a.filename === targetCsvConfig.filename)?.id
      : undefined,
    targetCsvDelimiter,
    csvHasHeader(targetCsvConfig),
  );

  // Group field types by category for the Add menu
  const fieldTypesByCategory = useMemo(() => {
    const groups = new Map<string, typeof fieldTypes>();
    for (const ft of fieldTypes) {
      const cat = ft.category || 'Fields';
      const arr = groups.get(cat) ?? [];
      arr.push(ft);
      groups.set(cat, arr);
    }
    return Array.from(groups.entries());
  }, [fieldTypes]);

  if (isLoading) {
    return (
      <div
        className={`flex items-center justify-center ${embedded ? 'h-full' : '-m-8'}`}
        style={embedded ? undefined : { height: 'calc(100vh - 0rem)' }}
      >
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary" />
      </div>
    );
  }

  return (
    <div
      data-testid="flow-interface-builder"
      className={`flex flex-col overflow-hidden ${embedded ? 'h-full' : '-m-8'}`}
      style={embedded ? undefined : { height: 'calc(100vh - 0rem)' }}
    >
      {/* ── Canvas + Inspector ── */}
      <div className="flex flex-1 min-h-0">
        {/* Canvas */}
        <div
          className="flex-1 min-w-0 relative"
          ref={reactFlowWrapper}
          style={{ visibility: canvasReady ? 'visible' : 'hidden' }}
          onDrop={readOnly ? undefined : onDrop}
          onDragOver={readOnly ? undefined : onDragOver}
        >
          <ReactFlow
            nodes={nodesWithCallbacks}
            edges={edgesWithCallbacks}
            defaultEdgeOptions={{ markerEnd: { type: 'arrowclosed' as const } }}
            minZoom={FLOW_MIN_ZOOM}
            onNodesChange={(changes) => {
              const removedIds = changes.filter((c) => c.type === 'remove').map((c) => c.id);
              if (removedIds.length > 0) {
                removedIds.forEach((nodeId) => handleDeleteNode(nodeId));
                return;
              }
              onNodesChange(changes);
            }}
            onEdgesChange={(changes) => {
              const removedIds = changes.filter((c) => c.type === 'remove').map((c) => c.id);
              if (removedIds.length > 0) {
                removedIds.forEach((edgeId) => handleDeleteEdge(edgeId));
                return;
              }
              onEdgesChange(changes);
            }}
            onConnect={readOnly ? undefined : onConnect}
            onNodeDragStop={readOnly ? undefined : onNodeDragStop}
            nodesDraggable={!readOnly}
            nodesConnectable={!readOnly}
            onNodeClick={(_e, node) => {
              setSelectedNodeId(node.id);
              setSelectedEdgeId(null);
            }}
            onNodeDoubleClick={
              readOnly
                ? undefined
                : (_e, node) => {
                    handleEditNode(node.id);
                  }
            }
            onEdgeClick={(_e, edge) => {
              setSelectedEdgeId(edge.id);
              setSelectedNodeId(null);
            }}
            onEdgeDoubleClick={
              readOnly
                ? undefined
                : (_e, edge) => {
                    setSelectedEdgeId(edge.id);
                    setSelectedNodeId(null);
                    setEditingEdgeId(edge.id);
                    setEditingNodeId(null);
                  }
            }
            onPaneClick={() => {
              setSelectedNodeId(null);
              setSelectedEdgeId(null);
              setEditingNodeId(null);
              setEditingEdgeId(null);
            }}
            nodeTypes={NODE_TYPES}
            edgeTypes={EDGE_TYPES}
            fitView
            snapToGrid
            snapGrid={[20, 20]}
            deleteKeyCode={null}
            nodeOrigin={[0, 0]}
            proOptions={{ hideAttribution: true }}
          >
            {/* Grid background reinforces the row/column layout model: align
                nodes horizontally to share a row, drop them lower for a new
                row. Snap keeps placement tidy without demanding pixel care.
                Kept very faint so it guides without distracting. */}
            <Background
              id="flow-interface-bg"
              variant={BackgroundVariant.Lines}
              gap={20}
              size={1}
              color="var(--border)"
              className="opacity-30"
            />
            <Controls showFitView={false} showInteractive={false} />

            {/* Top-left toolbar Panel */}
            <Panel
              position="top-left"
              className="flex gap-2 p-2 bg-background border rounded-lg shadow-sm"
            >
              {!embedded && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={() => navigate(flowId ? `/flows/${flowId}` : '/flows')}
                  aria-label="Back to flow"
                >
                  <ArrowLeft className="w-4 h-4" />
                </Button>
              )}
              {readOnly ? (
                <Badge variant="outline" className="self-center text-muted-foreground">
                  Read-only (git-synced)
                </Badge>
              ) : (
                <Popover open={addMenuOpen} onOpenChange={setAddMenuOpen}>
                  <PopoverTrigger asChild>
                    <Button type="button" variant="outline" size="sm">
                      <Plus className="w-4 h-4 mr-1" />
                      Add
                    </Button>
                  </PopoverTrigger>
                  <PopoverContent align="start" className="w-52 p-1.5">
                    <p className="px-2 py-1 text-[11px] uppercase tracking-wide text-muted-foreground">
                      Layout
                    </p>
                    <button
                      type="button"
                      draggable
                      onDragStart={(e) => {
                        e.dataTransfer.setData('application/x-hegemony-field', '__section__');
                        e.dataTransfer.effectAllowed = 'copy';
                      }}
                      onClick={() => {
                        addNode('__section__');
                        setAddMenuOpen(false);
                      }}
                      className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                    >
                      <LayoutGrid className="w-4 h-4 mr-2 text-primary" />
                      Section
                    </button>
                    <button
                      type="button"
                      draggable
                      onDragStart={(e) => {
                        e.dataTransfer.setData('application/x-hegemony-field', '__note__');
                        e.dataTransfer.effectAllowed = 'copy';
                      }}
                      onClick={() => {
                        addNode('__note__');
                        setAddMenuOpen(false);
                      }}
                      className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                    >
                      <StickyNote className="w-4 h-4 mr-2 text-muted-foreground" />
                      Note
                    </button>
                    {fieldTypesByCategory.map(([category, types]) => (
                      <div key={category}>
                        <div className="my-1 border-t" />
                        <p className="px-2 py-1 text-[11px] uppercase tracking-wide text-muted-foreground">
                          {category}
                        </p>
                        {types.map((ft) => {
                          const Icon = ADD_MENU_ICONS[ft.icon ?? ''] ?? Type;
                          return (
                            <button
                              key={ft.type}
                              type="button"
                              draggable
                              onDragStart={(e) => {
                                e.dataTransfer.setData('application/x-hegemony-field', ft.type);
                                e.dataTransfer.effectAllowed = 'copy';
                              }}
                              onClick={() => {
                                addNode(ft.type);
                                setAddMenuOpen(false);
                              }}
                              className="flex w-full cursor-grab items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent active:cursor-grabbing"
                            >
                              <Icon className="w-4 h-4 mr-2 text-muted-foreground" />
                              {ft.label}
                            </button>
                          );
                        })}
                      </div>
                    ))}
                  </PopoverContent>
                </Popover>
              )}

              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => fitView({ duration: 300 })}
              >
                <Maximize className="w-4 h-4 mr-1" />
                Fit View
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="gap-1"
                onClick={() => setActiveTab('preview')}
              >
                <Eye className="w-4 h-4" />
                Preview
              </Button>
            </Panel>

            {/* Top-right action Panel. The flow editor owns dirty state and
                Save/Commit; the form offers on-demand validation of the
                current (possibly unsaved) graph. */}
            <Panel position="top-right" className="flex items-center gap-2 p-2">
              <Button
                type="button"
                size="sm"
                variant="outline"
                className={`gap-1 ${errorCount > 0 ? 'border-destructive text-destructive' : warningCount > 0 ? 'border-warning text-warning' : ''}`}
                onClick={handleValidate}
                disabled={validateMutation.isPending}
              >
                <CheckCircle2 className="w-4 h-4" />
                Validate
                {(errorCount > 0 || warningCount > 0) && (
                  <span className="ml-0.5">{errorCount + warningCount}</span>
                )}
              </Button>
            </Panel>

            {/* Problems pill (bottom-right, above controls) */}
            {problems.length > 0 && (
              <Panel position="bottom-right">
                <button
                  type="button"
                  onClick={() => setActiveTab('problems')}
                  className={`flex items-center gap-1.5 px-2 py-1 rounded text-xs border ${
                    errorCount > 0
                      ? 'bg-destructive/10 border-destructive/40 text-destructive'
                      : 'bg-warning/10 border-warning/40 text-warning'
                  }`}
                >
                  <AlertCircle className="h-3.5 w-3.5" />
                  {errorCount > 0 && `${errorCount} error${errorCount > 1 ? 's' : ''}`}
                  {warningCount > 0 && `${warningCount} warning${warningCount > 1 ? 's' : ''}`}
                </button>
              </Panel>
            )}
          </ReactFlow>

          {/* Empty-state CTA — shown over the (visible) canvas when no form
              exists yet. pointer-events are disabled on the wrapper so panning
              still works; only the buttons capture clicks. */}
          {activeTab === 'designer' && nodes.length === 0 && !readOnly && (
            <div className="absolute inset-0 z-20 flex items-center justify-center pointer-events-none">
              <div className="pointer-events-auto flex flex-col items-center gap-3 rounded-xl border border-dashed border-border bg-card/80 px-8 py-6 text-center shadow-sm backdrop-blur-sm">
                <div className="flex h-10 w-10 items-center justify-center rounded-full bg-primary/10 text-primary">
                  <Plus className="h-5 w-5" />
                </div>
                <div className="space-y-1">
                  <p className="text-sm font-semibold text-foreground">No form fields yet</p>
                  <p className="max-w-xs text-xs text-muted-foreground">
                    Add a section to group fields, or drop in a field to get started. Drag fields
                    onto the canvas and arrange them to control the form layout.
                  </p>
                </div>
                <div className="flex gap-2">
                  <Button type="button" size="sm" onClick={() => addNode('__section__')}>
                    <Plus className="mr-1 h-4 w-4" />
                    Add your first section
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={() => setAddMenuOpen(true)}
                  >
                    Browse fields
                  </Button>
                </div>
              </div>
            </div>
          )}

          {/* Preview overlay */}
          {activeTab === 'preview' && (
            <div className="absolute inset-0 z-30 bg-background flex flex-col">
              <div className="flex items-center justify-between px-4 py-2 border-b border-border bg-card shrink-0">
                <div className="flex items-center gap-2 min-w-0">
                  <span className="text-sm font-medium text-foreground">Form Preview</span>
                  {managed && (
                    <Badge variant="outline" className="text-[10px] h-5 px-1.5">
                      last saved draft / version
                    </Badge>
                  )}
                </div>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-7 gap-1"
                  onClick={() => setActiveTab('designer')}
                >
                  <X className="w-4 h-4" />
                  Close
                </Button>
              </div>
              <div className="flex-1 overflow-auto">
                {contract ? (
                  <RuntimeFormPreview contract={contract} flowId={flowId ?? ''} />
                ) : (
                  <div className="flex h-full items-center justify-center text-center p-8">
                    <p className="text-sm text-muted-foreground max-w-xs">
                      {managed
                        ? 'No compiled form yet. Add fields, then save the flow draft to generate the runtime preview.'
                        : 'No compiled form yet. Add fields and click Validate to generate the runtime form preview.'}
                    </p>
                  </div>
                )}
              </div>
            </div>
          )}

          {/* Problems overlay */}
          {activeTab === 'problems' && (
            <div className="absolute inset-x-0 bottom-0 z-30">
              <ProblemsPanel problems={problems} onClose={() => setActiveTab('designer')} />
            </div>
          )}
        </div>

        {/* Inspector — node OR edge, in a resizable side panel */}
        {!readOnly && (editingNodeId || editingEdgeId) && activeTab === 'designer' && (
          <ResizableSidePanel storageKey="flowInterfaceBuilder.sidePanelWidth">
            <div className="h-full border-l border-border bg-card overflow-hidden">
              {editingEdgeId ? (
                <EdgeInspectorPanel
                  edge={editingEdge}
                  onChange={onEdgeDataChange}
                  onClose={() => setEditingEdgeId(null)}
                  targetSourceKind={editingEdgeTargetSourceKind}
                  targetCsvColumns={targetCsvPreview.columns}
                  sourceSourceKind={editingEdgeSourceSourceKind}
                  sourceFieldType={editingEdgeSourceFieldType}
                  targetFieldType={editingEdgeTargetFieldType}
                />
              ) : (
                <InspectorPanel
                  node={editingNode}
                  fieldTypes={fieldTypes}
                  optionSources={optionSources}
                  attachments={attachments}
                  problems={problems}
                  onChange={onNodeDataChange}
                  onClose={() => setEditingNodeId(null)}
                  flowId={flowId}
                  conditionCounts={editingNodeConditionCounts}
                  savedConfig={
                    graphData?.graph?.nodes?.find((n) => n.id === editingNodeId)?.data?.config as
                      | Record<string, unknown>
                      | undefined
                  }
                  availableFields={nodes
                    .filter((n) => n.type === 'field' && (n.data?.field_id as string))
                    .map((n) => ({
                      field_id: n.data?.field_id as string,
                      label: (n.data?.label as string) || (n.data?.field_id as string),
                    }))}
                />
              )}
            </div>
          </ResizableSidePanel>
        )}
      </div>

      {/* ── Confirmation dialog for node/edge deletion ── */}
      <ConfirmDialog
        open={pendingDelete !== null}
        onOpenChange={(open) => {
          if (!open) setPendingDelete(null);
        }}
        title={
          pendingDelete?.kind === 'node'
            ? pendingDelete.nodeKind === 'section'
              ? 'Delete section'
              : pendingDelete.nodeKind === 'note'
                ? 'Delete note'
                : 'Delete field'
            : 'Delete connection'
        }
        description={`Are you sure you want to delete ${pendingDelete?.label ?? 'this item'}? This cannot be undone.`}
        confirmLabel="Delete"
        variant="destructive"
        onConfirm={handleConfirmDelete}
      />
    </div>
  );
}
