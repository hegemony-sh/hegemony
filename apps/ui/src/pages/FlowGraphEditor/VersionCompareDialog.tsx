// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * VersionCompareDialog - Full diff view dialog for comparing two flow versions
 */
import { useState, useEffect, useCallback } from 'react';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { GitCompare, Plus, Minus, RefreshCw, ArrowRight } from 'lucide-react';
import { DiffViewer } from '../../components/DiffViewer';
import type { FlowVersionSummary, FlowVersionComparison } from './types';

interface VersionCompareDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  versions: FlowVersionSummary[];
  onCompareVersions: (fromVersion: number, toVersion: number) => Promise<FlowVersionComparison>;
  initialFromVersion?: number;
  initialToVersion?: number;
}

export function VersionCompareDialog({
  open,
  onOpenChange,
  versions,
  onCompareVersions,
  initialFromVersion,
  initialToVersion,
}: VersionCompareDialogProps) {
  const [fromVersion, setFromVersion] = useState<number | null>(initialFromVersion ?? null);
  const [toVersion, setToVersion] = useState<number | null>(initialToVersion ?? null);
  const [comparison, setComparison] = useState<FlowVersionComparison | null>(null);
  const [isComparing, setIsComparing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Reset state when dialog opens
  useEffect(() => {
    if (open) {
      setFromVersion(initialFromVersion ?? (versions.length >= 2 ? versions[1].version : null));
      setToVersion(initialToVersion ?? (versions.length >= 1 ? versions[0].version : null));
      setComparison(null);
      setError(null);
    }
  }, [open, versions, initialFromVersion, initialToVersion]);

  const handleCompare = useCallback(async () => {
    if (fromVersion === null || toVersion === null) return;
    setIsComparing(true);
    setError(null);
    try {
      const result = await onCompareVersions(fromVersion, toVersion);
      setComparison(result);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to compare versions');
      setComparison(null);
    } finally {
      setIsComparing(false);
    }
  }, [fromVersion, toVersion, onCompareVersions]);

  // Auto-compare when both versions are selected
  useEffect(() => {
    if (open && fromVersion !== null && toVersion !== null && fromVersion !== toVersion) {
      handleCompare();
    }
  }, [open, fromVersion, toVersion, handleCompare]);

  const swapVersions = () => {
    const temp = fromVersion;
    setFromVersion(toVersion);
    setToVersion(temp);
  };

  const hasChanges =
    comparison &&
    (comparison.added_nodes.length > 0 ||
      comparison.removed_nodes.length > 0 ||
      comparison.modified_nodes.length > 0 ||
      comparison.added_edges.length > 0 ||
      comparison.removed_edges.length > 0);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="!max-w-[95vw] w-[800px] h-[90vh] overflow-hidden flex flex-col">
        <DialogHeader className="pr-8 shrink-0">
          <DialogTitle className="flex items-center gap-2">
            <GitCompare className="w-5 h-5" />
            Compare Versions
          </DialogTitle>
          <DialogDescription>Select two versions to compare their differences</DialogDescription>
        </DialogHeader>

        {/* Version selectors */}
        <div className="flex items-center gap-4 py-3 px-1">
          <div className="flex-1">
            <label className="text-sm text-muted-foreground mb-1.5 block">From (older)</label>
            <Select
              value={fromVersion?.toString() ?? ''}
              onValueChange={(v) => setFromVersion(parseInt(v, 10))}
            >
              <SelectTrigger>
                <SelectValue placeholder="Select version" />
              </SelectTrigger>
              <SelectContent>
                {versions.map((v) => (
                  <SelectItem
                    key={v.version}
                    value={v.version.toString()}
                    disabled={v.version === toVersion}
                  >
                    v{v.version} - {v.message || 'No message'}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          <Button
            variant="ghost"
            size="icon"
            onClick={swapVersions}
            className="mt-6"
            title="Swap versions"
          >
            <RefreshCw className="w-4 h-4" />
          </Button>

          <div className="flex-1">
            <label className="text-sm text-muted-foreground mb-1.5 block">To (newer)</label>
            <Select
              value={toVersion?.toString() ?? ''}
              onValueChange={(v) => setToVersion(parseInt(v, 10))}
            >
              <SelectTrigger>
                <SelectValue placeholder="Select version" />
              </SelectTrigger>
              <SelectContent>
                {versions.map((v) => (
                  <SelectItem
                    key={v.version}
                    value={v.version.toString()}
                    disabled={v.version === fromVersion}
                  >
                    v{v.version} - {v.message || 'No message'}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
        </div>

        {/* Loading state */}
        {isComparing && (
          <div className="flex items-center justify-center py-8 text-muted-foreground">
            <RefreshCw className="w-5 h-5 animate-spin mr-2" />
            Comparing versions...
          </div>
        )}

        {/* Error state */}
        {error && (
          <div className="p-4 bg-destructive/10 border border-destructive/30 rounded-lg text-destructive text-sm">
            {error}
          </div>
        )}

        {/* Comparison results */}
        {comparison && !isComparing && (
          <div className="flex-1 overflow-hidden flex flex-col gap-4">
            {/* Summary */}
            <div className="p-4 bg-muted/30 rounded-lg border shrink-0">
              <div className="text-sm font-medium mb-3 flex items-center gap-2">
                v{comparison.from_version}
                <ArrowRight className="w-4 h-4 text-muted-foreground" />v{comparison.to_version}
              </div>

              {!hasChanges ? (
                <div className="text-sm text-muted-foreground">
                  No differences found between these versions
                </div>
              ) : (
                <div className="grid grid-cols-2 md:grid-cols-5 gap-4 text-sm">
                  <div className="flex items-center gap-2">
                    <Plus className="w-4 h-4 text-green-600" />
                    <span className="text-green-600 font-medium">
                      {comparison.added_nodes.length} nodes added
                    </span>
                  </div>
                  <div className="flex items-center gap-2">
                    <Minus className="w-4 h-4 text-red-600" />
                    <span className="text-red-600 font-medium">
                      {comparison.removed_nodes.length} nodes removed
                    </span>
                  </div>
                  <div className="flex items-center gap-2">
                    <RefreshCw className="w-4 h-4 text-amber-600" />
                    <span className="text-amber-600 font-medium">
                      {comparison.modified_nodes.length} nodes modified
                    </span>
                  </div>
                  <div className="flex items-center gap-2">
                    <Plus className="w-4 h-4 text-blue-600" />
                    <span className="text-blue-600 font-medium">
                      {comparison.added_edges.length} edges added
                    </span>
                  </div>
                  <div className="flex items-center gap-2">
                    <Minus className="w-4 h-4 text-blue-600" />
                    <span className="text-blue-600 font-medium">
                      {comparison.removed_edges.length} edges removed
                    </span>
                  </div>
                </div>
              )}

              {/* Node details */}
              {(comparison.added_nodes.length > 0 ||
                comparison.removed_nodes.length > 0 ||
                comparison.modified_nodes.length > 0) && (
                <div className="mt-3 pt-3 border-t border-border grid grid-cols-1 md:grid-cols-3 gap-3 text-xs">
                  {comparison.added_nodes.length > 0 && (
                    <div>
                      <span className="font-medium text-green-600">Added:</span>
                      <span className="ml-1 text-muted-foreground">
                        {comparison.added_nodes.join(', ')}
                      </span>
                    </div>
                  )}
                  {comparison.removed_nodes.length > 0 && (
                    <div>
                      <span className="font-medium text-red-600">Removed:</span>
                      <span className="ml-1 text-muted-foreground">
                        {comparison.removed_nodes.join(', ')}
                      </span>
                    </div>
                  )}
                  {comparison.modified_nodes.length > 0 && (
                    <div>
                      <span className="font-medium text-amber-600">Modified:</span>
                      <span className="ml-1 text-muted-foreground">
                        {comparison.modified_nodes.join(', ')}
                      </span>
                    </div>
                  )}
                </div>
              )}
            </div>

            {/* JSON Diff Viewer */}
            <div className="flex-1 overflow-auto min-h-0">
              <DiffViewer
                beforeText={JSON.stringify(comparison.from_definition, null, 2)}
                afterText={JSON.stringify(comparison.to_definition, null, 2)}
                beforeTitle={`Version ${comparison.from_version}`}
                afterTitle={`Version ${comparison.to_version}`}
                artifactName="Flow Definition"
              />
            </div>
          </div>
        )}

        {/* Empty state */}
        {!comparison && !isComparing && !error && (
          <div className="flex-1 flex items-center justify-center text-muted-foreground">
            Select two versions to compare
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}
