// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { useState, useEffect, useCallback, useRef } from 'react';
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
import { getFile, listFileRepositories } from '@/api/client';
import type { FileRepository, StoredFileSummary } from '@/api/contract';
import type { Column } from './DataTable';
import { FileRepositoryBrowser, type FileBrowserItem } from './files/FileRepositoryBrowser';
import { useFileRepositoryBrowser } from '@/hooks/useFileRepositoryBrowser';
import { formatBytes } from '@/lib/folder-utils';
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
  const [error, setError] = useState<string | null>(null);
  const [currentFolderPath, setCurrentFolderPath] = useState('');
  const [selectedIds, setSelectedIds] = useState<string[]>(initialSelectedIds);
  const [selectedFilesMap, setSelectedFilesMap] = useState<Record<string, StoredFileSummary>>({});
  // Earlier picks whose look-up failed, and a counter that retries them.
  const [lookupFailedIds, setLookupFailedIds] = useState<string[]>([]);
  const [lookupAttempt, setLookupAttempt] = useState(0);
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

  const browser = useFileRepositoryBrowser({
    repositoryId: selectedFileRepository,
    folderPath: currentFolderPath,
    fileType: fileTypeFilter,
    enabled: open,
  });

  // When the selected repository changes, clear all repo-scoped state up
  // front so that `Confirm` can never return files from the previous
  // repository.
  //
  // Skip the reset on the initial bootstrap (null -> defaultRepoId) so that
  // `initialSelectedIds` passed in by the caller is preserved when the dialog
  // opens preselected. Leaving an established repository always resets, also
  // for none (a restriction naming a missing repository): otherwise a later
  // null -> B would keep A's selection.
  useEffect(() => {
    const previous = previousFileRepositoryRef.current;
    const current = selectedFileRepository;
    if (previous && previous !== current) {
      setSelectedIds([]);
      setSelectedFilesMap({});
      setCurrentFolderPath('');
    }
    previousFileRepositoryRef.current = current;
  }, [selectedFileRepository]);

  // Each opening starts in the folder the caller names.
  useEffect(() => {
    if (open && selectedFileRepository) {
      setCurrentFolderPath(startFolder);
    }
  }, [open, selectedFileRepository, startFolder]);

  // Files picked before the dialog opened may sit in folders this browser
  // never lists; fetch those few by id so Confirm can return them.
  const { setSearch } = browser;
  useEffect(() => {
    if (!open) {
      setSearch('');
      return;
    }
    const unresolved = initialSelectedIds.filter((id) => !selectedFilesMap[id]);
    setLookupFailedIds([]);
    if (unresolved.length === 0) return;
    let cancelled = false;
    Promise.allSettled(unresolved.map((id) => getFile(id))).then((results) => {
      if (cancelled) return;
      const found = results.flatMap((result) =>
        result.status === 'fulfilled' ? [result.value as StoredFileSummary] : [],
      );
      setLookupFailedIds(unresolved.filter((_, index) => results[index].status === 'rejected'));
      if (found.length === 0) return;
      setSelectedFilesMap((prev) => {
        const next = { ...prev };
        for (const file of found) next[file.id] = file;
        return next;
      });
    });
    return () => {
      cancelled = true;
    };
    // selectedFilesMap is read for what is already known, not as a trigger.
  }, [open, initialSelectedIds, setSearch, lookupAttempt]);

  const browserColumns: Column<FileBrowserItem>[] = [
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

  // A selected file not looked up yet would be dropped on Confirm.
  const unresolvedIds = selectedIds.filter((id) => !selectedFilesMap[id]);
  const failedIds = unresolvedIds.filter((id) => lookupFailedIds.includes(id));

  const handleConfirm = () => {
    if (!repositoryMatches || unresolvedIds.length > 0) return;
    const selectedFiles = selectedIds.map((id) => selectedFilesMap[id]);
    onConfirm(selectedFiles, activeRepository);
    onOpenChange(false);
  };

  const handleSelectionChange = useCallback(
    (newSelectedIds: string[], loadedFiles: StoredFileSummary[]) => {
      setSelectedIds(newSelectedIds);
      setSelectedFilesMap((prev) => {
        const next: Record<string, StoredFileSummary> = {};
        const loaded = new Map(loadedFiles.map((file) => [file.id, file]));
        for (const id of newSelectedIds) {
          const resolved = loaded.get(id) ?? prev[id];
          if (resolved) next[id] = resolved;
        }
        return next;
      });
    },
    [],
  );

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="!max-w-[95vw] w-[1200px] h-[90vh] flex flex-col">
        <DialogHeader>
          <DialogTitle>Browse File Repositories</DialogTitle>
          <DialogDescription>Select files from a file repository.</DialogDescription>
        </DialogHeader>

        <div className="flex-1 min-h-0 overflow-hidden flex flex-col gap-4 py-4">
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

          {failedIds.length > 0 && (
            <div
              role="alert"
              className="flex flex-wrap items-center justify-between gap-2 bg-destructive/10 border border-destructive/20 rounded-lg p-3"
            >
              <p className="text-sm text-destructive">
                {failedIds.length === 1
                  ? '1 file picked earlier could not be loaded.'
                  : `${failedIds.length} files picked earlier could not be loaded.`}
              </p>
              <div className="flex gap-2">
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => setLookupAttempt((attempt) => attempt + 1)}
                >
                  Try again
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() =>
                    setSelectedIds((ids) => ids.filter((id) => !failedIds.includes(id)))
                  }
                >
                  Remove from selection
                </Button>
              </div>
            </div>
          )}

          <div className="flex-1 min-h-0 overflow-y-auto">
            <FileRepositoryBrowser
              browser={browser}
              folderPath={currentFolderPath}
              onNavigate={setCurrentFolderPath}
              columns={browserColumns}
              selectionMode={selectionMode}
              selectedIds={selectedIds}
              onSelectionChange={handleSelectionChange}
              loading={repositoriesLoading}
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
                disabled={
                  selectedIds.length === 0 ||
                  unresolvedIds.length > 0 ||
                  !repositoryMatches ||
                  repositoriesLoading
                }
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
