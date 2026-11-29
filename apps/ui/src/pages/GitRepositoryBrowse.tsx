// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * GitRepositoryBrowse - a read-only file browser over one repository branch.
 *
 * Path and branch live in the query string so a location in the tree is a
 * shareable URL and the browser's Back button walks the tree.
 *
 * The server reads from a cached clone that can be a few minutes behind the
 * remote; Refresh fetches the branch first, so a commit pushed moments ago
 * (by a flow, say) shows up without waiting for the cache to expire.
 */

import { useEffect, useRef, useState } from 'react';
import { useParams, useSearchParams, useNavigate } from 'react-router-dom';
import { getGitRepositoryTree, getGitRepositoryFile, getGitRepository } from '@/api/client';
import type { GitTreeResponse, GitFileResponse, GitRepositoryRead } from '@/api/contract';
import { Folder, File, ArrowLeft, RefreshCw } from 'lucide-react';
import { PageHeader } from '@/layout/PageHeader';
import { formatBytes } from '@/lib/folder-utils';
import { Card, CardContent } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { EmptyState } from '@/components/EmptyState';

export default function GitRepositoryBrowse() {
  const { repoId } = useParams<{ repoId: string }>();
  const [searchParams, setSearchParams] = useSearchParams();
  const navigate = useNavigate();

  const [repo, setRepo] = useState<GitRepositoryRead | null>(null);
  const [tree, setTree] = useState<GitTreeResponse | null>(null);
  const [selectedFile, setSelectedFile] = useState<GitFileResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [fileLoading, setFileLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const path = searchParams.get('path') || '';
  const branch = searchParams.get('branch') || undefined;

  // Each tree request (navigation or Refresh) takes a number; only the latest
  // one may update the page, so a slow reply for a folder already left behind
  // cannot overwrite the folder now shown.
  const latestTreeRequest = useRef(0);

  useEffect(() => {
    async function load() {
      if (!repoId) return;
      const request = ++latestTreeRequest.current;
      setLoading(true);
      try {
        const [repoData, treeData] = await Promise.all([
          getGitRepository(repoId),
          getGitRepositoryTree(repoId, path, branch),
        ]);
        if (request !== latestTreeRequest.current) return;
        setRepo(repoData);
        setTree(treeData);
        setError(null);
        setSelectedFile(null);
      } catch (err) {
        if (request !== latestTreeRequest.current) return;
        setError(err instanceof Error ? err.message : 'Failed to load repository');
      } finally {
        if (request === latestTreeRequest.current) setLoading(false);
      }
    }
    load();
  }, [repoId, path, branch]);

  const handleRefresh = async () => {
    if (!repoId) return;
    const request = ++latestTreeRequest.current;
    setRefreshing(true);
    try {
      const treeData = await getGitRepositoryTree(repoId, path, branch, true);
      if (request !== latestTreeRequest.current) return;
      setTree(treeData);
      setError(null);
      setSelectedFile(null);
    } catch (err) {
      if (request !== latestTreeRequest.current) return;
      setError(err instanceof Error ? err.message : 'Failed to refresh repository');
    } finally {
      setRefreshing(false);
    }
  };

  const openEntry = async (entryPath: string, type: 'file' | 'dir') => {
    if (type === 'dir') {
      setSearchParams((p) => {
        p.set('path', entryPath);
        return p;
      });
      return;
    }
    // file
    if (!repoId) return;
    setFileLoading(true);
    try {
      const file = await getGitRepositoryFile(repoId, entryPath, branch);
      setSelectedFile(file);
      setError(null);
    } catch (err) {
      setSelectedFile(null);
      setError(err instanceof Error ? err.message : 'Failed to load file');
    } finally {
      setFileLoading(false);
    }
  };

  const breadcrumbs = path === '' ? [] : path.split('/').filter(Boolean);

  return (
    <div>
      <PageHeader
        title={repo ? `Repository: ${repo.name}` : 'Repository'}
        backTo={{
          label: repo ? repo.name : 'Git Repositories',
          to: repo ? `/git-repositories/${repoId}` : '/git-repositories',
        }}
      />

      {error && (
        <div className="mb-4 rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error}
        </div>
      )}

      <Card>
        <CardContent>
          <div className="flex items-center justify-between mb-4">
            <div className="flex items-center gap-2">
              <Button
                variant="ghost"
                size="sm"
                onClick={() => {
                  // go up one level
                  if (!path) return navigate('/git-repositories');
                  const parts = path.split('/').filter(Boolean);
                  parts.pop();
                  const next = parts.join('/');
                  const sp = new URLSearchParams(searchParams);
                  if (next) sp.set('path', next);
                  else sp.delete('path');
                  setSearchParams(sp);
                }}
              >
                <ArrowLeft className="h-4 w-4" />
              </Button>
              <div className="text-sm text-muted-foreground">/ {breadcrumbs.join(' / ')}</div>
            </div>

            <div className="flex items-center gap-2">
              <span className="text-sm text-muted-foreground border rounded px-2 py-1">
                {branch ?? repo?.branch ?? '—'}
              </span>
              {tree?.head_sha && (
                <span
                  className="font-mono text-xs text-muted-foreground"
                  title={`Showing commit ${tree.head_sha}`}
                >
                  {tree.head_sha.slice(0, 7)}
                </span>
              )}
              <Button
                variant="outline"
                size="sm"
                onClick={handleRefresh}
                disabled={loading || refreshing}
                title="Fetch the latest commit from the remote"
              >
                <RefreshCw className={`mr-2 h-4 w-4${refreshing ? ' animate-spin' : ''}`} />
                Refresh
              </Button>
            </div>
          </div>

          {loading ? (
            <div className="flex items-center justify-center h-48">
              <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
            </div>
          ) : (
            <div className="grid grid-cols-2 gap-6">
              <div>
                <div className="space-y-2">
                  {tree && (tree.entries?.length ?? 0) === 0 ? (
                    <EmptyState
                      title="Empty directory"
                      description="No files or directories in this path."
                    />
                  ) : (
                    <table className="w-full">
                      <thead>
                        <tr className="text-left text-xs text-muted-foreground">
                          <th>Name</th>
                          <th>Size</th>
                        </tr>
                      </thead>
                      <tbody>
                        {tree?.entries?.map((e) => (
                          <tr
                            key={e.path}
                            className="cursor-pointer hover:bg-muted/10"
                            tabIndex={0}
                            role="button"
                            onClick={() => openEntry(e.path, e.type)}
                            onKeyDown={(ev) => {
                              if (ev.key === 'Enter' || ev.key === ' ') {
                                ev.preventDefault();
                                openEntry(e.path, e.type);
                              }
                            }}
                          >
                            <td className="py-2">
                              <div className="flex items-center gap-2">
                                {e.type === 'dir' ? (
                                  <Folder className="h-4 w-4" />
                                ) : (
                                  <File className="h-4 w-4" />
                                )}
                                <span className="text-sm text-foreground">{e.name}</span>
                              </div>
                            </td>
                            <td className="py-2 text-sm text-muted-foreground">
                              {e.size_bytes != null ? formatBytes(e.size_bytes) : '-'}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  )}
                </div>
              </div>

              <div>
                <div className="mb-2 text-sm text-muted-foreground">File Preview</div>
                {fileLoading ? (
                  <div className="flex items-center justify-center h-32">
                    <div className="animate-spin rounded-full h-6 w-6 border-b-2 border-primary" />
                  </div>
                ) : selectedFile ? (
                  selectedFile.is_binary ? (
                    <div className="rounded border border-border p-4">
                      Binary file (base64 encoded)
                    </div>
                  ) : (
                    <pre className="whitespace-pre-wrap rounded border border-border p-4 bg-muted-foreground/5 text-sm">
                      {selectedFile.content}
                    </pre>
                  )
                ) : (
                  <div className="text-sm text-muted-foreground">
                    Select a file to view its contents.
                  </div>
                )}
              </div>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
