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

import { useState, useEffect, useCallback, useMemo } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import {
  Copy,
  Check,
  Download,
  Upload,
  Link,
  HardDrive,
  Trash2,
  FolderPlus,
  FolderPen,
  FolderMinus,
  FolderInput,
} from 'lucide-react';
import {
  createFileRepositoryFolder,
  deleteFileRepositoryFolder,
  listFilesQuery,
  listFileRepositoryFolders,
  listFileRepositories,
  moveFile,
  renameFileRepositoryFolder,
  uploadFile,
  importFile,
  getFileDownloadUrl,
  deleteFile,
} from '../api/client';
import type {
  FileImportRequest,
  FileRepository,
  FileRepositoryFolder,
  StoredFileSummary,
} from '../api/contract';
import { useAuth } from '@/auth';
import { ConfirmDialog } from '../components/ConfirmDialog';
import { Column } from '../components/DataTable';
import { EmptyState } from '../components/EmptyState';
import { PageHeader } from '../layout/PageHeader';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { TagChipInput, chipsToTags, tagsToChips } from '@/components/TagChipInput';
import { TagList } from '@/components/TagBadge';
import { Card, CardContent } from '@/components/ui/card';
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
import { ResourceBrowser, type ResourceItem } from '../components/ResourceBrowser';
import {
  formatBytes,
  joinFolderPath,
  listDirectChildFolders,
  parentFolderPath,
} from '@/lib/folder-utils';

function formatDate(dateStr: string): string {
  return new Date(dateStr).toLocaleString();
}

function truncateSha256(sha256: string): string {
  return sha256.substring(0, 12) + '...';
}

