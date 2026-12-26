// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FileDetail Page - Shows detailed view of a stored file
 */
import { useState } from 'react';
import { useParams, Link, useNavigate } from 'react-router-dom';
import {
  ArrowLeft,
  Download,
  Trash2,
  File,
  HardDrive,
  Hash,
  Calendar,
  Pencil,
  Tags,
} from 'lucide-react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import {
  getFile,
  deleteFile,
  getFileDownloadUrl,
  listFileRepositories,
  updateFile,
} from '../api/client';
import type { StoredFile } from '@/api/contract';
import { queryKeys } from '@/lib/queries';
import { PageHeader } from '../layout/PageHeader';
import { PermissionButton } from '@/components/PermissionButton';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import { formatDateWithOffset } from '@/lib/formatters';
import { formatBytes } from '@/lib/folder-utils';
import { fileFieldsUpdate } from '@/lib/fileFields';
import { TagList } from '@/components/TagBadge';
import { TagChipInput, chipsToTags, tagsToChips } from '@/components/TagChipInput';
import { Label } from '@/components/ui/label';
import {
  DeviceAttributeEditor,
  attributeDrafts,
  parseAttributes,
  type AttributeDraft,
} from '@/components/inventory/DeviceAttributeEditor';

const FILE_ATTRIBUTES_HELP =
  'Facts about this file, such as its platform or version. Lists and objects use JSON. ' +
  'Flow input rules can test them.';

/** One attribute's value as text: strings as they are, everything else as JSON. */
function attributeText(value: unknown): string {
  return typeof value === 'string' ? value : JSON.stringify(value);
}

/**
 * The file's tags and attributes: shown, and edited in place. Saving sends
 * only the keys that changed (PATCH /files/{file_id}), so an edit someone
 * else made meanwhile to other keys is kept.
 */
function FileFieldsCard({ file }: { file: StoredFile }) {
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [tagChips, setTagChips] = useState<string[]>([]);
  const [attributeRows, setAttributeRows] = useState<AttributeDraft[]>([]);
  const [saveError, setSaveError] = useState<string | null>(null);
  // The values editing started from. The edit is the difference from these,
  // not from the file as it is now: a refetch while the editor is open must
  // not turn someone else's change into one of ours.
  const [baseline, setBaseline] = useState<{
    tags: Record<string, string>;
    attributes: Record<string, unknown>;
  }>({ tags: {}, attributes: {} });
  const tags = file.tags ?? {};
  const attributes = (file.attributes ?? {}) as Record<string, unknown>;

  const saveMutation = useMutation({
    mutationFn: (update: NonNullable<ReturnType<typeof fileFieldsUpdate>>) =>
      updateFile(file.id, update),
    onSuccess: (updated) => {
      queryClient.setQueryData(['file', file.id], updated);
      queryClient.invalidateQueries({ queryKey: ['files'] });
      queryClient.invalidateQueries({ queryKey: queryKeys.fileRepositoryBrowsers });
      setEditing(false);
    },
    onError: (err) => setSaveError(err instanceof Error ? err.message : 'Failed to save'),
  });

  const startEditing = () => {
    setBaseline({ tags: { ...tags }, attributes: { ...attributes } });
    setTagChips(tagsToChips(tags));
    setAttributeRows(attributeDrafts(attributes));
    setSaveError(null);
    setEditing(true);
  };

  const save = () => {
    setSaveError(null);
    let nextAttributes: Record<string, unknown>;
    try {
      nextAttributes = parseAttributes(attributeRows);
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : 'Invalid attributes');
      return;
    }
    const update = fileFieldsUpdate(baseline, {
      tags: chipsToTags(tagChips),
      attributes: nextAttributes,
    });
    if (update === null) {
      setEditing(false);
      return;
    }
    saveMutation.mutate(update);
  };

  const attributeEntries = Object.entries(attributes);

  return (
    <Card className="md:col-span-2" role="region" aria-label="Tags and Attributes">
      <CardHeader className="flex flex-row items-center justify-between space-y-0">
        <CardTitle className="flex items-center gap-2">
          <Tags className="h-5 w-5" />
          Tags and Attributes
        </CardTitle>
        {!editing && (
          <PermissionButton
            requires={{ method: 'PATCH', path: '/files/{file_id}' }}
            variant="outline"
            size="sm"
            onClick={startEditing}
            className="gap-2"
          >
            <Pencil className="h-4 w-4" />
            Edit
          </PermissionButton>
        )}
      </CardHeader>
      <CardContent className="space-y-4">
        {editing ? (
          <>
            <div className="space-y-2">
              <Label htmlFor="file-tags">Tags</Label>
              <TagChipInput
                id="file-tags"
                values={tagChips}
                onChange={setTagChips}
                placeholder="role=firmware"
              />
            </div>
            <div className="space-y-2">
              <Label>Attributes</Label>
              <DeviceAttributeEditor
                rows={attributeRows}
                onChange={setAttributeRows}
                description={FILE_ATTRIBUTES_HELP}
              />
            </div>
            {saveError && (
              <div
                role="alert"
                className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive"
              >
                {saveError}
              </div>
            )}
            <div className="flex justify-end gap-2">
              <Button
                variant="outline"
                onClick={() => setEditing(false)}
                disabled={saveMutation.isPending}
              >
                Cancel
              </Button>
              <Button onClick={save} disabled={saveMutation.isPending}>
                {saveMutation.isPending ? 'Saving...' : 'Save'}
              </Button>
            </div>
          </>
        ) : (
          <>
            <div>
              <p className="text-xs text-muted-foreground">Tags</p>
              <div className="mt-1">
                <TagList tags={tags} showAll emptyText="No tags" />
              </div>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Attributes</p>
              {attributeEntries.length === 0 ? (
                <p className="mt-1 text-sm text-muted-foreground">No attributes</p>
              ) : (
                <dl className="mt-1 grid grid-cols-[minmax(8rem,auto)_1fr] gap-x-4 gap-y-1 text-sm">
                  {attributeEntries.map(([key, value]) => (
                    <div key={key} className="contents">
                      <dt className="font-medium break-all">{key}</dt>
                      <dd className="font-mono text-xs break-all self-center">
                        {attributeText(value)}
                      </dd>
                    </div>
                  ))}
                </dl>
              )}
            </div>
          </>
        )}
      </CardContent>
    </Card>
  );
}

