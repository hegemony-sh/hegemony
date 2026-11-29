// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * VersioningToolbar - Toolbar for flow versioning (draft/commit workflow)
 */
import { useState } from 'react';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { Save, GitCommit, History, RotateCcw, AlertCircle, CheckCircle2 } from 'lucide-react';
import type { FlowVersioningInfo, FlowVersionSummary, FlowVersionComparison } from './types';
import { CommitDialog } from './CommitDialog';
import { HistoryDrawer } from './HistoryDrawer';

interface VersioningToolbarProps {
  flowId?: string;
  versioningInfo?: FlowVersioningInfo;
  hasUnsavedChanges: boolean;
  hasDraftChanges: boolean;
  onSaveDraft: () => Promise<void>;
  onCommit: (message: string) => Promise<void>;
  onRevertDraft: () => Promise<void>;
  onRestoreVersion: (version: number) => Promise<void>;
  onLoadVersions: () => Promise<FlowVersionSummary[]>;
  onCompareVersions?: (fromVersion: number, toVersion: number) => Promise<FlowVersionComparison>;
  onRunVersion?: (version: number) => void;
  onLoadVersionDefinition?: (
    version: number,
  ) => Promise<{ definition_json: Record<string, unknown> }>;
  gitRepoName?: string;
  gitBranch?: string;
}

export function VersioningToolbar({
  flowId,
  versioningInfo,
  hasUnsavedChanges,
  hasDraftChanges,
  onSaveDraft,
  onCommit,
  onRevertDraft,
  onRestoreVersion,
  onLoadVersions,
  onCompareVersions,
  onRunVersion,
  onLoadVersionDefinition,
  gitRepoName,
  gitBranch,
}: VersioningToolbarProps) {
  const [commitDialogOpen, setCommitDialogOpen] = useState(false);
  const [historyDrawerOpen, setHistoryDrawerOpen] = useState(false);
  const [revertDialogOpen, setRevertDialogOpen] = useState(false);
  const [isSaving, setIsSaving] = useState(false);

  // The toolbar is only rendered for a flow that exists: an uncreated flow is
  // gated on its first save (see NewFlowGate), so there is no "new" case here.
  const committedVersion = versioningInfo?.committedVersion;
  const showDraftBadge = hasDraftChanges;
  const canSaveDraft = hasUnsavedChanges;
  const canCommit = hasDraftChanges;

  const handleSaveDraft = async () => {
    setIsSaving(true);
    try {
      await onSaveDraft();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to save draft');
    } finally {
      setIsSaving(false);
    }
  };

  const handleConfirmRevert = async () => {
    setRevertDialogOpen(false);
    try {
      await onRevertDraft();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to revert draft');
    }
  };

  const handleCommit = async (message: string) => {
    try {
      await onCommit(message);
      setCommitDialogOpen(false);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to commit version');
    }
  };

  return (
    <>
      <div className="flex items-center gap-2">
        {/* Version Status */}
        <div className="flex items-center gap-1.5 px-2 py-1 text-sm border-r pr-3 mr-1">
          {committedVersion ? (
            <>
              <CheckCircle2 className="w-4 h-4 text-green-500" />
              <span className="text-muted-foreground">v{committedVersion}</span>
            </>
          ) : (
            <>
              <AlertCircle className="w-4 h-4 text-amber-500" />
              <span className="text-muted-foreground">No commits</span>
            </>
          )}
          {showDraftBadge && (
            <span className="ml-1 px-1.5 py-0.5 text-xs bg-amber-100 text-amber-700 rounded">
              Draft
            </span>
          )}
        </div>

        {/* Save Draft Button */}
        <Button variant="outline" onClick={handleSaveDraft} disabled={isSaving || !canSaveDraft}>
          <Save className="w-4 h-4 mr-1" />
          {isSaving ? 'Saving...' : 'Save Draft'}
        </Button>

        {/* Commit Button */}
        <Button variant="default" onClick={() => setCommitDialogOpen(true)} disabled={!canCommit}>
          <GitCommit className="w-4 h-4 mr-1" />
          Commit
        </Button>

        {/* History Button */}
        <Button
          variant="outline"
          onClick={() => setHistoryDrawerOpen(true)}
          disabled={!committedVersion}
        >
          <History className="w-4 h-4 mr-1" />
          History
        </Button>

        {/* Revert Draft Button */}
        {hasDraftChanges && committedVersion && (
          <Button
            variant="ghost"
            onClick={() => setRevertDialogOpen(true)}
            className="text-muted-foreground hover:text-foreground"
          >
            <RotateCcw className="w-4 h-4 mr-1" />
            Revert
          </Button>
        )}
      </div>

      {/* Revert Confirmation Dialog */}
      <ConfirmDialog
        open={revertDialogOpen}
        onOpenChange={setRevertDialogOpen}
        title="Revert Draft Changes?"
        description="This will discard all unsaved changes and revert to the last committed version. This action cannot be undone."
        confirmLabel="Revert"
        variant="destructive"
        onConfirm={handleConfirmRevert}
      />

      {/* Commit Dialog */}
      <CommitDialog
        open={commitDialogOpen}
        onOpenChange={setCommitDialogOpen}
        nextVersion={(committedVersion || 0) + 1}
        onCommit={handleCommit}
        gitRepoName={gitRepoName}
        gitBranch={gitBranch}
      />

      {/* History Drawer */}
      <HistoryDrawer
        flowId={flowId}
        open={historyDrawerOpen}
        onOpenChange={setHistoryDrawerOpen}
        currentVersion={committedVersion}
        onLoadVersions={onLoadVersions}
        onRestoreVersion={onRestoreVersion}
        onCompareVersions={onCompareVersions}
        onRunVersion={onRunVersion}
        onLoadVersionDefinition={onLoadVersionDefinition}
      />
    </>
  );
}
