// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FlowEditorShell — Shared shell for flow editor pages (edit + new).
 *
 * Provides: PageHeader, Graph|Files|Settings tab bar.
 * Used by FlowGraphPage for both edit and create routes.
 */
import { useEffect, useState, type ReactNode } from 'react';
import { Loader2 } from 'lucide-react';

import { ConfirmDialog } from '@/components/ConfirmDialog';
import { PageHeader } from '@/layout/PageHeader';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { cn } from '@/lib/utils';

export type FlowEditorTab = 'graph' | 'files' | 'settings' | 'yaml' | 'git' | 'form';

interface FlowEditorShellProps {
  /** The flow's name row in the header - an inline editor, not plain text */
  nameContent: ReactNode;
  /**
   * Blocks the editor until the flow exists. When set, this replaces the tab
   * bar and tab bodies; the bodies stay mounted (hidden) so the graph editor
   * keeps feeding its settings and versioning state to the page.
   */
  gateContent?: ReactNode;
  /** Whether this is a new (unsaved) flow */
  isNew?: boolean;
  /** Saving indicator */
  saving?: boolean;
  /**
   * Keep the current tab: while a YAML apply saves and the page reloads,
   * edits in another tab would be replaced by the reload.
   */
  lockTab?: boolean;
  /** Error message for banner */
  error?: string | null;
  /** Extra content to render in the header actions area */
  headerActions?: ReactNode;
  /** Actions aligned on the right side of the tab row */
  tabActions?: ReactNode;
  /** Whether the active file has unsaved changes that must be acknowledged before leaving */
  hasUnsavedFileChanges?: boolean;
  /** Discard current unsaved file changes when the user confirms navigation */
  onDiscardFileChanges?: () => void | Promise<void>;
  /** Tab content */
  graphContent: ReactNode;
  filesContent: ReactNode;
  settingsContent: ReactNode;
  /** Optional YAML preview tab content — tab only shown when provided */
  yamlContent?: ReactNode;
  /** Optional Git tab content — tab only shown when provided */
  gitContent?: ReactNode;
  /** Optional Form Interface Builder tab — tab only shown when provided */
  formContent?: ReactNode;
  /** Override the header back link (defaults to Flows list) */
  backTo?: { label: string; to: string };
}

