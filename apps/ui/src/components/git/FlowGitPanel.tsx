// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FlowGitPanel — Shows Git linkage status and, in editor mode, manages integration state.
 */
import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { GitBranch, RefreshCw, Save, Upload, Unlink } from 'lucide-react';
import { toast } from 'sonner';

import { usePermissions } from '@/auth';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  detachFlowFromGit,
  listGitRepositories,
  pushFlowToGit,
  syncFlowFromGit,
  updateFlowGitConfig,
} from '@/api/client';
import type { FlowGitConfigUpdate, FlowGitSection, GitRepositoryRead } from '@/api/contract';

type GitSyncMode = NonNullable<FlowGitConfigUpdate['sync_mode']>;
type IntegrationMode = 'none' | GitSyncMode;

interface FlowGitPanelProps {
  flowId: string;
  git?: FlowGitSection | null;
  flowName?: string;
  onRefresh: () => void;
  isRefreshing?: boolean;
  mode?: 'status' | 'manage';
  editHref?: string;
}

const syncModeLabel: Record<GitSyncMode, string> = {
  synced: 'Synced',
  readonly: 'Read-only',
  detached: 'Detached',
};

function getCurrentMode(git?: FlowGitSection | null): IntegrationMode {
  if (!git?.git_repo_id) return 'none';
  return git.sync_mode ?? 'synced';
}

function buildDefaultGitPath(flowName?: string): string {
  const normalized = (flowName ?? '')
    .trim()
    .toLowerCase()
    .replace(/\s+/g, '-')
    .replace(/[^a-z0-9._/-]/g, '-')
    .replace(/-+/g, '-')
    .replace(/^[-/.]+|[-/.]+$/g, '');
  return `flows/${normalized || 'flow'}`;
}