const ROOT_FOLDER_VALUE = '__root__';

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
  const [files, setFiles] = useState<StoredFileSummary[]>([]);
  const [allRepositoryFiles, setAllRepositoryFiles] = useState<StoredFileSummary[]>([]);
  const [folders, setFolders] = useState<FileRepositoryFolder[]>([]);
  const [repositories, setRepositories] = useState<FileRepository[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);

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
  const [deleteConfirmId, setDeleteConfirmId] = useState<string | null>(null);
  const [moveFileId, setMoveFileId] = useState<string | null>(null);
  const [moveDestinationPath, setMoveDestinationPath] = useState('');

  // Upload form
  const [uploadFile_, setUploadFile] = useState<File | null>(null);
  const [uploadTags, setUploadTags] = useState<string[]>([]);
  const [uploadAttributes, setUploadAttributes] = useState('');
  const [uploading, setUploading] = useState(false);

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

  const loadData = useCallback(async () => {
    try {
      const [reposData, filesData] = await Promise.all([
        listFileRepositories(),
        listFilesQuery({
          fileRepositoryId: selectedRepository || undefined,
          folderPath: currentFolderPath,
          limit: 500,
          offset: 0,
        }),
      ]);
      setRepositories(reposData);
      setFiles(filesData);

      // Fetch all files with pagination to ensure complete folder discovery
      let allFilesData: StoredFileSummary[] = [];
      let offset = 0;
      const limit = 1000;
      const maxPages = 50;
      for (let pageNum = 0; pageNum < maxPages; pageNum++) {
        const page = await listFilesQuery({
          fileRepositoryId: selectedRepository || undefined,
          limit,
          offset,
        });
        allFilesData = allFilesData.concat(page);
        if (page.length < limit) break;
        offset += limit;
      }
      setAllRepositoryFiles(allFilesData);

      if (selectedRepository) {
        const folderData = await listFileRepositoryFolders(selectedRepository);
        setFolders(folderData);
      } else {
        setFolders([]);
      }

      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load data');
    } finally {
      setLoading(false);
    }
  }, [currentFolderPath, selectedRepository]);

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

  const allFolderPaths = useMemo(() => {
    const paths = new Set<string>();

    for (const folder of folders) {
      if (folder.path) {
        paths.add(folder.path);
      }
    }

    for (const file of allRepositoryFiles) {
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
  }, [allRepositoryFiles, folders]);

  const directChildFolders = useMemo(
    () => listDirectChildFolders(allFolderPaths, currentFolderPath),
    [allFolderPaths, currentFolderPath],
  );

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
    loadData();
  }, [loadData]);

  const handleUpload = async () => {
    if (!uploadFile_ || !selectedRepository) return;

    setUploading(true);
    setError(null);

    try {
      await uploadFile(selectedRepository, uploadFile_, 'file', undefined, {
        tags: chipsToTags(uploadTags),
        attributes: parseAttributesJson(uploadAttributes),
      });
      setShowUploadModal(false);
      setUploadFile(null);
      setUploadTags([]);
      setUploadAttributes('');
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Upload failed');
    } finally {
      setUploading(false);
    }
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
      };
      await importFile(selectedRepository, request);
      setShowImportModal(false);
      setImportUrl('');
      setImportFilename('');
      setImportSha256('');
      setImportTags([]);
      setImportAttributes('');
      await loadData();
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

  const handleCopyId = async (fileId: string) => {
    if (!window.isSecureContext || !navigator.clipboard?.writeText) {
      setError('Copy unavailable in this context. Use HTTPS/localhost and copy manually.');
      return;
    }

    try {
      await navigator.clipboard.writeText(fileId);
      setCopiedId(fileId);
      setTimeout(() => {
        setCopiedId((current) => (current === fileId ? null : current));
      }, 2000);
    } catch (error) {
      const message = error instanceof Error ? error.message : 'Unknown clipboard error';
      setError(`Failed to copy file ID: ${message}`);
    }
  };

  const handleDelete = async () => {
    if (!deleteConfirmId) return;

    try {
      await deleteFile(deleteConfirmId);
      setDeleteConfirmId(null);
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Delete failed');
    }
  };

  const handleMoveFile = async () => {
    if (!moveFileId) return;

    try {
      await moveFile(moveFileId, {
        destination_folder_path: moveDestinationPath || undefined,
      });
      setMoveFileId(null);
      setMoveDestinationPath('');
      await loadData();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Move failed');
    }
  };

  const handleCreateFolder = async () => {
    if (!selectedRepository || !newFolderName.trim()) return;

    const fullPath = joinFolderPath(createParentPath, newFolderName);
    if (!fullPath) return;

    try {
      await createFileRepositoryFolder(selectedRepository, fullPath);
      setNewFolderName('');
      setShowCreateFolderModal(false);
      setCurrentFolderPath(fullPath);
      await loadData();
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
      await loadData();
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
      await loadData();
    } catch (err) {
      setShowDeleteFolderModal(false);
      setError(err instanceof Error ? err.message : 'Delete folder failed');
    }
  };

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

  // Shared-org repositories are read-only for this org: hide every mutating
  // affordance (the API 404s them anyway).
  const selectedIsShared =
    repositories.find((repo) => repo.id === selectedRepository)?.shared ?? false;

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
      header: 'SHA-256',
      accessor: (item) => {
        if (item.type === 'folder') return <span className="text-muted-foreground">--</span>;
        const file = item.raw as StoredFileSummary;
        return (
          <code className="text-xs bg-muted px-1.5 py-0.5 rounded font-mono">
            {truncateSha256(file.sha256)}
          </code>
        );
      },
      sortValue: (item) => (item.type === 'file' ? (item.raw as StoredFileSummary).sha256 : ''),
      filterValue: (item) => (item.type === 'file' ? (item.raw as StoredFileSummary).sha256 : ''),
    },
    {
      header: 'Source',
      accessor: (item) => {
        if (item.type === 'folder') return <span className="text-muted-foreground">--</span>;
        const file = item.raw as StoredFileSummary;
        return <span className="text-muted-foreground capitalize">{file.source}</span>;
      },
      sortValue: (item) => (item.type === 'file' ? (item.raw as StoredFileSummary).source : ''),
      filterValue: (item) => (item.type === 'file' ? (item.raw as StoredFileSummary).source : ''),
      filterType: 'select',
    },
    {
      header: 'Created',
      accessor: (item) => (
        <span className="text-muted-foreground text-sm">
          {item.updatedAt ? formatDate(item.updatedAt) : '--'}
        </span>
      ),
      sortValue: (item) => item.updatedAt || '',
      filterValue: (item) => item.updatedAt || '',
    },
    {
      header: 'Actions',
      accessor: (item) => {
        if (item.type === 'folder') return null;
        const file = item.raw as StoredFileSummary;
        return (
          <div className="flex items-center gap-1 justify-end">
            <Button
              variant="ghost"
              size="sm"
              onClick={(e) => {
                e.stopPropagation();
                handleCopyId(file.id);
              }}
              title={copiedId === file.id ? 'Copied' : 'Copy File ID'}
            >
              {copiedId === file.id ? (
                <>
                  <Check className="h-4 w-4" />
                  <span className="ml-1 text-xs">Copied</span>
                </>
              ) : (
                <Copy className="h-4 w-4" />
              )}
            </Button>
            <Button
              variant="ghost"
              size="sm"
              onClick={(e) => {
                e.stopPropagation();
                handleDownload(file.id);
              }}
              title="Download"
            >
              <Download className="h-4 w-4" />
            </Button>
            {!selectedIsShared && (
              <>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={(e) => {
                    e.stopPropagation();
                    setMoveFileId(file.id);
                    setMoveDestinationPath('');
                  }}
                  title="Move"
                >
                  <FolderInput className="h-4 w-4" />
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={(e) => {
                    e.stopPropagation();
                    setDeleteConfirmId(file.id);
                  }}
                  title="Delete"
                  className="text-destructive hover:text-destructive"
                >
                  <Trash2 className="h-4 w-4" />
                </Button>
              </>
            )}
          </div>
        );
      },
      sortable: false,
      filterable: false,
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
        <div className="flex items-center gap-2">
          {hasRole('admin') && (
            <Button variant="outline" onClick={() => navigate('/settings/file-repositories')}>
              Manage Repositories
            </Button>
          )}
          {repositories.length > 0 && !selectedIsShared && (
            <>
              <Button variant="outline" onClick={() => setShowImportModal(true)}>
                <Link className="h-4 w-4 mr-2" />
                Import from URL
              </Button>
              <Button onClick={() => setShowUploadModal(true)}>
                <Upload className="h-4 w-4 mr-2" />
                Upload
              </Button>
            </>
          )}
        </div>
      </PageHeader>

      {error && (
        <div className="bg-destructive/10 border border-destructive/20 rounded-lg p-4">
          <p className="text-sm text-destructive">{error}</p>
        </div>
      )}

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
        <Card>
          <CardContent className="pt-6">
            <div className="flex items-center gap-4 mb-4">
              <Label htmlFor="repository-select" className="text-sm">
                File Repository:
              </Label>
              <Select value={selectedRepository || ''} onValueChange={setSelectedRepository}>
                <SelectTrigger className="w-64">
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
            </div>

            <ResourceBrowser
              items={resourceItems}
              currentPath={currentFolderPath}
              onNavigate={setCurrentFolderPath}
              onFileClick={(item) => navigate(`/file-repositories/files/${item.id}`)}
              columns={browserColumns}
              actions={
                selectedIsShared ? undefined : (
                  <div className="flex gap-2">
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => {
                        setCreateParentPath(currentFolderPath);
                        setShowCreateFolderModal(true);
                      }}
                      title="Create Folder"
                    >
                      <FolderPlus className="h-4 w-4" />
                    </Button>
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => {
                        setRenameFromPath(currentFolderPath);
                        setShowRenameFolderModal(true);
                      }}
                      title="Rename Folder"
                      disabled={!currentFolderPath}
                    >
                      <FolderPen className="h-4 w-4" />
                    </Button>
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => {
                        setDeleteFolderPath(currentFolderPath);
                        setShowDeleteFolderModal(true);
                      }}
                      title="Delete Empty Folder"
                      disabled={
                        !currentFolderPath || files.length > 0 || directChildFolders.length > 0
                      }
                    >
                      <FolderMinus className="h-4 w-4" />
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
          </CardContent>
        </Card>
      )}

      {/* Upload Modal */}
      <Dialog open={showUploadModal} onOpenChange={setShowUploadModal}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Upload File</DialogTitle>
            <DialogDescription>Upload a file to the file repository</DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
            <div className="space-y-2">
              <Label htmlFor="file">File</Label>
              <Input
                id="file"
                type="file"
                onChange={(e) => setUploadFile(e.target.files?.[0] || null)}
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
            <Button onClick={handleUpload} disabled={!uploadFile_ || uploading}>
              {uploading ? 'Uploading...' : 'Upload'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Import Modal */}
      <Dialog open={showImportModal} onOpenChange={setShowImportModal}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Import from URL</DialogTitle>
            <DialogDescription>Download a file from an HTTP(S) URL</DialogDescription>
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

      {/* Delete Confirmation */}
      <ConfirmDialog
        open={!!deleteConfirmId}
        onOpenChange={() => setDeleteConfirmId(null)}
        title="Delete File"
        description="Are you sure you want to delete this file? This action cannot be undone."
        confirmLabel="Delete"
        onConfirm={handleDelete}
        variant="destructive"
      />

      {/* Move File Dialog */}
      <Dialog open={!!moveFileId} onOpenChange={() => setMoveFileId(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Move File</DialogTitle>
            <DialogDescription>
              Move file to another logical folder (leave blank to move to root).
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-2 py-4">
            <Label htmlFor="move-destination">Destination folder</Label>
            <Select
              value={moveDestinationPath || ROOT_FOLDER_VALUE}
              onValueChange={(value) =>
                setMoveDestinationPath(value === ROOT_FOLDER_VALUE ? '' : value)
              }
            >
              <SelectTrigger id="move-destination">
                <SelectValue placeholder="Select destination" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={ROOT_FOLDER_VALUE}>root</SelectItem>
                {allFolderPaths.map((path) => (
                  <SelectItem key={path} value={path}>
                    {path}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setMoveFileId(null)}>
              Cancel
            </Button>
            <Button onClick={handleMoveFile}>Move</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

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