export function FlowEditorShell({
  nameContent,
  gateContent,
  isNew = false,
  saving = false,
  lockTab = false,
  error,
  headerActions,
  tabActions,
  hasUnsavedFileChanges = false,
  onDiscardFileChanges,
  graphContent,
  filesContent,
  settingsContent,
  yamlContent,
  gitContent,
  formContent,
  backTo,
}: FlowEditorShellProps) {
  const [activeTab, setActiveTab] = useState<FlowEditorTab>('graph');
  const [pendingTab, setPendingTab] = useState<FlowEditorTab | null>(null);

  // Fall back to 'graph' if current tab becomes unavailable (e.g. git/yaml tab removed)
  useEffect(() => {
    if (activeTab === 'git' && gitContent == null) {
      setActiveTab('graph');
    }
    if (activeTab === 'yaml' && yamlContent == null) {
      setActiveTab('graph');
    }
    if (activeTab === 'form' && formContent == null) {
      setActiveTab('graph');
    }
  }, [activeTab, gitContent, yamlContent, formContent]);

  const handleTabChange = (nextTab: string) => {
    const targetTab = nextTab as FlowEditorTab;
    if (targetTab === activeTab || lockTab) return;

    if (activeTab === 'files' && hasUnsavedFileChanges) {
      setPendingTab(targetTab);
      return;
    }

    setActiveTab(targetTab);
  };

  const handleDiscardAndSwitchTab = async () => {
    const targetTab = pendingTab;
    if (!targetTab) return;
    await onDiscardFileChanges?.();
    setPendingTab(null);
    setActiveTab(targetTab);
  };

  return (
    <div className="flex flex-col -m-8" style={{ height: 'calc(100vh - 0rem)' }}>
      {/* Header (no frame) */}
      <div className="px-6 pt-6">
        <PageHeader
          titleEntity="Flow"
          titleAction={isNew ? 'New' : 'Edit'}
          itemContent={nameContent}
          backTo={backTo ?? { label: 'Flows', to: '/flows' }}
          className="mb-0"
        >
          <div className="flex items-center gap-2">
            {saving && (
              <div className="flex items-center gap-2 text-muted-foreground">
                <Loader2 className="w-4 h-4 animate-spin" />
                <span className="text-sm">{isNew ? 'Creating...' : 'Saving...'}</span>
              </div>
            )}
            {headerActions}
          </div>
        </PageHeader>
      </div>

      {/* Error banner */}
      {error && (
        <div className="mx-6 mt-4 bg-destructive/10 text-destructive px-4 py-3 rounded-lg">
          {error}
        </div>
      )}

      {/* Framed editor area */}
      <div className="mx-6 mt-3 mb-6 flex-1 min-h-0 rounded-lg border bg-background overflow-hidden flex flex-col">
        {gateContent != null && <div className="flex-1 min-h-0 overflow-auto">{gateContent}</div>}
        <Tabs
          value={activeTab}
          onValueChange={handleTabChange}
          className={cn('flex flex-col flex-1 min-h-0', gateContent != null && 'hidden')}
        >
          {/* Tab bar */}
          <div className="border-b bg-muted/20 px-4 py-2">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <TabsList className="h-auto rounded-none bg-transparent p-0">
                <TabsTrigger
                  value="graph"
                  className="rounded-md border border-transparent px-4 py-1.5 data-[state=active]:border-border data-[state=active]:bg-background data-[state=active]:shadow-sm"
                >
                  Graph
                </TabsTrigger>
                {formContent != null && (
                  <TabsTrigger
                    value="form"
                    className="rounded-md border border-transparent px-4 py-1.5 data-[state=active]:border-border data-[state=active]:bg-background data-[state=active]:shadow-sm"
                  >
                    Form
                  </TabsTrigger>
                )}
                <TabsTrigger
                  value="files"
                  className="rounded-md border border-transparent px-4 py-1.5 data-[state=active]:border-border data-[state=active]:bg-background data-[state=active]:shadow-sm"
                >
                  Files
                </TabsTrigger>
                <TabsTrigger
                  value="settings"
                  className="rounded-md border border-transparent px-4 py-1.5 data-[state=active]:border-border data-[state=active]:bg-background data-[state=active]:shadow-sm"
                >
                  Settings
                </TabsTrigger>
                {yamlContent != null && (
                  <TabsTrigger
                    value="yaml"
                    className="rounded-md border border-transparent px-4 py-1.5 data-[state=active]:border-border data-[state=active]:bg-background data-[state=active]:shadow-sm"
                  >
                    YAML
                  </TabsTrigger>
                )}
                {gitContent != null && (
                  <TabsTrigger
                    value="git"
                    className="rounded-md border border-transparent px-4 py-1.5 data-[state=active]:border-border data-[state=active]:bg-background data-[state=active]:shadow-sm"
                  >
                    Git
                  </TabsTrigger>
                )}
              </TabsList>
              {tabActions ? <div className="flex items-center gap-2">{tabActions}</div> : null}
            </div>
          </div>

          {/* Keep all tab contents mounted so settings remain live while switching tabs */}
          <div className="flex-1 min-h-0">
            <TabsContent
              value="graph"
              forceMount
              className="mt-0 h-full data-[state=inactive]:hidden"
            >
              {graphContent}
            </TabsContent>
            <TabsContent
              value="files"
              forceMount
              className="mt-0 h-full data-[state=inactive]:hidden"
            >
              {filesContent}
            </TabsContent>
            <TabsContent
              value="settings"
              forceMount
              className="mt-0 h-full data-[state=inactive]:hidden"
            >
              {settingsContent}
            </TabsContent>
            {yamlContent != null && (
              <TabsContent
                value="yaml"
                forceMount
                className="mt-0 h-full data-[state=inactive]:hidden"
              >
                {yamlContent}
              </TabsContent>
            )}
            {gitContent != null && (
              <TabsContent
                value="git"
                forceMount
                className="mt-0 h-full data-[state=inactive]:hidden"
              >
                {gitContent}
              </TabsContent>
            )}
            {formContent != null && (
              <TabsContent
                value="form"
                forceMount
                className="mt-0 h-full data-[state=inactive]:hidden overflow-hidden"
              >
                {formContent}
              </TabsContent>
            )}
          </div>
        </Tabs>
      </div>

      <ConfirmDialog
        open={pendingTab !== null}
        onOpenChange={(open) => {
          if (!open) setPendingTab(null);
        }}
        title="Discard unsaved changes?"
        description={
          pendingTab
            ? `You have unsaved changes in the current file. Discard them and switch to the ${pendingTab} tab?`
            : 'You have unsaved changes in the current file.'
        }
        confirmLabel="Discard changes"
        cancelLabel="Stay on file"
        variant="destructive"
        onConfirm={handleDiscardAndSwitchTab}
      />
    </div>
  );
}
