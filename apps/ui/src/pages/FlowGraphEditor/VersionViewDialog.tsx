// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * VersionViewDialog - Readonly view of a specific flow version with navigation
 */
import { useState, useEffect, useCallback, useMemo } from 'react';
import { layerFlowGraph } from './layers';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import {
  Eye,
  Code2,
  Workflow,
  Copy,
  Check,
  ChevronLeft,
  ChevronRight,
  ChevronsLeft,
  ChevronsRight,
  GitCompare,
} from 'lucide-react';
import { toast } from 'sonner';
import { ReactFlow, Background, Controls, ReactFlowProvider } from '@xyflow/react';
import { apiToReactFlow } from './mapping';
import { ReadOnlySmartEdge } from './ReadOnlySmartEdge';
import { flowNodeTypes } from './nodeTypes';
import { TriggerNode } from './triggers/TriggerNode';
import { ProjectedTriggerEdge } from './triggers/ProjectedTriggerEdge';
import {
  buildTriggerProjection,
  EMPTY_TRIGGER_PROJECTION,
  findFlowCallers,
} from './triggers/projection';
import { useFlowTriggers } from './triggers/useFlowTriggers';
import { useFlows } from '@/lib/queries';
import { DiffViewer } from '../../components/DiffViewer';
import type { FlowGraphDefinition, FlowVersionSummary } from './types';
import { FLOW_MIN_ZOOM } from '@/lib/flowZoom';

interface VersionViewDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  version: number | null;
  versions: FlowVersionSummary[];
  flowId?: string;
  committedVersion?: number | null;
  onVersionChange: (version: number) => void;
  onLoadVersionDefinition: (
    version: number,
  ) => Promise<{ definition_json: Record<string, unknown> }>;
}

// Shared registry: keeps historical version previews rendering every node
// kind the editor knows (this map previously lagged behind and fell back to
// React Flow's default renderer for branch/loop/set_vars/pause nodes).
const nodeTypes = { ...flowNodeTypes, triggerNode: TriggerNode };

// Same read-only renderer as the run view: smart routing + manual waypoints, moved ports.
const edgeTypes = {
  default: ReadOnlySmartEdge,
  termination: ReadOnlySmartEdge,
  projected: ProjectedTriggerEdge,
};