/** The File Repositories page showing *repositoryId*, open at *folderPath*. */
function fileRepositoryLink(repositoryId: string, folderPath?: string | null): string {
  const search = new URLSearchParams({ repo: repositoryId });
  if (folderPath) search.set('folder', folderPath);
  return `/file-repositories?${search.toString()}`;
}

export default function FileDetail() {
  const { fileId } = useParams<{ fileId: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const {
    data: file,
    isLoading,
    error,
  } = useQuery({
    queryKey: ['file', fileId],
    queryFn: () => getFile(fileId!),
    enabled: !!fileId,
  });

  const { data: repositories = [] } = useQuery({
    queryKey: ['file-repositories'],
    queryFn: listFileRepositories,
  });

  const deleteMutation = useMutation({
    mutationFn: deleteFile,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['files'] });
      queryClient.invalidateQueries({ queryKey: queryKeys.fileRepositoryBrowsers });
      navigate(
        file ? fileRepositoryLink(file.file_repository_id, file.folder_path) : '/file-repositories',
      );
    },
  });

  const [showDeleteDialog, setShowDeleteDialog] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const handleDelete = async () => {
    if (!fileId) return;
    try {
      setActionError(null);
      await deleteMutation.mutateAsync(fileId);
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Failed to delete file');
    }
  };

  const handleDeleteDialogChange = (open: boolean) => {
    setShowDeleteDialog(open);
    setActionError(null);
  };

  const handleDownload = async () => {
    if (!fileId) return;
    const response = await getFileDownloadUrl(fileId);
    // Open in new tab
    window.open(response.url, '_blank');
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
      </div>
    );
  }

  if (error || !file) {
    return (
      <div className="space-y-4">
        <Link
          to="/file-repositories"
          className="inline-flex items-center gap-1 text-sm text-accent"
        >
          <ArrowLeft className="h-3 w-3" />
          Back to File Repositories
        </Link>
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {error instanceof Error ? error.message : 'File not found'}
        </div>
      </div>
    );
  }

  const fileRepository = repositories.find((r) => r.id === file.file_repository_id);
  // Back to the repository and folder the file is in, not the default one.
  const backTo = fileRepositoryLink(file.file_repository_id, file.folder_path);

  return (
    <div className="space-y-6">
      <PageHeader
        titleEntity="File"
        itemName={file.filename}
        backTo={{ label: 'File Repositories', to: backTo }}
      >
        <div className="flex items-center gap-2">
          <Button variant="outline" onClick={handleDownload} className="gap-2">
            <Download className="h-4 w-4" />
            Download
          </Button>
          <PermissionButton
            requires={{ method: 'DELETE', path: '/files/{file_id}' }}
            variant="outline"
            onClick={() => handleDeleteDialogChange(true)}
            className="gap-2 text-destructive hover:text-destructive"
          >
            <Trash2 className="h-4 w-4" />
            Delete
          </PermissionButton>
        </div>
      </PageHeader>

      {actionError && (
        <div className="rounded-md border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {actionError}
        </div>
      )}

      <div className="grid gap-6 md:grid-cols-2">
        {/* File Info */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <File className="h-5 w-5" />
              File Info
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Filename</p>
              <p className="font-medium break-all">{file.filename}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Type</p>
              <p className="font-medium capitalize">{file.type.replace('_', ' ')}</p>
            </div>
            {file.content_type && (
              <div>
                <p className="text-xs text-muted-foreground">Content Type</p>
                <p className="font-mono text-sm">{file.content_type}</p>
              </div>
            )}
            <div>
              <p className="text-xs text-muted-foreground">Size</p>
              <p className="font-medium">{formatBytes(file.size_bytes)}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Source</p>
              <p className="font-medium capitalize">{file.source}</p>
            </div>
            {file.source_url && (
              <div>
                <p className="text-xs text-muted-foreground">Source URL</p>
                <a
                  href={file.source_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-primary hover:underline break-all text-sm"
                >
                  {file.source_url}
                </a>
              </div>
            )}
          </CardContent>
        </Card>

        {/* Storage Info */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <HardDrive className="h-5 w-5" />
              Storage
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">File Repository</p>
              <p className="font-medium">{fileRepository?.name || file.file_repository_id}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Folder</p>
              <p className="font-medium break-all">{file.folder_path || '/ (root)'}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Object Key</p>
              <p className="font-mono text-xs break-all">{file.object_key}</p>
            </div>
          </CardContent>
        </Card>

        {/* Checksums */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Hash className="h-5 w-5" />
              Checksums
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">SHA-256</p>
              <p className="font-mono text-xs break-all">{file.sha256}</p>
            </div>
            {file.sha512 && (
              <div>
                <p className="text-xs text-muted-foreground">SHA-512</p>
                <p className="font-mono text-xs break-all">{file.sha512}</p>
              </div>
            )}
            {file.md5 && (
              <div>
                <p className="text-xs text-muted-foreground">MD5</p>
                <p className="font-mono text-xs break-all">{file.md5}</p>
              </div>
            )}
          </CardContent>
        </Card>

        {/* Timestamps */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Calendar className="h-5 w-5" />
              Timestamps
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div>
              <p className="text-xs text-muted-foreground">Created</p>
              <p className="font-medium">{formatDateWithOffset(file.created_at)}</p>
            </div>
            {file.updated_at && (
              <div>
                <p className="text-xs text-muted-foreground">Last Updated</p>
                <p className="font-medium">{formatDateWithOffset(file.updated_at)}</p>
              </div>
            )}
          </CardContent>
        </Card>

        {/* Keyed by file: opening another file starts from that file, not
            from a draft left over from the last one. */}
        <FileFieldsCard key={file.id} file={file} />
      </div>

      <ConfirmDialog
        open={showDeleteDialog}
        onOpenChange={handleDeleteDialogChange}
        title="Delete File"
        description={`Are you sure you want to delete "${file.filename}"? This action cannot be undone.`}
        confirmLabel="Delete"
        variant="destructive"
        onConfirm={handleDelete}
        loading={deleteMutation.isPending}
      />
    </div>
  );
}
