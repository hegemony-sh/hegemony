// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * HistoryDrawer - Compact dialog for viewing and restoring flow versions
 */
import { useCallback, useEffect, useState } from 'react';
import { usePermissions } from '@/auth';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip';
import { History, RotateCcw, Check, AlertCircle, GitCompare, Play, Eye } from 'lucide-react';
import type { FlowVersionSummary, FlowVersionComparison } from './types';
import { VersionCompareDialog } from './VersionCompareDialog';
import { VersionViewDialog } from './VersionViewDialog';

interface HistoryDrawerProps {
  flowId?: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  currentVersion: number | null | undefined;
  onLoadVersions: () => Promise<FlowVersionSummary[]>;
  onRestoreVersion: (version: number) => Promise<void>;
  onCompareVersions?: (fromVersion: number, toVersion: number) => Promise<FlowVersionComparison>;
  onRunVersion?: (version: number) => void;
  onLoadVersionDefinition?: (
    version: number,
  ) => Promise<{ definition_json: Record<string, unknown> }>;
}

export function HistoryDrawer({
  flowId,
  open,
  onOpenChange,
  currentVersion,
  onLoadVersions,
  onRestoreVersion,
  onCompareVersions,
  onRunVersion,
  onLoadVersionDefinition,
}: HistoryDrawerProps) {
  const [versions, setVersions] = useState<FlowVersionSummary[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [restoringVersion, setRestoringVersion] = useState<number | null>(null);
  const [showCompareDialog, setShowCompareDialog] = useState(false);
  const [viewingVersion, setViewingVersion] = useState<number | null>(null);
  // Loading a version into the draft is flow building (editor). can() fails
  // open while the capabilities load, so the action waits for the answer.
  const { can, isLoading: permissionsLoading } = usePermissions();
  const canRestore = !permissionsLoading && can('POST', '/flows/{flow_id}/restore/{version}');

  const loadVersions = useCallback(async () => {
    setIsLoading(true);
    setError(null);
    try {
      const loadedVersions = await onLoadVersions();
      setVersions(loadedVersions);
    } catch (err) {
      console.error('Failed to load versions:', err);
      setError(err instanceof Error ? err.message : 'Failed to load versions');
    } finally {
      setIsLoading(false);
    }
  }, [onLoadVersions]);

  useEffect(() => {
    if (open) {
      loadVersions();
    }
  }, [open, loadVersions]);

  const handleRestore = async (version: number) => {
    setRestoringVersion(version);
    try {
      await onRestoreVersion(version);
      onOpenChange(false);
    } finally {
      setRestoringVersion(null);
    }
  };

  const formatDate = (dateStr: string) => {
    const date = new Date(dateStr);
    return date.toLocaleString(undefined, {
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg max-h-[70vh] overflow-hidden flex flex-col">
        <DialogHeader className="pb-2 pr-8">
          <div className="flex items-center justify-between">
            <DialogTitle className="flex items-center gap-2">
              <History className="w-5 h-5" />
              Version History
            </DialogTitle>
            {onCompareVersions && versions.length >= 2 && (
              <Button variant="outline" size="sm" onClick={() => setShowCompareDialog(true)}>
                <GitCompare className="w-4 h-4 mr-1.5" />
                Compare
              </Button>
            )}
          </div>
          <DialogDescription className="text-xs">
            View, run, or restore previous versions
          </DialogDescription>
        </DialogHeader>

        <div className="flex-1 overflow-y-auto">
          {isLoading ? (
            <div className="flex items-center justify-center h-24 text-muted-foreground text-sm">
              Loading versions...
            </div>
          ) : error ? (
            <div className="flex flex-col items-center justify-center h-24 text-destructive gap-2">
              <AlertCircle className="w-5 h-5" />
              <span className="text-sm">{error}</span>
              <Button variant="outline" size="sm" onClick={loadVersions}>
                Retry
              </Button>
            </div>
          ) : versions.length === 0 ? (
            <div className="flex items-center justify-center h-24 text-muted-foreground text-sm">
              No committed versions yet
            </div>
          ) : (
            <TooltipProvider delayDuration={300}>
              <div className="space-y-1">
                {versions.map((version) => (
                  <div
                    key={version.version}
                    className={`flex items-center gap-2 px-2 py-1.5 rounded-md transition-colors ${
                      version.version === currentVersion
                        ? 'bg-primary/10 border border-primary/30'
                        : 'hover:bg-muted/50'
                    }`}
                  >
                    {/* Version info */}
                    <div className="flex-1 min-w-0">
                      <div className="flex items-center gap-1.5">
                        <span className="font-mono text-sm font-medium">v{version.version}</span>
                        {version.version === currentVersion && (
                          <Check className="w-3 h-3 text-primary" />
                        )}
                        <span className="text-xs text-muted-foreground">
                          {formatDate(version.createdAt)}
                        </span>
                      </div>
                      {version.message && (
                        <p className="text-xs text-muted-foreground truncate">{version.message}</p>
                      )}
                    </div>

                    {/* Action buttons */}
                    <div className="flex items-center gap-0.5 shrink-0">
                      {onLoadVersionDefinition && (
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <Button
                              variant="ghost"
                              size="icon"
                              className="h-7 w-7"
                              onClick={() => setViewingVersion(version.version)}
                            >
                              <Eye className="w-3.5 h-3.5" />
                            </Button>
                          </TooltipTrigger>
                          <TooltipContent side="bottom">View</TooltipContent>
                        </Tooltip>
                      )}
                      {onRunVersion && (
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <Button
                              variant="ghost"
                              size="icon"
                              className="h-7 w-7"
                              onClick={() => onRunVersion(version.version)}
                            >
                              <Play className="w-3.5 h-3.5" />
                            </Button>
                          </TooltipTrigger>
                          <TooltipContent side="bottom">Run</TooltipContent>
                        </Tooltip>
                      )}
                      {canRestore && version.version !== currentVersion && (
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <Button
                              variant="ghost"
                              size="icon"
                              className="h-7 w-7"
                              onClick={() => handleRestore(version.version)}
                              disabled={restoringVersion !== null}
                            >
                              <RotateCcw
                                className={`w-3.5 h-3.5 ${restoringVersion === version.version ? 'animate-spin' : ''}`}
                              />
                            </Button>
                          </TooltipTrigger>
                          <TooltipContent side="bottom">Restore to draft</TooltipContent>
                        </Tooltip>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            </TooltipProvider>
          )}
        </div>
      </DialogContent>

      {/* Full diff comparison dialog */}
      {onCompareVersions && (
        <VersionCompareDialog
          open={showCompareDialog}
          onOpenChange={setShowCompareDialog}
          versions={versions}
          onCompareVersions={onCompareVersions}
        />
      )}

      {/* Version view dialog */}
      {onLoadVersionDefinition && (
        <VersionViewDialog
          open={viewingVersion !== null}
          onOpenChange={(isOpen: boolean) => !isOpen && setViewingVersion(null)}
          version={viewingVersion}
          versions={versions}
          flowId={flowId}
          committedVersion={currentVersion ?? null}
          onVersionChange={setViewingVersion}
          onLoadVersionDefinition={onLoadVersionDefinition}
        />
      )}
    </Dialog>
  );
}
