// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FlowDetail Page - Shows detailed view of a flow definition
 */
import { useMemo, useRef, useState } from 'react';
import { useParams, Link, useNavigate } from 'react-router-dom';
import { ArrowLeft, Copy, History, Pencil, Play, Trash2, RotateCcw } from 'lucide-react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';

import {
  getFlow,
  deleteFlow,
  duplicateFlow,
  restoreDeletedFlow,
  permanentDeleteFlow,
  listFlowAttachments,
  listFlowSubscriptions,
  getFlowAttachment,
  getFlowVersions,
  restoreFlowVersion,
  compareFlowVersions,
  getFlowVersion,
  getFlowDeleteConflictDetail,
} from '../api/client';
import { PageHeader } from '../layout/PageHeader';
import { Button } from '@/components/ui/button';
import { PermissionButton } from '@/components/PermissionButton';
import { EmptyState } from '@/components/EmptyState';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { ExecutionAffinityBadge } from '@/components/ExecutionAffinityBadge';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { ErrorBanner } from '@/components/ui/error-banner';
import { formatDateWithOffset } from '@/lib/formatters';
import {
  ATTACHMENTS_ROOT_DISPLAY_PATH,
  ATTACHMENTS_ROOT_TREE_PATH,
  buildAttachmentMountTree,
  formatAttachmentMountPath,
  type FileTreeNode,
} from '@/components/files/attachmentTree';
import { FileTree } from '@/components/files/FileTree';
import { CodeMirrorEditor } from '@/components/files/CodeMirrorEditor';
import { FlowGraphEditor } from './FlowGraphEditor';
import { HistoryDrawer } from './FlowGraphEditor/HistoryDrawer';
import { FlowGitPanel } from '@/components/git/FlowGitPanel';
import { GitSyncHistory } from '@/components/git/GitSyncHistory';
import { FlowYamlPreview } from '@/components/FlowYamlPreview';
import FlowDeleteBlockedAlert from '@/components/flows/FlowDeleteBlockedAlert';
import { TargetDeviceDefaultBadges } from '@/components/flow/TargetDeviceDefaultBadges';
import { RuntimeFormPreview } from './FlowInterfaceBuilder/RuntimeFormRenderer';
import { useInterfaceGraph } from '@/lib/queries';
import type {
  CompiledInterfaceContract,
  ExecutionAffinity,
  FlowDeleteConflictDetail,
} from '@/api/contract';
import type { FlowGraphDefinition } from './FlowGraphEditor/types';

function normalizeExecutionAffinity(value: unknown): ExecutionAffinity {
  if (typeof value !== 'string' || !value.trim()) {
    return 'distributed';
  }

  // Server payloads are runtime data; preserve unexpected strings so
  // ExecutionAffinityBadge can surface them as an unknown placement state.
  return value.trim() as ExecutionAffinity;
}

