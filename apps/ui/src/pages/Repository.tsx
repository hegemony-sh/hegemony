// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Repository - the file repository browser: folders, uploads, and downloads.
 *
 * This is the shared file store flows read from, so the page is a real file
 * manager (upload with tags and attributes, move, download, delete) rather than a list.
 * It resolves which repository to show from the configured set, defaulting to
 * the default one.
 */

import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import {
  type BlockerFunction,
  useBeforeUnload,
  useBlocker,
  useNavigate,
  useSearchParams,
} from 'react-router-dom';
import {
  Copy,
  Download,
  Upload,
  Link,
  HardDrive,
  Hash,
  Info,
  PenLine,
  Tags,
  Trash2,
  FolderPlus,
  FolderPen,
  FolderMinus,
  FolderInput,
} from 'lucide-react';
import { useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import {
  apiErrorDetail,
  createFileRepositoryFolder,
  deleteFileRepositoryFolder,
  listFileRepositories,
  moveFile,
  renameFileRepositoryFolder,
  updateFile,
  importFile,
  getFileDownloadUrl,
  deleteFile,
} from '../api/client';
import type {
  FileImportRequest,
  FileRepository,
  StoredFile,
  StoredFileSummary,
  StoredFileUpdate,
} from '../api/contract';
import { useAuth } from '@/auth';
import type { BulkActionToolbarAction } from '../components/BulkActionToolbar';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { Column } from '../components/DataTable';
import type { RowAction } from '../components/RowActions';
import { EmptyState } from '../components/EmptyState';
import { PageHeader } from '../layout/PageHeader';
import { Button } from '@/components/ui/button';
import { ErrorBanner } from '@/components/ui/error-banner';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { TagChipInput, chipsToTags, tagsToChips } from '@/components/TagChipInput';
import { TagList } from '@/components/TagBadge';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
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
import { EditFileTagsDialog } from '@/components/files/EditFileTagsDialog';
import {
  FileRepositoryBrowser,
  type FileBrowserItem,
} from '@/components/files/FileRepositoryBrowser';
import { MoveFilesDialog } from '@/components/files/MoveFilesDialog';
import type { DroppedFile } from '@/components/files/UploadDropzone';
import { UploadProgressPanel } from '@/components';
import { RenameFileDialog } from '@/components/files/RenameFileDialog';
import { useFileRepositoryBrowser } from '@/hooks/useFileRepositoryBrowser';
import { useFileUploads } from '@/hooks/useFileUploads';
import { fileRefFromStoredFile } from '@/lib/fileRefs';
import { queryKeys } from '@/lib/queries';
import {
  formatBytes,
  joinFolderPath,
  listDirectChildFolders,
  parentFolderPath,
} from '@/lib/folder-utils';
import { formatDateTime, formatShortDate } from '@/lib/formatters';

/** An action on files picked from the row menu or the bulk bar. */
type FileAction = { kind: 'rename' | 'move' | 'tags' | 'delete'; files: StoredFileSummary[] };

/** Requests sent at once by a bulk action; the rest wait their turn. */
const BULK_CONCURRENCY = 6;

/** Runs *action* on every file, a few at a time; returns the files it failed on. */
async function forEachFile(
  files: StoredFileSummary[],
  action: (file: StoredFileSummary) => Promise<unknown>,
): Promise<{ file: StoredFileSummary; reason: string }[]> {
  const failed: { file: StoredFileSummary; reason: string }[] = [];
  for (let start = 0; start < files.length; start += BULK_CONCURRENCY) {
    const batch = files.slice(start, start + BULK_CONCURRENCY);
    const results = await Promise.allSettled(batch.map(action));
    results.forEach((result, index) => {
      if (result.status === 'rejected') {
        const reason =
          apiErrorDetail(result.reason) ??
          (result.reason instanceof Error ? result.reason.message : 'Request failed');
        failed.push({ file: batch[index], reason });
      }
    });
  }
  return failed;
}

/** The attributes typed as JSON in the upload and import dialogs; undefined when empty. */
function parseAttributesJson(text: string): Record<string, unknown> | undefined {
  if (!text.trim()) return undefined;
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    throw new Error('Attributes must be a JSON object, for example {"platform": "iosxe"}');
  }
  if (value === null || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error('Attributes must be a JSON object, for example {"platform": "iosxe"}');
  }
  return value as Record<string, unknown>;
}