export function VersionViewDialog({
  open,
  onOpenChange,
  version,
  versions,
  flowId,
  committedVersion = null,
  onVersionChange,
  onLoadVersionDefinition,
}: VersionViewDialogProps) {
  const [definition, setDefinition] = useState<Record<string, unknown> | null>(null);
  const [prevDefinition, setPrevDefinition] = useState<Record<string, unknown> | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [activeTab, setActiveTab] = useState('graph');

  // Sort versions by version number (descending - newest first)
  const sortedVersions = useMemo(() => {
    return [...versions].sort((a, b) => b.version - a.version);
  }, [versions]);

  // Find current index and navigation info
  const currentIndex = useMemo(() => {
    return sortedVersions.findIndex((v) => v.version === version);
  }, [sortedVersions, version]);

  const hasPrev = currentIndex < sortedVersions.length - 1;
  const hasNext = currentIndex > 0;
  const isFirst = currentIndex === sortedVersions.length - 1;
  const isLast = currentIndex === 0;

  // Get the previous version number (older version)
  const prevVersionNum = useMemo(() => {
    if (currentIndex >= 0 && currentIndex < sortedVersions.length - 1) {
      return sortedVersions[currentIndex + 1].version;
    }
    return null;
  }, [sortedVersions, currentIndex]);

  const loadVersion = useCallback(async () => {
    if (version === null) return;
    setIsLoading(true);
    setError(null);
    try {
      const result = await onLoadVersionDefinition(version);
      setDefinition(result.definition_json);

      // Also load previous version for diff
      if (prevVersionNum !== null) {
        try {
          const prevResult = await onLoadVersionDefinition(prevVersionNum);
          setPrevDefinition(prevResult.definition_json);
        } catch {
          setPrevDefinition(null);
        }
      } else {
        setPrevDefinition(null);
      }
    } catch (err) {
      console.error('Failed to load version:', err);
      setError(err instanceof Error ? err.message : 'Failed to load version');
    } finally {
      setIsLoading(false);
    }
  }, [version, prevVersionNum, onLoadVersionDefinition]);

  useEffect(() => {
    if (open && version !== null) {
      loadVersion();
    } else if (!open) {
      setDefinition(null);
      setPrevDefinition(null);
      setError(null);
    }
  }, [open, version, loadVersion]);

  const handleCopyJson = async () => {
    if (!definition) return;
    if (!window.isSecureContext || !navigator.clipboard?.writeText) {
      toast.error('Copy unavailable in this context. Use HTTPS/localhost and copy manually.');
      return;
    }

    try {
      await navigator.clipboard.writeText(JSON.stringify(definition, null, 2));
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Unknown clipboard error';
      toast.error(`Failed to copy to clipboard: ${message}`);
    }
  };

  // Navigation handlers
  const goToFirst = () => {
    if (sortedVersions.length > 0) {
      onVersionChange(sortedVersions[sortedVersions.length - 1].version);
    }
  };

  const goToPrev = () => {
    if (hasPrev) {
      onVersionChange(sortedVersions[currentIndex + 1].version);
    }
  };

  const goToNext = () => {
    if (hasNext) {
      onVersionChange(sortedVersions[currentIndex - 1].version);
    }
  };

  const goToLast = () => {
    if (sortedVersions.length > 0) {
      onVersionChange(sortedVersions[0].version);
    }
  };

  // Convert API definition to React Flow format for preview
  const { nodes, edges } = useMemo(
    () =>
      definition?.graph
        ? apiToReactFlow(definition.graph as FlowGraphDefinition)
        : { nodes: [], edges: [] },
    [definition],
  );

  // Triggers applicable to THIS version (pinned to it, or unpinned when it is
  // the current committed version) — display-only, no interaction.
  const { schedules, webhooks } = useFlowTriggers(flowId, open);
  const { data: allFlows } = useFlows();
  // Name-based flow.run references resolve by name; take it from the cached
  // list rather than threading another prop through the history drawer.
  const previewFlow = allFlows?.find((flow) => flow.id === flowId);
  const previewFlowName = previewFlow?.name;
  const previewManualRunsEnabled = previewFlow?.manual_runs_enabled ?? true;
  const triggerProjection = useMemo(() => {
    if (!flowId || version == null) return EMPTY_TRIGGER_PROJECTION;
    const startNode = nodes.find(
      (node) => (node.data as { type?: string } | undefined)?.type === 'start',
    );
    if (!startNode) return EMPTY_TRIGGER_PROJECTION;
    const projection = buildTriggerProjection({
      flowId,
      schedules,
      webhooks,
      committedVersion,
      viewVersion: version,
      callers: findFlowCallers(allFlows ?? [], flowId, previewFlowName),
      manualRunsEnabled: previewManualRunsEnabled,
      startPosition: startNode.position,
      startNodeId: startNode.id,
      selectedTriggerId: null,
    });
    return {
      ...projection,
      nodes: projection.nodes.map((node) => ({ ...node, selectable: false })),
    };
  }, [
    flowId,
    version,
    nodes,
    schedules,
    webhooks,
    committedVersion,
    allFlows,
    previewFlowName,
    previewManualRunsEnabled,
  ]);

  const { nodes: displayNodes, edges: displayEdges } = useMemo(
    () =>
      layerFlowGraph(
        [...nodes, ...(triggerProjection.nodes as typeof nodes)],
        [...edges, ...(triggerProjection.edges as typeof edges)],
      ),
    [nodes, edges, triggerProjection.nodes, triggerProjection.edges],
  );

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-[95vw]! w-[800px] h-[90vh] overflow-hidden flex flex-col">
        <DialogHeader className="shrink-0 pr-8">
          <div className="flex items-center justify-between">
            <DialogTitle className="flex items-center gap-2">
              <Eye className="w-5 h-5" />
              Version {version} - Readonly View
            </DialogTitle>

            {/* Version navigation controls */}
            <div className="flex items-center gap-1">
              <Button
                variant="ghost"
                size="icon"
                className="h-8 w-8"
                onClick={goToFirst}
                disabled={isFirst || isLoading}
                title="First version"
              >
                <ChevronsLeft className="w-4 h-4" />
              </Button>
              <Button
                variant="ghost"
                size="icon"
                className="h-8 w-8"
                onClick={goToPrev}
                disabled={!hasPrev || isLoading}
                title="Previous version"
              >
                <ChevronLeft className="w-4 h-4" />
              </Button>
              <span className="px-2 text-sm text-muted-foreground min-w-20 text-center">
                {currentIndex >= 0
                  ? `${sortedVersions.length - currentIndex} of ${sortedVersions.length}`
                  : '-'}
              </span>
              <Button
                variant="ghost"
                size="icon"
                className="h-8 w-8"
                onClick={goToNext}
                disabled={!hasNext || isLoading}
                title="Next version"
              >
                <ChevronRight className="w-4 h-4" />
              </Button>
              <Button
                variant="ghost"
                size="icon"
                className="h-8 w-8"
                onClick={goToLast}
                disabled={isLast || isLoading}
                title="Latest version"
              >
                <ChevronsRight className="w-4 h-4" />
              </Button>
            </div>
          </div>
          <DialogDescription className="text-xs">
            Preview flow definition for this version
          </DialogDescription>
        </DialogHeader>

        {isLoading && (
          <div className="flex-1 flex items-center justify-center text-muted-foreground">
            Loading version...
          </div>
        )}

        {error && (
          <div className="flex-1 flex flex-col items-center justify-center text-destructive gap-2">
            <span className="text-sm">{error}</span>
            <Button variant="outline" size="sm" onClick={loadVersion}>
              Retry
            </Button>
          </div>
        )}

        {definition && !isLoading && !error && (
          <Tabs
            value={activeTab}
            onValueChange={setActiveTab}
            className="flex-1 overflow-hidden flex flex-col min-h-0"
          >
            <TabsList className="shrink-0">
              <TabsTrigger value="graph" className="gap-1.5">
                <Workflow className="w-4 h-4" />
                Graph View
              </TabsTrigger>
              <TabsTrigger value="json" className="gap-1.5">
                <Code2 className="w-4 h-4" />
                JSON
              </TabsTrigger>
              <TabsTrigger value="diff" className="gap-1.5" disabled={!prevDefinition}>
                <GitCompare className="w-4 h-4" />
                Diff from v{prevVersionNum ?? '-'}
              </TabsTrigger>
            </TabsList>

            <TabsContent value="graph" className="flex-1 overflow-hidden mt-2 min-h-0">
              <div className="h-full border rounded-lg overflow-hidden bg-background">
                <ReactFlowProvider>
                  <ReactFlow
                    zIndexMode="manual"
                    nodes={displayNodes}
                    edges={displayEdges}
                    nodeTypes={nodeTypes}
                    edgeTypes={edgeTypes}
                    nodesDraggable={false}
                    nodesConnectable={false}
                    elementsSelectable={false}
                    panOnDrag={true}
                    zoomOnScroll={true}
                    fitView
                    fitViewOptions={{ padding: 0.2 }}
                    minZoom={FLOW_MIN_ZOOM}
                    proOptions={{ hideAttribution: true }}
                  >
                    <Background />
                    <Controls showInteractive={false} />
                  </ReactFlow>
                </ReactFlowProvider>
              </div>
            </TabsContent>

            <TabsContent value="json" className="flex-1 overflow-hidden mt-2 min-h-0">
              <div className="h-full flex flex-col min-h-0">
                <div className="flex justify-end mb-2 shrink-0">
                  <Button variant="outline" size="sm" onClick={handleCopyJson}>
                    {copied ? (
                      <>
                        <Check className="w-4 h-4 mr-1.5" />
                        Copied
                      </>
                    ) : (
                      <>
                        <Copy className="w-4 h-4 mr-1.5" />
                        Copy JSON
                      </>
                    )}
                  </Button>
                </div>
                <div className="flex-1 overflow-auto border rounded-lg bg-muted/30 p-3 min-h-0">
                  <pre className="text-xs font-mono whitespace-pre">
                    {JSON.stringify(definition, null, 2)}
                  </pre>
                </div>
              </div>
            </TabsContent>

            <TabsContent value="diff" className="flex-1 overflow-hidden mt-2 min-h-0">
              {prevDefinition ? (
                <DiffViewer
                  beforeText={JSON.stringify(prevDefinition, null, 2)}
                  afterText={JSON.stringify(definition, null, 2)}
                  beforeTitle={`Version ${prevVersionNum}`}
                  afterTitle={`Version ${version}`}
                  artifactName="Flow Definition"
                />
              ) : (
                <div className="flex-1 flex items-center justify-center text-muted-foreground">
                  No previous version to compare
                </div>
              )}
            </TabsContent>
          </Tabs>
        )}
      </DialogContent>
    </Dialog>
  );
}