export default function FlowDetail() {
  const { flowId } = useParams<{ flowId: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const {
    data: flow,
    isLoading,
    error,
  } = useQuery({
    queryKey: ['flow', flowId],
    queryFn: () => getFlow(flowId!, { includeDeleted: true }),
    enabled: !!flowId,
  });

  const [actionError, setActionError] = useState<string | FlowDeleteConflictDetail | null>(null);
  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [showPermanentDeleteDialog, setShowPermanentDeleteDialog] = useState(false);
  const [showHistoryDrawer, setShowHistoryDrawer] = useState(false);
  const [selectedFilePath, setSelectedFilePath] = useState<string | null>(null);
  const [selectedFileContent, setSelectedFileContent] = useState('');
  const [selectedFileLoading, setSelectedFileLoading] = useState(false);
  const [selectedFileError, setSelectedFileError] = useState<string | null>(null);
  const latestPreviewRequestRef = useRef(0);

  const {
    data: attachments,
    error: attachmentsError,
    isPending: attachmentsLoading,
  } = useQuery({
    queryKey: ['flow-attachments', flowId],
    queryFn: () => listFlowAttachments(flowId!),
    enabled: !!flowId,
  });

  const {
    data: subscriptions,
    error: subscriptionsError,
    isPending: subscriptionsLoading,
    refetch: refetchSubscriptions,
  } = useQuery({
    queryKey: ['flow-subscriptions', flowId],
    queryFn: () => listFlowSubscriptions(flowId!),
    enabled: !!flowId,
  });

  const deleteMutation = useMutation({
    mutationFn: deleteFlow,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['flows'] });
      navigate('/flows');
    },
  });

  const permanentDeleteMutation = useMutation({
    mutationFn: permanentDeleteFlow,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['flows'] });
      navigate('/flows');
    },
  });

  const restoreMutation = useMutation({
    mutationFn: restoreDeletedFlow,
    onSuccess: (restored) => {
      queryClient.invalidateQueries({ queryKey: ['flows'] });
      queryClient.setQueryData(['flow', restored.id], restored);
      setActionError(null);
    },
  });

  const duplicateMutation = useMutation({
    mutationFn: duplicateFlow,
    onSuccess: (duplicated) => {
      queryClient.invalidateQueries({ queryKey: ['flows'] });
      navigate(`/flows/${duplicated.id}/edit`);
    },
  });

  const isDeleted = !!flow?.deleted_at;
  const {
    data: interfaceGraphData,
    isLoading: interfaceGraphLoading,
    error: interfaceGraphError,
  } = useInterfaceGraph(flowId);
  // Form parameters and targets both come from the compiled interface
  // contract fields, split by routing.
  const compiledContract = interfaceGraphData?.compiled_contract ?? null;
  const contractFields = compiledContract?.fields ?? {};
  const parameters = compiledContract
    ? Object.entries(contractFields).filter(([, field]) => field.routes_to !== 'related_targets')
    : [];
  const targetRoleFields = compiledContract
    ? Object.entries(contractFields).filter(([, field]) => field.routes_to === 'related_targets')
    : [];
  const targetRoles = targetRoleFields.map(([fieldId, field]) => ({
    role: field.role || fieldId,
    description: field.description || field.label,
    required: Boolean(field.required),
    multiple: Boolean(field.multiple),
  }));
  const stepTimeoutSeconds =
    typeof flow?.definition_json?.step_timeout_seconds === 'number'
      ? flow.definition_json.step_timeout_seconds
      : undefined;
  const executionAffinity = normalizeExecutionAffinity(flow?.definition_json?.execution_affinity);
  const executionWorker = (flow?.definition_json?.execution_worker as string | undefined) || '';
  const graphDefinition = (flow?.definition_json?.graph as FlowGraphDefinition | undefined) ?? {
    nodes: [],
    edges: [],
  };

  const attachmentTree = useMemo(() => buildAttachmentMountTree(attachments ?? []), [attachments]);
  const getAttachmentPreviewCopyPath = (node: FileTreeNode) =>
    node.path === ATTACHMENTS_ROOT_TREE_PATH
      ? ATTACHMENTS_ROOT_DISPLAY_PATH
      : formatAttachmentMountPath(node.path);
  // Counts stay absent until the data actually loads — rendering "0" while a
  // request is in flight or failed reads as "none configured", which is the
  // one thing the tab must not claim when the truth is unknown.
  const attachmentsCount = attachments?.length;
  const subscriptionsCount = subscriptions?.length;

  const subscriptionsByDestination = useMemo(() => {
    const grouped = new Map<string, { name: string; events: string[] }>();
    for (const subscription of subscriptions ?? []) {
      const key = subscription.destination_id;
      const current = grouped.get(key);
      if (current) {
        current.events.push(subscription.event);
      } else {
        grouped.set(key, {
          name: subscription.destination_name || subscription.destination_id,
          events: [subscription.event],
        });
      }
    }
    return grouped;
  }, [subscriptions]);

  const handleDelete = async () => {
    if (!flowId) return;
    try {
      setActionError(null);
      await deleteMutation.mutateAsync(flowId);
    } catch (err) {
      setActionError(
        getFlowDeleteConflictDetail(err) ??
          (err instanceof Error ? err.message : 'Failed to delete flow'),
      );
    }
  };

  const handlePermanentDelete = async () => {
    if (!flowId) return;
    try {
      setActionError(null);
      await permanentDeleteMutation.mutateAsync(flowId);
    } catch (err) {
      setActionError(
        getFlowDeleteConflictDetail(err) ??
          (err instanceof Error ? err.message : 'Failed to permanently delete flow'),
      );
    }
  };

  const handleRestore = async () => {
    if (!flowId) return;
    try {
      setActionError(null);
      await restoreMutation.mutateAsync(flowId);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to restore flow');
    }
  };

  const handleDuplicate = async () => {
    if (!flowId) return;
    try {
      setActionError(null);
      await duplicateMutation.mutateAsync(flowId);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to duplicate flow');
    }
  };

  const handleOpenFilePreview = async (attachmentId: string, path: string) => {
    if (!flowId) return;
    const requestId = latestPreviewRequestRef.current + 1;
    latestPreviewRequestRef.current = requestId;
    setSelectedFilePath(path);
    setSelectedFileError(null);
    setSelectedFileLoading(true);
    try {
      const detail = await getFlowAttachment(flowId, attachmentId);
      if (latestPreviewRequestRef.current !== requestId) return;
      setSelectedFileContent(detail.content);
    } catch (err) {
      if (latestPreviewRequestRef.current !== requestId) return;
      setSelectedFileContent('');
      setSelectedFileError(err instanceof Error ? err.message : 'Failed to load file');
    } finally {
      if (latestPreviewRequestRef.current === requestId) {
        setSelectedFileLoading(false);
      }
    }
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  if (error || !flow) {
    return (
      <div className="space-y-4">
        <Link to="/flows" className="inline-flex items-center gap-1 text-sm text-accent">
          <ArrowLeft className="h-3 w-3" />
          Back to Flows
        </Link>
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error instanceof Error ? error.message : 'Flow not found'}
        </div>
      </div>
    );
  }

  return (
    <div className="flex flex-col -m-8" style={{ height: 'calc(100vh - 0rem)' }}>
      <div className="px-6 pt-6">
        <PageHeader
          titleEntity="Flow"
          itemName={flow.name}
          backTo={{ label: 'Flows', to: '/flows' }}
          className="mb-0"
        >
          <div className="flex items-center gap-2">
            {!isDeleted && (
              <>
                {/* A shared-org flow is read-only here, but runnable: it runs as
                    this organization's own run, and Duplicate forks a copy. */}
                {!flow.shared && (
                  <PermissionButton
                    variant="outline"
                    requires={{ method: 'PUT', path: '/flows/{flow_id}' }}
                    onClick={() => navigate(`/flows/${flow.id}/edit`)}
                    className="gap-2"
                  >
                    <Pencil className="h-4 w-4" />
                    Edit
                  </PermissionButton>
                )}
                <Tooltip>
                  <TooltipTrigger asChild>
                    {/* A disabled button fires no events, so the tooltip hangs
                        off a wrapper instead. The wrapper takes the tab stop the
                        disabled button gives up, so the reason is reachable by
                        keyboard and not only on hover. */}
                    <span
                      className="inline-flex"
                      tabIndex={flow.manual_runs_enabled === false ? 0 : undefined}
                    >
                      <Button
                        variant="outline"
                        disabled={flow.manual_runs_enabled === false}
                        onClick={() => navigate(`/runs/new?flowId=${flow.id}`)}
                        className="gap-2"
                      >
                        <Play className="h-4 w-4" />
                        Run
                      </Button>
                    </span>
                  </TooltipTrigger>
                  <TooltipContent>
                    {flow.manual_runs_enabled === false
                      ? 'Manual runs are turned off — a schedule, webhook or parent flow starts this one'
                      : 'Start a run of this flow'}
                  </TooltipContent>
                </Tooltip>
                <PermissionButton
                  variant="outline"
                  requires={{ method: 'POST', path: '/flows/{flow_id}/duplicate' }}
                  onClick={handleDuplicate}
                  disabled={duplicateMutation.isPending}
                  className="gap-2"
                >
                  <Copy className="h-4 w-4" />
                  Duplicate
                </PermissionButton>
                <Button
                  variant="outline"
                  onClick={() => setShowHistoryDrawer(true)}
                  className="gap-2"
                >
                  <History className="h-4 w-4" />
                  History
                </Button>
                {!flow.shared && (
                  <PermissionButton
                    variant="outline"
                    requires={{ method: 'DELETE', path: '/flows/{flow_id}' }}
                    onClick={() => setShowDeleteDialog(true)}
                    className="gap-2 text-destructive hover:text-destructive"
                  >
                    <Trash2 className="h-4 w-4" />
                    Delete
                  </PermissionButton>
                )}
              </>
            )}
            {isDeleted && (
              <>
                <PermissionButton
                  variant="outline"
                  requires={{ method: 'POST', path: '/flows/{flow_id}/restore' }}
                  onClick={handleRestore}
                  disabled={restoreMutation.isPending}
                  className="gap-2"
                >
                  <RotateCcw className="h-4 w-4" />
                  Restore
                </PermissionButton>
                <PermissionButton
                  variant="outline"
                  requires={{ method: 'DELETE', path: '/flows/{flow_id}/permanent' }}
                  onClick={() => setShowPermanentDeleteDialog(true)}
                  className="gap-2 text-destructive hover:text-destructive"
                >
                  <Trash2 className="h-4 w-4" />
                  Permanently Delete
                </PermissionButton>
              </>
            )}
          </div>
        </PageHeader>
      </div>

      {actionError &&
        (typeof actionError === 'string' ? (
          <div className="mx-6 mt-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
            {actionError}
          </div>
        ) : (
          <div className="mx-6 mt-4">
            <FlowDeleteBlockedAlert conflict={actionError} />
          </div>
        ))}

      {isDeleted && (
        <div className="mx-6 mt-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          This flow is deleted and currently read-only.
        </div>
      )}

      <div className="mx-6 mt-3 mb-6 flex-1 min-h-0 rounded-lg border bg-background overflow-hidden flex flex-col">
        <Tabs defaultValue="graph" className="flex flex-col flex-1 min-h-0">
          <div className="border-b bg-muted/20 px-4 py-2">
            <TabsList className="h-auto rounded-none bg-transparent p-0">
              <TabsTrigger
                value="graph"
                className="rounded-md border border-transparent px-4 py-1.5 data-[state=active]:border-border data-[state=active]:bg-background data-[state=active]:shadow-sm"
              >
                Graph
              </TabsTrigger>
              <TabsTrigger
                value="form"
                className="rounded-md border border-transparent px-4 py-1.5 data-[state=active]:border-border data-[state=active]:bg-background data-[state=active]:shadow-sm"
              >
                Form
              </TabsTrigger>
              <TabsTrigger
                value="info"
                className="rounded-md border border-transparent px-4 py-1.5 data-[state=active]:border-border data-[state=active]:bg-background data-[state=active]:shadow-sm"
              >
                Info
              </TabsTrigger>
              <TabsTrigger
                value="configuration"
                className="rounded-md border border-transparent px-4 py-1.5 data-[state=active]:border-border data-[state=active]:bg-background data-[state=active]:shadow-sm"
              >
                Configuration
                {subscriptionsCount === undefined || interfaceGraphData === undefined
                  ? ''
                  : ` (${targetRoleFields.length + parameters.length + subscriptionsCount})`}
              </TabsTrigger>
              <TabsTrigger
                value="files"
                className="rounded-md border border-transparent px-4 py-1.5 data-[state=active]:border-border data-[state=active]:bg-background data-[state=active]:shadow-sm"
              >
                Files{attachmentsCount === undefined ? '' : ` (${attachmentsCount})`}
              </TabsTrigger>
              <TabsTrigger
                value="yaml"
                className="rounded-md border border-transparent px-4 py-1.5 data-[state=active]:border-border data-[state=active]:bg-background data-[state=active]:shadow-sm"
              >
                YAML
              </TabsTrigger>
              <TabsTrigger
                value="git"
                className="rounded-md border border-transparent px-4 py-1.5 data-[state=active]:border-border data-[state=active]:bg-background data-[state=active]:shadow-sm"
              >
                Git
              </TabsTrigger>
            </TabsList>
          </div>

          <div className="flex-1 min-h-0">
            <TabsContent
              value="graph"
              forceMount
              className="mt-0 h-full data-[state=inactive]:hidden"
            >
              <div className="h-full overflow-hidden">
                <FlowGraphEditor
                  key={flow.id}
                  flowId={flow.id}
                  initialName={flow.name}
                  initialDescription={flow.description || ''}
                  initialDefinition={graphDefinition}
                  targetRoles={targetRoles}
                  initialStepTimeoutSeconds={stepTimeoutSeconds}
                  readOnly
                  versioningInfo={{
                    committedVersion: flow.committed_version ?? null,
                    draftHash: null,
                    committedHash: null,
                    draftUpdatedAt: null,
                    isDirty: false,
                  }}
                />
              </div>
            </TabsContent>

            <TabsContent
              value="info"
              forceMount
              className="mt-0 h-full overflow-auto p-6 space-y-4 data-[state=inactive]:hidden"
            >
              <div>
                <p className="text-xs text-muted-foreground">Name</p>
                <p className="font-medium">{flow.name}</p>
              </div>
              <div>
                <p className="text-xs text-muted-foreground">Description</p>
                <p>
                  {flow.description || (
                    <span className="text-muted-foreground">No description</span>
                  )}
                </p>
              </div>
              <div>
                <p className="text-xs text-muted-foreground">Committed Version</p>
                <p className="font-medium">
                  {flow.committed_version != null
                    ? `v${flow.committed_version}`
                    : 'No committed version'}
                </p>
              </div>
              <div>
                <p className="text-xs text-muted-foreground">Execution</p>
                <div className="mt-1">
                  <ExecutionAffinityBadge affinity={executionAffinity} worker={executionWorker} />
                </div>
              </div>
              <div>
                <p className="text-xs text-muted-foreground">Default Step Timeout</p>
                <p className="font-medium">
                  {stepTimeoutSeconds != null
                    ? `${stepTimeoutSeconds}s`
                    : 'Built-in handler defaults'}
                </p>
              </div>
              <div>
                <p className="text-xs text-muted-foreground">Created</p>
                <p className="font-medium">{formatDateWithOffset(flow.created_at)}</p>
              </div>
              {flow.updated_at && (
                <div>
                  <p className="text-xs text-muted-foreground">Last Updated</p>
                  <p className="font-medium">{formatDateWithOffset(flow.updated_at)}</p>
                </div>
              )}
            </TabsContent>

            <TabsContent
              value="configuration"
              forceMount
              className="mt-0 h-full overflow-auto p-6 space-y-5 data-[state=inactive]:hidden"
            >
              <div>
                <p className="mb-2 text-sm font-medium">Targets</p>
                {interfaceGraphLoading ? (
                  <p className="text-sm text-muted-foreground">Loading interface contract...</p>
                ) : interfaceGraphError ? (
                  <ErrorBanner
                    error={
                      interfaceGraphError instanceof Error
                        ? interfaceGraphError.message
                        : 'Failed to load interface contract.'
                    }
                  />
                ) : targetRoleFields.length === 0 ? (
                  <p className="text-sm text-muted-foreground">No targets defined.</p>
                ) : (
                  <div className="space-y-3">
                    {targetRoleFields.map(([fieldId, field]) => {
                      const roleName = field.role || fieldId;
                      return (
                        <div key={fieldId} className="rounded-md border p-3">
                          <div className="flex flex-wrap items-center gap-2">
                            <code className="text-sm font-medium">{roleName}</code>
                            {field.required && (
                              <span className="rounded border border-border bg-muted px-1.5 py-0.5 text-[10px] font-medium text-foreground">
                                Required
                              </span>
                            )}
                            {field.multiple && (
                              <span className="rounded border border-border bg-muted px-1.5 py-0.5 text-[10px] font-medium text-foreground">
                                Multiple
                              </span>
                            )}
                          </div>
                          {field.label && field.label !== roleName && (
                            <p className="mt-1 text-xs text-muted-foreground">{field.label}</p>
                          )}
                          <p className="mt-1 text-xs text-muted-foreground">
                            {field.description || 'No description'}
                          </p>
                          {field.default_value !== undefined && field.default_value !== null && (
                            <TargetDeviceDefaultBadges value={field.default_value} />
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>

              <div>
                <p className="mb-2 text-sm font-medium">Parameters</p>
                {interfaceGraphLoading ? (
                  <p className="text-sm text-muted-foreground">Loading interface contract...</p>
                ) : interfaceGraphError ? (
                  <ErrorBanner
                    error={
                      interfaceGraphError instanceof Error
                        ? interfaceGraphError.message
                        : 'Failed to load interface contract.'
                    }
                  />
                ) : parameters.length === 0 ? (
                  <p className="text-sm text-muted-foreground">No parameters defined.</p>
                ) : (
                  <div className="space-y-3">
                    {parameters.map(([name, param]) => (
                      <div key={name} className="rounded-md border p-3">
                        <div className="flex flex-wrap items-center gap-2">
                          <code className="text-sm font-medium">{name}</code>
                          <span className="rounded border border-border bg-muted px-1.5 py-0.5 text-[10px] font-medium text-foreground">
                            {param.type}
                          </span>
                          {param.required && (
                            <span className="rounded border border-border bg-muted px-1.5 py-0.5 text-[10px] font-medium text-foreground">
                              Required
                            </span>
                          )}
                          {param.multiple && (
                            <span className="rounded border border-border bg-muted px-1.5 py-0.5 text-[10px] font-medium text-foreground">
                              Multiple
                            </span>
                          )}
                        </div>
                        {param.label && param.label !== name && (
                          <p className="mt-1 text-xs text-muted-foreground">{param.label}</p>
                        )}
                        <p className="mt-1 text-xs text-muted-foreground">
                          {param.description || 'No description'}
                        </p>
                        {param.default_value !== undefined && param.default_value !== null && (
                          <p className="mt-1 text-xs text-muted-foreground">
                            Default: <code>{JSON.stringify(param.default_value)}</code>
                          </p>
                        )}
                      </div>
                    ))}
                  </div>
                )}
              </div>

              <div>
                <p className="mb-2 text-sm font-medium">Notification Assignments</p>
                {subscriptionsLoading ? (
                  <p className="text-sm text-muted-foreground">
                    Loading notification assignments...
                  </p>
                ) : subscriptionsError ? (
                  <div className="flex flex-wrap items-center gap-2">
                    <p className="text-sm text-destructive">
                      Failed to load notification assignments
                      {subscriptionsError instanceof Error && subscriptionsError.message
                        ? `: ${subscriptionsError.message}`
                        : '.'}
                    </p>
                    <Button variant="outline" size="sm" onClick={() => void refetchSubscriptions()}>
                      Retry
                    </Button>
                  </div>
                ) : subscriptionsByDestination.size === 0 ? (
                  <p className="text-sm text-muted-foreground">No notification assignments.</p>
                ) : (
                  <div className="space-y-3">
                    {Array.from(subscriptionsByDestination.entries()).map(
                      ([destinationId, item]) => (
                        <div key={destinationId} className="rounded-md border p-3">
                          <Link
                            to={`/notifications/${destinationId}`}
                            className="text-sm font-medium text-primary hover:underline"
                          >
                            {item.name}
                          </Link>
                          <div className="mt-2 flex flex-wrap gap-1.5">
                            {item.events.map((event) => (
                              <span
                                key={`${destinationId}-${event}`}
                                className="inline-flex rounded bg-muted px-2 py-0.5 text-xs"
                              >
                                {event}
                              </span>
                            ))}
                          </div>
                        </div>
                      ),
                    )}
                  </div>
                )}
              </div>
            </TabsContent>

            <TabsContent
              value="files"
              forceMount
              className="mt-0 h-full overflow-auto p-6 data-[state=inactive]:hidden"
            >
              {attachmentsLoading ? (
                <p className="text-sm text-muted-foreground">Loading files...</p>
              ) : attachmentsError ? (
                <p className="text-sm text-destructive">Failed to load files.</p>
              ) : attachmentsCount === 0 ? (
                <p className="text-sm text-muted-foreground">No files attached.</p>
              ) : (
                <div className="grid grid-cols-1 gap-3 lg:grid-cols-[280px_1fr] lg:h-[calc(100vh-16rem)]">
                  <div className="h-96 lg:h-full overflow-auto rounded-md border p-2">
                    <FileTree
                      tree={attachmentTree}
                      selectedPath={selectedFilePath}
                      onOpenFile={(attachmentId, path) => {
                        void handleOpenFilePreview(attachmentId, path);
                      }}
                      getCopyPath={getAttachmentPreviewCopyPath}
                      readOnly
                    />
                  </div>
                  <div className="flex flex-col h-80 lg:h-full overflow-hidden rounded-md border">
                    <div className="flex-shrink-0 border-b bg-muted/30 px-3 py-2 text-xs font-mono truncate">
                      {selectedFilePath
                        ? formatAttachmentMountPath(selectedFilePath)
                        : 'Select a file to preview'}
                    </div>
                    <div className="flex-1 min-h-0 overflow-hidden">
                      {selectedFileLoading ? (
                        <div className="flex h-full items-center justify-center text-sm text-muted-foreground">
                          Loading file...
                        </div>
                      ) : selectedFileError ? (
                        <div className="flex h-full items-center justify-center px-3 text-sm text-destructive">
                          {selectedFileError}
                        </div>
                      ) : selectedFilePath ? (
                        <CodeMirrorEditor
                          key={selectedFilePath}
                          value={selectedFileContent}
                          onChange={() => {
                            // Read-only preview
                          }}
                          filename={formatAttachmentMountPath(selectedFilePath)}
                          readOnly
                          showLineNumbers={false}
                        />
                      ) : (
                        <div className="flex h-full items-center justify-center text-sm text-muted-foreground">
                          Select a file to preview
                        </div>
                      )}
                    </div>
                  </div>
                </div>
              )}
            </TabsContent>

            <TabsContent
              value="yaml"
              forceMount
              className="mt-0 h-full data-[state=inactive]:hidden"
            >
              <div className="h-full overflow-hidden">
                <FlowYamlPreview flowId={flow.id} />
              </div>
            </TabsContent>

            <TabsContent
              value="git"
              forceMount
              className="mt-0 h-full overflow-auto p-6 space-y-4 data-[state=inactive]:hidden"
            >
              <FlowGitPanel
                flowId={flow.id}
                git={flow.git ?? null}
                onRefresh={() => queryClient.invalidateQueries({ queryKey: ['flow', flow.id] })}
                editHref={`/flows/${flow.id}/edit`}
              />
              <GitSyncHistory flowId={flow.id} limit={10} collapsible />
            </TabsContent>

            <TabsContent
              value="form"
              forceMount
              className="mt-0 h-full overflow-hidden data-[state=inactive]:hidden"
            >
              <FlowFormPreview flowId={flow.id} />
            </TabsContent>
          </div>
        </Tabs>
      </div>

      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={setShowDeleteDialog}
        title="Delete Flow"
        description="Are you sure you want to delete this flow? It can be restored from the deleted tab unless schedules or webhook endpoints still reference it."
        confirmLabel="Delete"
        variant="destructive"
        onConfirm={handleDelete}
        loading={deleteMutation.isPending}
      />

      <ConfirmDialog
        open={showPermanentDeleteDialog}
        onOpenChange={setShowPermanentDeleteDialog}
        title="Permanently Delete Flow"
        description="This will permanently remove the flow and version history. If schedules or webhook endpoints still reference it, deletion will be blocked until those references are updated or removed."
        confirmLabel="Permanently Delete"
        variant="destructive"
        onConfirm={handlePermanentDelete}
        loading={permanentDeleteMutation.isPending}
      />

      {flowId && (
        <HistoryDrawer
          flowId={flowId}
          open={showHistoryDrawer}
          onOpenChange={setShowHistoryDrawer}
          currentVersion={flow.committed_version}
          onLoadVersions={async () => {
            const versions = await getFlowVersions(flowId);
            return versions.map((v) => ({
              version: v.version,
              message: v.message,
              createdAt: v.created_at,
              createdBy: v.created_by,
            }));
          }}
          onRestoreVersion={async (version) => {
            await restoreFlowVersion(flowId, version);
            await queryClient.invalidateQueries({ queryKey: ['flow', flowId] });
          }}
          onCompareVersions={async (fromVersion, toVersion) => {
            return await compareFlowVersions(flowId, fromVersion, toVersion);
          }}
          onRunVersion={(version) => {
            navigate(`/runs/new?flowId=${flowId}&version=${version}`);
          }}
          onLoadVersionDefinition={async (version) => {
            const versionDetail = await getFlowVersion(flowId, version);
            return { definition_json: versionDetail.definition_json as Record<string, unknown> };
          }}
        />
      )}
    </div>
  );
}

// ── Flow Form Preview (runtime view of the compiled interface contract) ────────

function FlowFormPreview({ flowId }: { flowId: string }) {
  const { data: graphData, isLoading, error } = useInterfaceGraph(flowId);

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-full">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary" />
      </div>
    );
  }

  if (error) {
    return (
      <div className="p-6">
        <ErrorBanner
          error={error instanceof Error ? error.message : 'Failed to load form preview'}
        />
      </div>
    );
  }

  const contract: CompiledInterfaceContract | null = graphData?.compiled_contract ?? null;

  if (
    !contract ||
    (contract.sections?.length === 0 && Object.keys(contract.fields ?? {}).length === 0)
  ) {
    return (
      <div className="flex h-full items-center justify-center p-8">
        <EmptyState
          title="No form defined yet"
          description="This flow does not currently define any runtime form fields."
          className="py-6"
        />
      </div>
    );
  }

  return <RuntimeFormPreview contract={contract} flowId={flowId} />;
}