export function FlowGitPanel({
  flowId,
  git,
  flowName,
  onRefresh,
  isRefreshing = false,
  mode = 'status',
  editHref,
}: FlowGitPanelProps) {
  const [syncing, setSyncing] = useState(false);
  const [pushing, setPushing] = useState(false);
  const [detaching, setDetaching] = useState(false);
  const [showDetachDialog, setShowDetachDialog] = useState(false);
  const [savingConfig, setSavingConfig] = useState(false);
  const [repos, setRepos] = useState<GitRepositoryRead[]>([]);
  const [reposLoading, setReposLoading] = useState(false);
  const [reposError, setReposError] = useState<string | null>(null);
  const [selectedMode, setSelectedMode] = useState<IntegrationMode>(() => getCurrentMode(git));
  const [selectedRepoId, setSelectedRepoId] = useState(git?.git_repo_id ?? '');
  const [gitPath, setGitPath] = useState(git?.git_path ?? '');
  const [gitBranch, setGitBranch] = useState(git?.git_branch ?? '');
  const [autoCommit, setAutoCommit] = useState(git?.auto_commit ?? true);

  const canManage = mode === 'manage';
  // Git sync is flow building (editor): an operator sees the link but not the
  // actions. can() fails open while the capabilities load, so they wait.
  const { can, isLoading: permissionsLoading } = usePermissions();
  const allowed = (method: string, path: string) => !permissionsLoading && can(method, path);
  const canPull = allowed('POST', '/flows/{flow_id}/sync-from-git');
  const canPush = allowed('POST', '/flows/{flow_id}/push-to-git');
  const canEditFlow = allowed('PUT', '/flows/{flow_id}');
  const hasGitLink = Boolean(git?.git_repo_id);
  const currentMode = getCurrentMode(git);
  const isDetached = currentMode === 'detached';
  const isBusy = syncing || pushing || detaching || savingConfig || isRefreshing;
  const selectedRepo = useMemo(
    () => repos.find((repo) => repo.id === selectedRepoId),
    [repos, selectedRepoId],
  );
  const suggestedGitPath = useMemo(() => buildDefaultGitPath(flowName), [flowName]);

  useEffect(() => {
    setSelectedMode(getCurrentMode(git));
    setSelectedRepoId(git?.git_repo_id ?? '');
    setGitPath(git?.git_path ?? '');
    setGitBranch(git?.git_branch ?? '');
    setAutoCommit(git?.auto_commit ?? true);
  }, [git]);

  useEffect(() => {
    if (!canManage || hasGitLink) return;
    setGitPath((current) => (current.trim() ? current : suggestedGitPath));
  }, [canManage, hasGitLink, suggestedGitPath]);

  useEffect(() => {
    if (!canManage) return;

    let cancelled = false;
    setReposLoading(true);
    listGitRepositories()
      .then((data) => {
        if (cancelled) return;
        setRepos(data);
        setReposError(null);
        if (!git?.git_repo_id && data.length === 1) {
          setSelectedRepoId((current) => current || data[0].id);
          setGitBranch((current) => current || data[0].branch);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setReposError(err instanceof Error ? err.message : 'Failed to load Git repositories');
        }
      })
      .finally(() => {
        if (!cancelled) setReposLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [canManage, git?.git_repo_id]);

  const handlePull = async () => {
    if (!hasGitLink) return;
    setSyncing(true);
    try {
      const result = await syncFlowFromGit(flowId);
      if (!result.changed) {
        toast.info('Already up to date');
      } else {
        const parts = [];
        if (result.definition_changed) parts.push('definition');
        if (result.attachments_added) parts.push(`${result.attachments_added} added`);
        if (result.attachments_updated) parts.push(`${result.attachments_updated} updated`);
        if (result.attachments_deleted) parts.push(`${result.attachments_deleted} deleted`);
        const shaLabel = result.synced_sha ? result.synced_sha.slice(0, 8) : 'unknown';
        toast.success(`Synced — ${parts.join(', ') || 'updated'}, SHA ${shaLabel}`);
      }
      onRefresh();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Pull sync failed');
    } finally {
      setSyncing(false);
    }
  };

  const handlePush = async () => {
    if (!hasGitLink) return;
    setPushing(true);
    try {
      const result = await pushFlowToGit(flowId);
      const shaLabel = result.pushed_sha ? result.pushed_sha.slice(0, 8) : 'unknown';
      toast.success(`Pushed — SHA ${shaLabel}`);
      onRefresh();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Push failed');
    } finally {
      setPushing(false);
    }
  };

  const handleDetach = async () => {
    if (!hasGitLink) return;
    setDetaching(true);
    try {
      await detachFlowFromGit(flowId);
      toast.success('Flow detached from Git');
      onRefresh();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Detach failed');
    } finally {
      setDetaching(false);
      setShowDetachDialog(false);
    }
  };

  const handleRepoChange = (repoId: string) => {
    setSelectedRepoId(repoId);
    const repo = repos.find((item) => item.id === repoId);
    if (repo) setGitBranch(repo.branch);
  };

  const handleSaveGitConfig = async () => {
    if (!canManage) return;

    setSavingConfig(true);
    try {
      if (selectedMode === 'none') {
        if (hasGitLink && !isDetached) {
          toast.error('Detach the flow from Git before removing Git integration.');
          return;
        }
        if (hasGitLink) {
          await updateFlowGitConfig(flowId, { git_repo_id: null });
          toast.success('Git integration removed');
        } else {
          toast.info('This flow already has no Git integration');
        }
        onRefresh();
        return;
      }

      if (selectedMode === 'detached') {
        if (!hasGitLink) {
          toast.error('Link the flow to Git before detaching it.');
          return;
        }
        await detachFlowFromGit(flowId);
        toast.success('Flow detached from Git');
        onRefresh();
        return;
      }

      const normalizedPath = gitPath.trim();
      if (!selectedRepoId || !normalizedPath) {
        toast.error('Select a Git repository and flow path before saving.');
        return;
      }

      const normalizedBranch = gitBranch.trim() || null;
      const payload: FlowGitConfigUpdate = {
        sync_mode: selectedMode,
        auto_commit: autoCommit,
      };

      if (!hasGitLink || selectedRepoId !== git?.git_repo_id) {
        payload.git_repo_id = selectedRepoId;
        payload.git_path = normalizedPath;
        payload.git_branch = normalizedBranch;
      } else {
        if (normalizedPath !== (git?.git_path ?? '')) {
          payload.git_path = normalizedPath;
        }
        if (normalizedBranch !== (git?.git_branch ?? null)) {
          payload.git_branch = normalizedBranch;
        }
      }

      await updateFlowGitConfig(flowId, payload);
      toast.success(`Git integration saved (${syncModeLabel[selectedMode]})`);
      onRefresh();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to save Git integration');
    } finally {
      setSavingConfig(false);
    }
  };

  const showSyncActions =
    hasGitLink && currentMode !== 'detached' && (canPull || canPush || canManage);
  const showLinkFields = canManage && (selectedMode === 'synced' || selectedMode === 'readonly');
  const canSaveConfig =
    canManage &&
    !isBusy &&
    (selectedMode === 'none'
      ? !hasGitLink || isDetached
      : selectedMode === 'detached'
        ? hasGitLink
        : Boolean(selectedRepoId && gitPath.trim()));

  return (
    <>
      <Card>
        <CardHeader className="py-3">
          <CardTitle className="flex items-center gap-2 text-sm font-medium">
            <GitBranch className="h-4 w-4" />
            Git Integration
            {currentMode === 'none' ? (
              <Badge variant="outline">Not configured</Badge>
            ) : currentMode === 'detached' ? (
              <Badge variant="outline">Detached</Badge>
            ) : (
              <Badge variant="secondary">{syncModeLabel[currentMode]}</Badge>
            )}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3 pt-0">
          {!hasGitLink ? (
            <div className="rounded-md border border-dashed px-3 py-2 text-xs">
              <p className="font-medium text-sm">No Git integration configured.</p>
              <p className="mt-1 text-muted-foreground leading-relaxed">
                Link this flow to an existing Git path from the editor. This does not export flow
                content; repository exports belong to Configuration Exchange.
              </p>
              {!canManage && editHref && canEditFlow ? (
                <Button asChild variant="outline" size="sm" className="mt-3">
                  <Link to={editHref}>Configure in editor</Link>
                </Button>
              ) : null}
            </div>
          ) : (
            <div className="grid grid-cols-2 gap-x-3 gap-y-1 text-xs sm:text-sm">
              <span className="text-muted-foreground">Repository</span>
              <span className="truncate">{git?.git_repo_name || git?.git_repo_id}</span>

              {git?.git_branch && (
                <>
                  <span className="text-muted-foreground">Branch</span>
                  <span>{git.git_branch}</span>
                </>
              )}

              {git?.git_path && (
                <>
                  <span className="text-muted-foreground">Path</span>
                  <span className="truncate font-mono text-xs">{git.git_path}</span>
                </>
              )}

              {git?.last_synced_sha && (
                <>
                  <span className="text-muted-foreground">Last SHA</span>
                  <span className="font-mono text-xs">{git.last_synced_sha.slice(0, 12)}</span>
                </>
              )}

              {git?.last_synced_at && (
                <>
                  <span className="text-muted-foreground">Last synced</span>
                  <span>{new Date(git.last_synced_at).toLocaleString()}</span>
                </>
              )}
            </div>
          )}

          {canManage && (
            <div className="space-y-3 rounded-md border p-3">
              <div>
                <p className="text-sm font-medium">Integration control</p>
                <p className="mt-0.5 text-xs text-muted-foreground leading-relaxed">
                  Choose how this flow tracks Git. Saving here only changes linkage metadata; use
                  Configuration Exchange when you need repository export operations.
                </p>
              </div>

              <div className="space-y-1.5">
                <Label htmlFor="flow-git-mode">Mode</Label>
                <Select
                  value={selectedMode}
                  onValueChange={(value) => setSelectedMode(value as IntegrationMode)}
                  disabled={isBusy}
                >
                  <SelectTrigger
                    id="flow-git-mode"
                    aria-label="Git integration mode"
                    className="h-8"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {/* The duplicate "none" items are intentional: the first is
                    shown for initial no-link state, while the second appears
                    only after a linked flow is saved as Detached so selectedMode
                    can clear metadata explicitly. */}
                    {!hasGitLink && <SelectItem value="none">No Git integration</SelectItem>}
                    <SelectItem value="synced">Synced (pull and push)</SelectItem>
                    <SelectItem value="readonly">Read-only (pull only)</SelectItem>
                    {hasGitLink && <SelectItem value="detached">Detached</SelectItem>}
                    {hasGitLink && isDetached && (
                      <SelectItem value="none">No Git integration</SelectItem>
                    )}
                  </SelectContent>
                </Select>
                {hasGitLink && !isDetached && selectedMode !== 'detached' ? (
                  <p className="text-xs text-muted-foreground">
                    To remove Git metadata entirely, first save as Detached, then choose No Git
                    integration.
                  </p>
                ) : null}
              </div>

              {selectedMode === 'detached' ? (
                <div className="rounded-md bg-muted/40 px-3 py-2 text-xs text-muted-foreground">
                  Detached keeps the previous repository, branch, and path for reference, but stops
                  pull/push sync and releases layout ownership.
                </div>
              ) : null}

              {selectedMode === 'none' ? (
                <div className="rounded-md bg-muted/40 px-3 py-2 text-xs text-muted-foreground">
                  No Git integration clears repository, branch, path, last-sync, and attachment Git
                  metadata. This option is available directly for unlinked flows, or after a
                  detached flow is intentionally cleared.
                </div>
              ) : null}

              {showLinkFields && (
                <>
                  <div className="space-y-1.5">
                    <Label htmlFor="flow-git-repository">Git repository</Label>
                    {reposLoading ? (
                      <p className="text-sm text-muted-foreground">Loading repositories…</p>
                    ) : reposError ? (
                      <p className="text-sm text-destructive">{reposError}</p>
                    ) : repos.length === 0 ? (
                      <p className="text-sm text-muted-foreground">
                        No Git repositories configured.{' '}
                        <Link to="/git-repositories" className="text-primary hover:underline">
                          Add one first
                        </Link>
                        .
                      </p>
                    ) : (
                      <Select
                        value={selectedRepoId}
                        onValueChange={handleRepoChange}
                        disabled={isBusy}
                      >
                        <SelectTrigger id="flow-git-repository" className="h-8">
                          <SelectValue placeholder="Select a repository" />
                        </SelectTrigger>
                        <SelectContent>
                          {repos.map((repo) => (
                            <SelectItem key={repo.id} value={repo.id}>
                              {repo.name} ({repo.branch})
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                    )}
                  </div>

                  <div className="space-y-1.5">
                    <div className="flex items-center justify-between gap-2">
                      <Label htmlFor="flow-git-path">Flow path</Label>
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="h-6 px-2 text-xs"
                        onClick={() => setGitPath(suggestedGitPath)}
                        disabled={isBusy}
                      >
                        Use default
                      </Button>
                    </div>
                    <Input
                      id="flow-git-path"
                      value={gitPath}
                      onChange={(event) => setGitPath(event.target.value)}
                      placeholder={suggestedGitPath}
                      className="h-8"
                      disabled={isBusy}
                    />
                    <p className="text-xs text-muted-foreground">
                      Auto-filled default: <code>{suggestedGitPath}</code>
                    </p>
                  </div>

                  <div className="space-y-1.5">
                    <Label htmlFor="flow-git-branch">Branch</Label>
                    <Input
                      id="flow-git-branch"
                      value={gitBranch}
                      onChange={(event) => setGitBranch(event.target.value)}
                      placeholder={selectedRepo?.branch ?? 'Repository default'}
                      className="h-8"
                      disabled={isBusy}
                    />
                  </div>

                  {selectedMode === 'synced' && (
                    <div className="flex items-center gap-2">
                      <Checkbox
                        id="flow-git-auto-commit"
                        checked={autoCommit}
                        onCheckedChange={(checked) => setAutoCommit(checked === true)}
                        disabled={isBusy}
                      />
                      <Label
                        htmlFor="flow-git-auto-commit"
                        className="cursor-pointer text-sm font-normal"
                      >
                        Automatically push committed flow changes
                      </Label>
                    </div>
                  )}
                </>
              )}

              <div className="flex flex-wrap items-center gap-2 pt-0.5">
                <Button size="sm" onClick={handleSaveGitConfig} disabled={!canSaveConfig}>
                  <Save className="mr-1 h-3.5 w-3.5" />
                  {savingConfig ? 'Saving…' : 'Save Git integration'}
                </Button>
              </div>
            </div>
          )}

          {showSyncActions && (
            <div className="flex items-center gap-2 pt-2">
              {canPull && (
                <Button size="sm" variant="outline" onClick={handlePull} disabled={isBusy}>
                  <RefreshCw className={`mr-1 h-3.5 w-3.5 ${syncing ? 'animate-spin' : ''}`} />
                  Pull
                </Button>
              )}
              {canPush && currentMode === 'synced' && (
                <Button size="sm" variant="outline" onClick={handlePush} disabled={isBusy}>
                  <Upload className={`mr-1 h-3.5 w-3.5 ${pushing ? 'animate-pulse' : ''}`} />
                  Push
                </Button>
              )}
              {canManage && (
                <Button
                  size="sm"
                  variant="ghost"
                  className="text-destructive"
                  onClick={() => setShowDetachDialog(true)}
                  disabled={isBusy}
                >
                  <Unlink className="mr-1 h-3.5 w-3.5" />
                  {detaching ? 'Detaching…' : 'Detach'}
                </Button>
              )}
            </div>
          )}
        </CardContent>
      </Card>

      <ConfirmDialog
        open={showDetachDialog}
        onOpenChange={setShowDetachDialog}
        title="Detach from Git?"
        description="This will stop syncing this flow with Git. The flow content will remain unchanged, and the previous Git path will stay visible until you clear integration metadata."
        confirmLabel="Detach"
        variant="destructive"
        onConfirm={handleDetach}
      />
    </>
  );
}
