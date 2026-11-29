// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useState, useEffect, useMemo, useCallback, useRef } from 'react';
import { HardDrive } from 'lucide-react';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Label } from '@/components/ui/label';
import { ResourceBrowser, type ResourceItem } from './ResourceBrowser';
import { listFileRepositories, listFilesQuery, listFileRepositoryFolders } from '@/api/client';
import type { FileRepository, FileRepositoryFolder, StoredFileSummary } from '@/api/contract';
import type { Column } from './DataTable';
import { formatBytes, joinFolderPath, listDirectChildFolders } from '@/lib/folder-utils';
import { normalizeFolderPath } from '@/lib/fileRefs';

const NO_IDS: string[] = [];

export interface FileRepositoryFileSelectDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The picked files, and the repository they are in (one per selection). */
  onConfirm: (selectedFiles: StoredFileSummary[], repository?: FileRepository) => void;
  selectionMode?: 'single' | 'multiple';
  initialSelectedIds?: string[];
  fileTypeFilter?: string;
  /** Offer only the repository of this name (the caller org's own wins over a shared one). */
  repositoryName?: string;
  /** Folder the browser opens in, instead of the repository root. */
  initialFolderPath?: string;
  /**
   * Hide a shared repository whose name one of the caller org's own
   * repositories also has. A file reference names a repository by name, and
   * the org's own repository wins, so a file picked from the hidden one would
   * be looked up in the other.
   */
  hideShadowedShared?: boolean;
}