export default function FileRepositoriesPage() {
  const { hasRole } = useAuth();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const [repositories, setRepositories] = useState<FileRepository[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // ?repo=&folder= are the selection, not a copy of it: deep links, the
  // picker, folder navigation and browser back/forward all read and write the
  // same place. Mirroring them into component state raced with POPs — the
  // mirror wrote the outgoing selection back over the URL a POP had just
  // restored. The values are validated against the loaded repository list
  // below; an unknown repo falls back to the default.
  const selectedRepository = searchParams.get('repo');
  const currentFolderPath = searchParams.get('folder') ?? '';

  // Selection writes replace rather than push: browsing folders is not a
  // history trail, and every step would otherwise need its own Back press.
  const setSelectedRepository = useCallback(
    (value: string | null) => {
      setSearchParams(
        (params) => {
          const next = new URLSearchParams(params);
          if (value) {
            next.set('repo', value);
          } else {
            next.delete('repo');
          }
          // A folder path only means something inside the repository it came
          // from, so a switch drops it in the same write.
          if (next.get('repo') !== params.get('repo')) {
            next.delete('folder');
          }
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const setCurrentFolderPath = useCallback(
    (value: string) => {
      setSearchParams(
        (params) => {
          const next = new URLSearchParams(params);
          if (value) {
            next.set('folder', value);
          } else {
            next.delete('folder');
          }
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  // Modal states
  const [showUploadModal, setShowUploadModal] = useState(false);
  const [showImportModal, setShowImportModal] = useState(false);
  const [fileAction, setFileAction] = useState<FileAction | null>(null);
  // Ticked files, for the bulk bar. Cleared when the list shows something else.
  const [selectedIds, setSelectedIds] = useState<string[]>([]);

  // Upload form
  const [uploadFiles, setUploadFiles] = useState<File[]>([]);
  const [uploadTags, setUploadTags] = useState<string[]>([]);
  const [uploadAttributes, setUploadAttributes] = useState('');

  // Import form
  const [importUrl, setImportUrl] = useState('');
  const [importFilename, setImportFilename] = useState('');
  const [importSha256, setImportSha256] = useState('');
  const [importTags, setImportTags] = useState<string[]>([]);
  const [importAttributes, setImportAttributes] = useState('');
  const [importing, setImporting] = useState(false);

  // Folder CRUD state
  const [showCreateFolderModal, setShowCreateFolderModal] = useState(false);
  const [showRenameFolderModal, setShowRenameFolderModal] = useState(false);
  const [showDeleteFolderModal, setShowDeleteFolderModal] = useState(false);
  const [createParentPath, setCreateParentPath] = useState('');
  const [newFolderName, setNewFolderName] = useState('');
  const [renameFromPath, setRenameFromPath] = useState('');
  const [renameToName, setRenameToName] = useState('');
  const [deleteFolderPath, setDeleteFolderPath] = useState('');

  const loadRepositories = useCallback(async () => {
    try {
      setRepositories(await listFileRepositories());
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load data');
    } finally {
      setLoading(false);
    }
  }, []);

  // A ?repo= the list does not hold yet must not fetch: it is replaced below.
  const browserRepositoryId =
    selectedRepository && repositories.some((repo) => repo.id === selectedRepository)
      ? selectedRepository
      : null;
  const browser = useFileRepositoryBrowser({
    repositoryId: browserRepositoryId,
    folderPath: currentFolderPath,
  });
  const refreshFiles = browser.refresh;

  // Each stored file refreshes the repository it went into (not the one on
  // screen, which may have changed meanwhile), at most once every half second.
  const queryClient = useQueryClient();
  const refreshTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const repositoriesToRefresh = useRef(new Set<string>());
  useEffect(() => () => clearTimeout(refreshTimer.current ?? undefined), []);
  const refreshSoon = useCallback(
    (stored: StoredFile) => {
      repositoriesToRefresh.current.add(stored.file_repository_id);
      if (refreshTimer.current) return;
      refreshTimer.current = setTimeout(() => {
        refreshTimer.current = null;
        const ids = [...repositoriesToRefresh.current];
        repositoriesToRefresh.current.clear();
        for (const id of ids) {
          void queryClient.invalidateQueries({ queryKey: queryKeys.fileRepositoryBrowser(id) });
        }
      }, 500);
    },
    [queryClient],
  );
  const uploads = useFileUploads(browserRepositoryId ?? '', refreshSoon);

  // Leaving the page stops the uploads, so ask first. Changing the folder or
  // repository only changes the search, and the uploads carry on.
  const uploading = uploads.active > 0;
  const leaveBlocker = useBlocker(
    useCallback<BlockerFunction>(
      ({ currentLocation, nextLocation }) =>
        uploading && currentLocation.pathname !== nextLocation.pathname,
      [uploading],
    ),
  );
  useBeforeUnload(
    useCallback(
      (event: BeforeUnloadEvent) => {
        if (!uploading) return;
        event.preventDefault();
        event.returnValue = '';
      },
      [uploading],
    ),
  );

  useEffect(() => {
    setSelectedIds([]);
  }, [browserRepositoryId, currentFolderPath, browser.appliedSearch, browser.scope]);

  // Only files still listed count: a refresh can drop a ticked file.
  const selectedFiles = useMemo(() => {
    const wanted = new Set(selectedIds);
    return browser.files.filter((file) => wanted.has(file.id));
  }, [browser.files, selectedIds]);

  // Auto-select the caller org's default repository. Shared-org rows can also
  // carry a default flag (it is per-org), so prefer own-org rows. A ?repo= deep
  // link that no longer resolves falls back to the same pick.
  useEffect(() => {
    if (repositories.length === 0) {
      return;
    }
    if (selectedRepository && repositories.some((repo) => repo.id === selectedRepository)) {
      return;
    }
    const fallback =
      repositories.find((repo) => repo.is_default && !repo.shared) ??
      repositories.find((repo) => !repo.shared) ??
      repositories[0];
    setSelectedRepository(fallback.id);
  }, [repositories, selectedRepository, setSelectedRepository]);

  const allFolderPaths = browser.folderPaths;

  // The folder's own contents, whatever a search currently lists.
  const directChildFolders = useMemo(
    () => listDirectChildFolders(allFolderPaths, currentFolderPath),
    [allFolderPaths, currentFolderPath],
  );
  const currentFolderFileCount =
    browser.folders.find((folder) => folder.path === currentFolderPath)?.file_count ?? 0;

  useEffect(() => {
    if (createParentPath && !allFolderPaths.includes(createParentPath)) {
      setCreateParentPath(currentFolderPath);
    }
    if (renameFromPath && !allFolderPaths.includes(renameFromPath)) {
      setRenameFromPath('');
      setRenameToName('');
    }
    if (deleteFolderPath && !allFolderPaths.includes(deleteFolderPath)) {
      setDeleteFolderPath('');
    }
  }, [allFolderPaths, createParentPath, currentFolderPath, deleteFolderPath, renameFromPath]);

  useEffect(() => {
    setCreateParentPath(currentFolderPath);
  }, [currentFolderPath]);

  // Folder-dialog scratch state is repository-scoped; the folder itself is
  // cleared by setSelectedRepository, in the same URL write as the switch.
  useEffect(() => {
    setCreateParentPath('');
    setRenameFromPath('');
    setRenameToName('');
    setDeleteFolderPath('');
  }, [selectedRepository]);

  useEffect(() => {
    loadRepositories();
  }, [loadRepositories]);

  // The dialog queues its files into the open folder; the panel shows progress.
  const handleUpload = () => {
    if (uploadFiles.length === 0 || !browserRepositoryId) return;
    let attributes: Record<string, unknown> | undefined;
    try {
      attributes = parseAttributesJson(uploadAttributes);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Invalid attributes');
      return;
    }
    const tags = chipsToTags(uploadTags);
    uploads.add(
      uploadFiles.map((file) => ({ file, folder: currentFolderPath })),
      { tags: Object.keys(tags).length > 0 ? tags : undefined, attributes },
    );
    setShowUploadModal(false);
    setUploadFiles([]);
    setUploadTags([]);
    setUploadAttributes('');
  };

  // Dropped files go into the folder they were dropped on, keeping the
  // folders they were dragged in with.
  const handleDroppedFiles = (files: DroppedFile[], destination: string) => {
    uploads.add(
      files.map(({ file, path }) => {
        const subfolders = path.split('/').filter(Boolean).slice(0, -1).join('/');
        return { file, folder: subfolders ? joinFolderPath(destination, subfolders) : destination };
      }),
    );
  };

  const handleImport = async () => {
    if (!importUrl || !selectedRepository) return;

    setImporting(true);
    setError(null);

    try {
      const request: FileImportRequest = {
        url: importUrl,
        type: 'file',
        sha256: importSha256 || undefined,
        filename: importFilename || undefined,
        tags: chipsToTags(importTags),
        attributes: parseAttributesJson(importAttributes),
        folder_path: currentFolderPath || undefined,
      };
      await importFile(selectedRepository, request);
      setShowImportModal(false);
      setImportUrl('');
      setImportFilename('');
      setImportSha256('');
      setImportTags([]);
      setImportAttributes('');
      await refreshFiles();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Import failed');
    } finally {
      setImporting(false);
    }
  };

  const handleDownload = async (fileId: string) => {
    try {
      const result = await getFileDownloadUrl(fileId);
      window.open(result.url, '_blank');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to get download URL');
    }
  };

  const copyText = async (text: string, what: string) => {
    if (!window.isSecureContext || !navigator.clipboard?.writeText) {
      setError('Copy unavailable in this context. Use HTTPS/localhost and copy manually.');
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      toast.success(`${what} copied`);
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Unknown clipboard error';
      setError(`Failed to copy ${what.toLowerCase()}: ${message}`);
    }
  };

  /** Runs a row or bulk action on its files and reports the ones that failed. */
  const runFileAction = async (
    files: StoredFileSummary[],
    verb: { done: string; failed: string },
    action: (file: StoredFileSummary) => Promise<unknown>,
  ) => {
    const failed = await forEachFile(files, action);
    // Files that failed stay ticked, so the action can be tried again. Ticks
    // on files outside the action (a row menu used while others are ticked)
    // stay, and so do ticks changed while the requests ran.
    const failedIds = new Set(failed.map(({ file }) => file.id));
    const processedIds = new Set(files.map((file) => file.id));
    setSelectedIds((previous) =>
      previous.filter((id) => !processedIds.has(id) || failedIds.has(id)),
    );
    setFileAction(null);
    if (failed.length === 0) {
      setError(null);
      toast.success(
        files.length === 1
          ? `${files[0].filename} ${verb.done}`
          : `${files.length} files ${verb.done}`,
      );
    } else {
      const names = failed.map(({ file }) => file.filename).join(', ');
      setError(
        `Could not ${verb.failed} ${failed.length} of ${files.length} ${
          files.length === 1 ? 'file' : 'files'
        } (${names}): ${failed[0].reason}`,
      );
    }
    await refreshFiles();
  };

  const handleDeleteFiles = (files: StoredFileSummary[]) =>
    runFileAction(files, { done: 'deleted', failed: 'delete' }, (file) => deleteFile(file.id));

  const handleMoveFiles = (files: StoredFileSummary[], destination: string) =>
    runFileAction(files, { done: 'moved', failed: 'move' }, (file) =>
      moveFile(file.id, { destination_folder_path: destination || undefined }),
    );

  const handleRenameFile = (file: StoredFileSummary, filename: string) =>
    runFileAction([file], { done: `renamed to ${filename}`, failed: 'rename' }, () =>
      updateFile(file.id, { filename }),
    );

  const handleEditTags = (files: StoredFileSummary[], update: StoredFileUpdate) =>
    runFileAction(files, { done: 'updated', failed: 'update' }, (file) =>
      updateFile(file.id, update),
    );

  const handleCreateFolder = async () => {
    if (!selectedRepository || !newFolderName.trim()) return;

    const fullPath = joinFolderPath(createParentPath, newFolderName);
    if (!fullPath) return;

    try {
      await createFileRepositoryFolder(selectedRepository, fullPath);
      setNewFolderName('');
      setShowCreateFolderModal(false);
      setCurrentFolderPath(fullPath);
      await refreshFiles();
    } catch (err) {
      setShowCreateFolderModal(false);
      setError(err instanceof Error ? err.message : 'Create folder failed');
    }
  };

  const handleRenameFolder = async () => {
    if (!selectedRepository || !renameFromPath.trim() || !renameToName.trim()) return;

    const destinationPath = joinFolderPath(parentFolderPath(renameFromPath), renameToName);
    if (!destinationPath) return;

    try {
      await renameFileRepositoryFolder(selectedRepository, {
        from_path: renameFromPath.trim(),
        to_path: destinationPath,
      });
      setRenameFromPath('');
      setRenameToName('');
      setShowRenameFolderModal(false);
      if (currentFolderPath === renameFromPath) {
        setCurrentFolderPath(destinationPath);
      } else if (currentFolderPath.startsWith(`${renameFromPath}/`)) {
        setCurrentFolderPath(
          `${destinationPath}/${currentFolderPath.slice(renameFromPath.length + 1)}`,
        );
      }
      await refreshFiles();
    } catch (err) {
      setShowRenameFolderModal(false);
      setError(err instanceof Error ? err.message : 'Rename folder failed');
    }
  };

  const handleDeleteFolder = async () => {
    if (!selectedRepository || !deleteFolderPath.trim()) return;

    try {
      await deleteFileRepositoryFolder(selectedRepository, deleteFolderPath.trim());
      const parentPath = parentFolderPath(deleteFolderPath.trim());
      setDeleteFolderPath('');
      setShowDeleteFolderModal(false);
      setCurrentFolderPath(parentPath);
      await refreshFiles();
    } catch (err) {
      setShowDeleteFolderModal(false);
      setError(err instanceof Error ? err.message : 'Delete folder failed');
    }
  };

  // Shared-org repositories are read-only for this org: hide every mutating
  // affordance (the API 404s them anyway).
  const selectedIsShared =
    repositories.find((repo) => repo.id === selectedRepository)?.shared ?? false;

  const fileActions = (file: StoredFileSummary): RowAction[] => {
    const repoName = repositories.find((repo) => repo.id === file.file_repository_id)?.name ?? '';
    const actions: RowAction[] = [
      {
        label: 'Details',
        icon: <Info className="h-4 w-4" />,
        onClick: () => navigate(`/file-repositories/files/${file.id}`),
      },
      {
        label: 'Download',
        icon: <Download className="h-4 w-4" />,
        onClick: () => void handleDownload(file.id),
      },
      {
        label: 'Copy file reference',
        icon: <Copy className="h-4 w-4" />,
        onClick: () =>
          // The JSON form, which a flow field and the API accept as it is.
          void copyText(JSON.stringify(fileRefFromStoredFile(file, repoName)), 'File reference'),
      },
      {
        label: 'Copy file ID',
        icon: <Hash className="h-4 w-4" />,
        onClick: () => void copyText(file.id, 'File ID'),
      },
    ];
    if (selectedIsShared) return actions;
    return [
      ...actions,
      {
        label: 'Rename…',
        icon: <PenLine className="h-4 w-4" />,
        onClick: () => setFileAction({ kind: 'rename', files: [file] }),
      },
      {
        label: 'Edit tags…',
        icon: <Tags className="h-4 w-4" />,
        onClick: () => setFileAction({ kind: 'tags', files: [file] }),
      },
      {
        label: 'Move…',
        icon: <FolderInput className="h-4 w-4" />,
        onClick: () => setFileAction({ kind: 'move', files: [file] }),
      },
      {
        label: 'Delete',
        icon: <Trash2 className="h-4 w-4" />,
        variant: 'destructive',
        onClick: () => setFileAction({ kind: 'delete', files: [file] }),
      },
    ];
  };

  const bulkActions: BulkActionToolbarAction[] = [
    {
      label: 'Move…',
      icon: <FolderInput className="h-4 w-4" />,
      variant: 'outline',
      onClick: () => setFileAction({ kind: 'move', files: selectedFiles }),
    },
    {
      label: 'Edit tags…',
      icon: <Tags className="h-4 w-4" />,
      variant: 'outline',
      onClick: () => setFileAction({ kind: 'tags', files: selectedFiles }),
    },
    {
      label: 'Delete',
      icon: <Trash2 className="h-4 w-4" />,
      variant: 'destructive',
      onClick: () => setFileAction({ kind: 'delete', files: selectedFiles }),
    },
  ];

  const actionFiles = fileAction?.files ?? [];
  const closeFileAction = (open: boolean) => {
    if (!open) setFileAction(null);
  };

  const browserColumns: Column<FileBrowserItem>[] = [
    {
      header: 'Size',
      accessor: (item) => (
        <span className="text-muted-foreground whitespace-nowrap">
          {item.type === 'file' && item.size !== undefined ? formatBytes(item.size) : '--'}
        </span>
      ),
      sortValue: (item) => item.size ?? 0,
      filterValue: (item) => (item.size !== undefined ? String(item.size) : ''),
    },
    {
      header: 'Tags',
      accessor: (item) => {
        if (item.type === 'folder') return <span className="text-muted-foreground">--</span>;
        const file = item.raw as StoredFileSummary;
        return <TagList tags={file.tags ?? {}} maxVisible={3} compact emptyText="--" />;
      },
      sortValue: (item) =>
        item.type === 'file' ? tagsToChips((item.raw as StoredFileSummary).tags).join(' ') : '',
      filterValue: (item) =>
        item.type === 'file' ? tagsToChips((item.raw as StoredFileSummary).tags).join(' ') : '',
    },
    {
      header: 'Created',
      accessor: (item) =>
        item.updatedAt ? (
          <span
            className="text-muted-foreground text-sm whitespace-nowrap"
            title={formatDateTime(item.updatedAt)}
          >
            {formatShortDate(item.updatedAt)}
          </span>
        ) : (
          <span className="text-muted-foreground">--</span>
        ),
      sortValue: (item) => item.updatedAt || '',
      filterValue: (item) => item.updatedAt || '',
    },
  ];

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <PageHeader title="File Repositories">
        <div className="flex flex-wrap items-center gap-2">
          {repositories.length > 0 && (
            <Select value={selectedRepository || ''} onValueChange={setSelectedRepository}>
              <SelectTrigger className="w-72 max-w-full" aria-label="File repository">
                <HardDrive className="h-4 w-4 text-muted-foreground" aria-hidden="true" />
                <SelectValue placeholder="Select file repository" />
              </SelectTrigger>
              <SelectContent>
                {repositories.map((repo) => (
                  <SelectItem key={repo.id} value={repo.id}>
                    {repo.name} {repo.is_default && !repo.shared && '(default)'}
                    {repo.shared && '(shared)'}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          )}
          {hasRole('admin') && (
            <Button variant="outline" onClick={() => navigate('/settings/file-repositories')}>
              Manage Repositories
            </Button>
          )}
        </div>
      </PageHeader>

      {error && <ErrorBanner error={error} />}

      {repositories.length === 0 ? (
        <EmptyState
          title="No File Repository Configured"
          description={
            hasRole('admin')
              ? 'Open Settings to create the default file repository before managing files.'
              : 'A file repository has not been configured yet. Contact an administrator to configure one in Settings.'
          }
          icon={<HardDrive className="h-12 w-12" />}
          action={
            hasRole('admin') ? (
              <Button onClick={() => navigate('/settings/file-repositories')}>
                Open Repository Settings
              </Button>
            ) : undefined
          }
        />
      ) : (
        <FileRepositoryBrowser
          browser={browser}
          folderPath={currentFolderPath}
          onNavigate={setCurrentFolderPath}
          onFileClick={(file) => navigate(`/file-repositories/files/${file.id}`)}
          columns={browserColumns}
          showFolderTree
          selectionMode={selectedIsShared ? 'none' : 'bulk'}
          selectedIds={selectedIds}
          onSelectionChange={(ids) => setSelectedIds(ids)}
          fileActions={fileActions}
          bulkActions={bulkActions}
          onDropFiles={
            selectedIsShared ? undefined : (files, to) => void handleMoveFiles(files, to)
          }
          onUploadFiles={selectedIsShared || !browserRepositoryId ? undefined : handleDroppedFiles}
          // Until the default repository is picked there is nothing to list.
          loading={!browserRepositoryId}
          actions={
            selectedIsShared ? undefined : (
              <div className="flex flex-wrap gap-2">
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => {
                    setCreateParentPath(currentFolderPath);
                    setShowCreateFolderModal(true);
                  }}
                >
                  <FolderPlus className="h-4 w-4 mr-2" />
                  New folder
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => {
                    setRenameFromPath(currentFolderPath);
                    setShowRenameFolderModal(true);
                  }}
                  disabled={!currentFolderPath}
                >
                  <FolderPen className="h-4 w-4 mr-2" />
                  Rename folder
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => {
                    setDeleteFolderPath(currentFolderPath);
                    setShowDeleteFolderModal(true);
                  }}
                  title="Only an empty folder can be deleted"
                  disabled={
                    !currentFolderPath ||
                    currentFolderFileCount > 0 ||
                    directChildFolders.length > 0
                  }
                >
                  <FolderMinus className="h-4 w-4 mr-2" />
                  Delete folder
                </Button>
                <Button variant="outline" size="sm" onClick={() => setShowImportModal(true)}>
                  <Link className="h-4 w-4 mr-2" />
                  Import from URL
                </Button>
                <Button size="sm" onClick={() => setShowUploadModal(true)}>
                  <Upload className="h-4 w-4 mr-2" />
                  Upload
                </Button>
              </div>
            )
          }
          emptyMessage="No files or folders found."
          emptyIcon={<HardDrive className="h-12 w-12" />}
          emptyAction={
            selectedIsShared ? undefined : (
              <div className="flex gap-2">
                <Button variant="outline" onClick={() => setShowImportModal(true)}>
                  <Link className="h-4 w-4 mr-2" />
                  Import from URL
                </Button>
                <Button onClick={() => setShowUploadModal(true)}>
                  <Upload className="h-4 w-4 mr-2" />
                  Upload
                </Button>
              </div>
            )
          }
        />
      )}

      <UploadProgressPanel uploads={uploads} />

      <ConfirmDialog
        open={leaveBlocker.state === 'blocked'}
        onOpenChange={(open) => {
          if (!open && leaveBlocker.state === 'blocked') leaveBlocker.reset();
        }}
        title="Stop the uploads?"
        description={`${uploads.active} ${uploads.active === 1 ? 'file is' : 'files are'} still uploading. Leaving this page stops ${uploads.active === 1 ? 'it' : 'them'}; files already uploaded stay.`}
        confirmLabel="Stop and leave"
        cancelLabel="Stay on page"
        variant="destructive"
        onConfirm={() => leaveBlocker.proceed?.()}
      />

      {/* Upload Modal */}
      <Dialog open={showUploadModal} onOpenChange={setShowUploadModal}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Upload files</DialogTitle>
            <DialogDescription>
              Files upload into {currentFolderPath ? `folder ${currentFolderPath}` : 'the root'}.
              You can also drop files on the list or on a folder.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
            <div className="space-y-2">
              <Label htmlFor="file">Files</Label>
              <Input
                id="file"
                type="file"
                multiple
                onChange={(e) => setUploadFiles(Array.from(e.target.files ?? []))}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="upload-tags">Tags (optional)</Label>
              <TagChipInput
                id="upload-tags"
                values={uploadTags}
                onChange={setUploadTags}
                placeholder="role=firmware"
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="upload-attributes">Attributes (JSON, optional)</Label>
              <Input
                id="upload-attributes"
                placeholder='{"platform": "iosxe", "version": "17.09.01"}'
                value={uploadAttributes}
                onChange={(e) => setUploadAttributes(e.target.value)}
              />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setShowUploadModal(false)}>
              Cancel
            </Button>
            <Button onClick={handleUpload} disabled={uploadFiles.length === 0}>
              {uploadFiles.length > 1 ? `Upload ${uploadFiles.length} files` : 'Upload'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Import Modal */}
      <Dialog open={showImportModal} onOpenChange={setShowImportModal}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Import from URL</DialogTitle>
            <DialogDescription>
              Download a file from an HTTP(S) URL into{' '}
              {currentFolderPath ? `folder ${currentFolderPath}` : 'the root'}.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
            <div className="space-y-2">
              <Label htmlFor="url">
                URL <span className="text-destructive">*</span>
              </Label>
              <Input
                id="url"
                type="url"
                placeholder="https://example.com/firmware.bin"
                value={importUrl}
                onChange={(e) => setImportUrl(e.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="filename">Filename (optional)</Label>
              <Input
                id="filename"
                placeholder="Override filename"
                value={importFilename}
                onChange={(e) => setImportFilename(e.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="sha256">Expected SHA-256 (optional)</Label>
              <Input
                id="sha256"
                placeholder="64-character hex hash"
                value={importSha256}
                onChange={(e) => setImportSha256(e.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="import-tags">Tags (optional)</Label>
              <TagChipInput
                id="import-tags"
                values={importTags}
                onChange={setImportTags}
                placeholder="role=firmware"
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="import-attributes">Attributes (JSON, optional)</Label>
              <Input
                id="import-attributes"
                placeholder='{"platform": "ios-xe", "version": "10.3.1"}'
                value={importAttributes}
                onChange={(e) => setImportAttributes(e.target.value)}
              />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setShowImportModal(false)}>
              Cancel
            </Button>
            <Button onClick={handleImport} disabled={!importUrl || importing}>
              {importing ? 'Importing...' : 'Import'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* File actions, from a row menu or the bulk bar */}
      <ConfirmDialog
        open={fileAction?.kind === 'delete'}
        onOpenChange={closeFileAction}
        title={actionFiles.length === 1 ? 'Delete file' : `Delete ${actionFiles.length} files`}
        description={
          actionFiles.length === 1
            ? `Delete ${actionFiles[0].filename}? This cannot be undone.`
            : `Delete ${actionFiles.length} files? This cannot be undone.`
        }
        confirmLabel="Delete"
        onConfirm={() => handleDeleteFiles(actionFiles)}
        variant="destructive"
      />

      <RenameFileDialog
        open={fileAction?.kind === 'rename'}
        onOpenChange={closeFileAction}
        filename={actionFiles[0]?.filename ?? ''}
        onRename={(filename) => handleRenameFile(actionFiles[0], filename)}
      />

      <MoveFilesDialog
        open={fileAction?.kind === 'move'}
        onOpenChange={closeFileAction}
        fileCount={actionFiles.length}
        folders={browser.folders}
        initialPath={currentFolderPath}
        onMove={(destination) => handleMoveFiles(actionFiles, destination)}
      />

      <EditFileTagsDialog
        open={fileAction?.kind === 'tags'}
        onOpenChange={closeFileAction}
        files={actionFiles}
        onSave={(update) => handleEditTags(actionFiles, update)}
      />

      {/* Create Folder Dialog */}
      <Dialog open={showCreateFolderModal} onOpenChange={setShowCreateFolderModal}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Create Folder</DialogTitle>
            <DialogDescription>
              Create a new logical folder inside the current folder.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
            <div className="space-y-2">
              <Label>Parent folder</Label>
              <div className="text-sm font-medium p-2 bg-muted rounded-md">
                {createParentPath || 'root'}
              </div>
            </div>
            <div className="space-y-2">
              <Label>Folder name</Label>
              <Input
                value={newFolderName}
                onChange={(e) => setNewFolderName(e.target.value)}
                placeholder="new-folder"
              />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setShowCreateFolderModal(false)}>
              Cancel
            </Button>
            <Button onClick={handleCreateFolder} disabled={!newFolderName.trim()}>
              Create
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Rename Folder Dialog */}
      <Dialog open={showRenameFolderModal} onOpenChange={setShowRenameFolderModal}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Rename Folder</DialogTitle>
            <DialogDescription>Rename the current logical folder.</DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
            <div className="space-y-2">
              <Label>Current folder</Label>
              <div className="text-sm font-medium p-2 bg-muted rounded-md">{renameFromPath}</div>
            </div>
            <div className="space-y-2">
              <Label>New name</Label>
              <Input
                value={renameToName}
                onChange={(e) => setRenameToName(e.target.value)}
                placeholder="new-name"
              />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setShowRenameFolderModal(false)}>
              Cancel
            </Button>
            <Button
              onClick={handleRenameFolder}
              disabled={!renameFromPath.trim() || !renameToName.trim()}
            >
              Rename
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Delete Folder Dialog */}
      <Dialog open={showDeleteFolderModal} onOpenChange={setShowDeleteFolderModal}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Delete Empty Folder</DialogTitle>
            <DialogDescription>Delete the current logical folder.</DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
            <div className="space-y-2">
              <Label>Folder to delete</Label>
              <div className="text-sm font-medium p-2 bg-muted rounded-md">{deleteFolderPath}</div>
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setShowDeleteFolderModal(false)}>
              Cancel
            </Button>
            <Button
              variant="destructive"
              onClick={handleDeleteFolder}
              disabled={!deleteFolderPath.trim()}
            >
              Delete
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