export function FileRepositoryFileSelectDialog({
  open,
  onOpenChange,
  onConfirm,
  selectionMode = 'single',
  initialSelectedIds = NO_IDS,
  fileTypeFilter,
  repositoryName,
  initialFolderPath,
  hideShadowedShared = false,
}: FileRepositoryFileSelectDialogProps) {
  const startFolder = normalizeFolderPath(initialFolderPath);
  const wantedRepositoryName = repositoryName?.trim() || undefined;
  const [fileRepositories, setFileRepositories] = useState<FileRepository[]>([]);
  const [repositoriesLoading, setRepositoriesLoading] = useState(true);
  const [selectedFileRepository, setSelectedFileRepository] = useState<string | null>(null);
  const [files, setFiles] = useState<StoredFileSummary[]>([]);
  const [allFileRepositoryFiles, setAllFileRepositoryFiles] = useState<StoredFileSummary[]>([]);
  const [fileRepositoryFolders, setFileRepositoryFolders] = useState<FileRepositoryFolder[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [currentFolderPath, setCurrentFolderPath] = useState('');
  const [selectedIds, setSelectedIds] = useState<string[]>(initialSelectedIds);
  const [selectedFilesMap, setSelectedFilesMap] = useState<Record<string, StoredFileSummary>>({});
  const loadRequestIdRef = useRef(0);
  const previousFileRepositoryRef = useRef<string | null>(null);

  // Reset selection when dialog opens
  useEffect(() => {
    if (open) {
      setSelectedIds(initialSelectedIds);
      setSelectedFilesMap((prev) => {
        const next: Record<string, StoredFileSummary> = {};
        for (const id of initialSelectedIds) {
          if (prev[id]) {
            next[id] = prev[id];
          }
        }
        return next;
      });
    }
  }, [open, initialSelectedIds]);

  // Load repositories on mount (and when the name restriction changes)
  useEffect(() => {
    let cancelled = false;
    async function loadFileRepositories() {
      setRepositoriesLoading(true);
      try {
        const allRepos = await listFileRepositories();
        if (cancelled) return;
        const wanted = wantedRepositoryName;
        const ownNames = new Set(allRepos.filter((r) => !r.shared).map((r) => r.name));
        const reachable = hideShadowedShared
          ? allRepos.filter((r) => !r.shared || !ownNames.has(r.name))
          : allRepos;
        const repos = wanted
          ? reachable
              .filter((r) => r.name === wanted)
              .sort((a, b) => Number(a.shared) - Number(b.shared))
              .slice(0, 1)
          : reachable;
        setFileRepositories(repos);
        if (repos.length === 0) {
          setSelectedFileRepository(null);
          if (wanted) setError(`File repository "${wanted}" was not found.`);
        } else {
          setError(null);
          // Prefer the caller org's default; shared-org rows carry their own
          // per-org default flag and must not win the auto-select.
          const defaultRepo =
            repos.find((r) => r.is_default && !r.shared) ?? repos.find((r) => !r.shared);
          setSelectedFileRepository(defaultRepo?.id || repos[0].id);
        }
      } catch {
        if (!cancelled) setError('Failed to load file repositories');
      } finally {
        if (!cancelled) setRepositoriesLoading(false);
      }
    }
    loadFileRepositories();
    return () => {
      cancelled = true;
    };
  }, [wantedRepositoryName, hideShadowedShared]);

  // Load files when repository, path, or search changes. The folder tree is
  // loaded separately (see effect below) so navigating between folders does
  // not refetch the entire repo's folder structure on every path change.
  const loadData = useCallback(
    async (path: string) => {
      if (!selectedFileRepository) return;

      const currentRequest = ++loadRequestIdRef.current;
      setLoading(true);
      setError(null);
      try {
        const filesData = await listFilesQuery({
          fileRepositoryId: selectedFileRepository,
          folderPath: path,
          type: fileTypeFilter,
          limit: 500,
          offset: 0,
        });

        if (loadRequestIdRef.current !== currentRequest) return;
        setFiles(filesData);
      } catch (err) {
        if (loadRequestIdRef.current === currentRequest) {
          setError(err instanceof Error ? err.message : 'Failed to load data');
        }
      } finally {
        if (loadRequestIdRef.current === currentRequest) {
          setLoading(false);
        }
      }
    },
    [selectedFileRepository, fileTypeFilter],
  );

  // Load the folder tree once per repository change.
  useEffect(() => {
    if (!selectedFileRepository) return;
    let cancelled = false;
    (async () => {
      try {
        const folderData = await listFileRepositoryFolders(selectedFileRepository);
        if (!cancelled) setFileRepositoryFolders(folderData);
      } catch {
        // Non-critical: folder tree falls back to empty; navigation still works.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [selectedFileRepository]);

  // Load the full repo file list once per repository/filter change (for cross-folder selection resolution)
  // When the selected repository changes, clear all repo-scoped state up
  // front so that `Confirm` can never return files from the previous
  // repository and the UI doesn't briefly render stale folder paths while the
  // new full-list fetch is still in flight.
  //
  // Skip the reset on the initial bootstrap (null -> defaultRepoId) so that
  // `initialSelectedIds` passed in by the caller is preserved when the dialog
  // opens preselected. Leaving an established repository always resets, also
  // for none (a restriction naming a missing repository): otherwise a later
  // null -> B would keep A's selection and cached rows.
  useEffect(() => {
    const previous = previousFileRepositoryRef.current;
    const current = selectedFileRepository;
    if (previous && previous !== current) {
      // A file listing still in flight for the old repository is stale.
      loadRequestIdRef.current += 1;
      setLoading(false);
      setSelectedIds([]);
      setSelectedFilesMap({});
      setAllFileRepositoryFiles([]);
      setFileRepositoryFolders([]);
      setFiles([]);
      setCurrentFolderPath('');
    }
    previousFileRepositoryRef.current = current;
  }, [selectedFileRepository]);

  useEffect(() => {
    if (!selectedFileRepository) return;
    const repoId = selectedFileRepository;
    let cancelled = false;
    async function loadAllFiles() {
      let allFilesData: StoredFileSummary[] = [];
      let offset = 0;
      const limit = 1000;
      const MAX_PAGES = 50;
      try {
        for (let pageNum = 0; pageNum < MAX_PAGES; pageNum++) {
          const page = await listFilesQuery({
            fileRepositoryId: repoId,
            type: fileTypeFilter,
            limit,
            offset,
          });
          if (cancelled) return;
          allFilesData = allFilesData.concat(page);
          if (page.length < limit) break;
          offset += limit;
        }
        if (!cancelled) {
          setAllFileRepositoryFiles(allFilesData);
        }
      } catch {
        // Non-critical: selected-file resolution falls back to the current page
      }
    }
    loadAllFiles();
    return () => {
      cancelled = true;
    };
  }, [selectedFileRepository, fileTypeFilter]);

  useEffect(() => {
    if (selectedIds.length === 0 || allFileRepositoryFiles.length === 0) {
      return;
    }

    const selectedSet = new Set(selectedIds);
    setSelectedFilesMap((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const file of allFileRepositoryFiles) {
        if (selectedSet.has(file.id) && prev[file.id] !== file) {
          next[file.id] = file;
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [allFileRepositoryFiles, selectedIds]);

  useEffect(() => {
    if (open && selectedFileRepository) {
      setCurrentFolderPath(startFolder);
      loadData(startFolder);
    }
  }, [open, selectedFileRepository, loadData, startFolder]);

  const allFolderPaths = useMemo(() => {
    const paths = new Set<string>();

    for (const folder of fileRepositoryFolders) {
      if (folder.path) {
        paths.add(folder.path);
      }
    }

    for (const file of allFileRepositoryFiles) {
      const folderPath = file.folder_path || '';
      if (!folderPath) continue;
      const parts = folderPath.split('/').filter(Boolean);
      let running = '';
      for (const part of parts) {
        running = joinFolderPath(running, part);
        paths.add(running);
      }
    }

    return Array.from(paths).sort((a, b) => a.localeCompare(b));
  }, [allFileRepositoryFiles, fileRepositoryFolders]);

  const directChildFolders = useMemo(
    () => listDirectChildFolders(allFolderPaths, currentFolderPath),
    [allFolderPaths, currentFolderPath],
  );

  const resourceItems = useMemo(() => {
    const items: ResourceItem[] = [];

    for (const folderPath of directChildFolders) {
      const name = folderPath.split('/').pop() || folderPath;
      items.push({
        id: `folder:${folderPath}`,
        name,
        type: 'folder',
        path: folderPath,
        raw: null,
      });
    }

    for (const file of files) {
      items.push({
        id: file.id,
        name: file.filename,
        type: 'file',
        path: file.folder_path || '',
        size: file.size_bytes,
        updatedAt: file.created_at,
        raw: file,
      });
    }

    return items;
  }, [directChildFolders, files]);

  const browserColumns: Column<ResourceItem>[] = [
    {
      header: 'Size',
      accessor: (item) => (
        <span className="text-muted-foreground">
          {item.type === 'file' && item.size !== undefined ? formatBytes(item.size) : '--'}
        </span>
      ),
      sortValue: (item) => item.size ?? 0,
      filterValue: (item) => (item.size !== undefined ? String(item.size) : ''),
    },
    {
      header: 'Created',
      accessor: (item) => (
        <span className="text-muted-foreground text-sm">
          {item.updatedAt ? new Date(item.updatedAt).toLocaleString() : '--'}
        </span>
      ),
      sortValue: (item) => item.updatedAt || '',
      filterValue: (item) => item.updatedAt || '',
    },
  ];

  const activeRepository = fileRepositories.find((repo) => repo.id === selectedFileRepository);
  // While the restriction names another repository than the one shown (its
  // list is still loading, or it does not exist), nothing may be confirmed.
  const repositoryMatches =
    activeRepository !== undefined &&
    (!wantedRepositoryName || activeRepository.name === wantedRepositoryName);

  const handleConfirm = () => {
    if (!repositoryMatches) return;
    const selectedFiles = selectedIds
      .map((id) => selectedFilesMap[id] ?? allFileRepositoryFiles.find((f) => f.id === id))
      .filter((file): file is StoredFileSummary => file !== undefined);
    onConfirm(selectedFiles, activeRepository);
    onOpenChange(false);
  };

  const handleSelectionChange = useCallback(
    (newSelectedIds: string[]) => {
      setSelectedIds(newSelectedIds);
      setSelectedFilesMap((prev) => {
        const next: Record<string, StoredFileSummary> = {};

        for (const id of newSelectedIds) {
          const fromCurrentPage = files.find((f) => f.id === id);
          const fromRepositoryCache = allFileRepositoryFiles.find((f) => f.id === id);
          const existing = prev[id];
          const resolved = fromCurrentPage ?? fromRepositoryCache ?? existing;
          if (resolved) {
            next[id] = resolved;
          }
        }

        return next;
      });
    },
    [allFileRepositoryFiles, files],
  );

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="!max-w-[95vw] w-[1200px] h-[90vh] flex flex-col">
        <DialogHeader>
          <DialogTitle>Browse File Repositories</DialogTitle>
          <DialogDescription>Select files from a file repository.</DialogDescription>
        </DialogHeader>

        <div className="flex-1 overflow-hidden flex flex-col gap-4 py-4">
          <div className="flex items-center gap-4">
            <div className="flex-1 space-y-1">
              <Label htmlFor="repo-select" className="text-xs">
                File Repository
              </Label>
              <Select
                value={selectedFileRepository || ''}
                onValueChange={setSelectedFileRepository}
              >
                <SelectTrigger id="repo-select">
                  <SelectValue placeholder="Select file repository" />
                </SelectTrigger>
                <SelectContent>
                  {fileRepositories.map((repo) => (
                    <SelectItem key={repo.id} value={repo.id}>
                      {repo.name} {repo.is_default && !repo.shared && '(default)'}
                      {repo.shared && '(shared)'}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>

          {error && (
            <div className="bg-destructive/10 border border-destructive/20 rounded-lg p-3">
              <p className="text-sm text-destructive">{error}</p>
            </div>
          )}

          <div className="flex-1 overflow-y-auto min-h-[300px]">
            <ResourceBrowser
              items={resourceItems}
              currentPath={currentFolderPath}
              onNavigate={(path) => {
                setCurrentFolderPath(path);
                loadData(path);
              }}
              columns={browserColumns}
              selectionMode={selectionMode}
              selectedIds={selectedIds}
              onSelectionChange={handleSelectionChange}
              isLoading={loading || repositoriesLoading}
              emptyMessage="No files or folders found."
              emptyIcon={<HardDrive className="h-12 w-12" />}
            />
          </div>
        </div>

        <DialogFooter className="mt-auto pt-4 border-t">
          <div className="flex items-center justify-between w-full">
            <div className="text-sm text-muted-foreground">
              {selectedIds.length} file{selectedIds.length !== 1 ? 's' : ''} selected
            </div>
            <div className="flex gap-2">
              <Button variant="outline" onClick={() => onOpenChange(false)}>
                Cancel
              </Button>
              <Button
                onClick={handleConfirm}
                disabled={selectedIds.length === 0 || !repositoryMatches || repositoriesLoading}
              >
                Confirm Selection
              </Button>
            </div>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
