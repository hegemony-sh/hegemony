// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FilesTab — Manage flow file attachments with tree browser and code editor.
 *
 * Features:
 * - File tree built from attachment manifest (folder hierarchy from "/" paths)
 * - Open file → fetch content → edit in CodeMirror
 * - Explicit save (button or Ctrl/Cmd+S)
 * - Rename currently open file
 * - New file, delete, upload (multi-file + folder), drag-and-drop
 */
import { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { queryKeys } from '@/lib/queries';
import {
  Plus,
  FileText,
  Loader2,
  Upload,
  FolderUp,
  Copy,
  Check,
  Download,
  Save,
  Pencil,
  Trash2,
} from 'lucide-react';
import { Panel as ResizablePanel, PanelGroup, PanelResizeHandle } from 'react-resizable-panels';
import { toast } from 'sonner';

import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Input } from '@/components/ui/input';
import { ConfirmDialog } from '@/components/ConfirmDialog';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import {
  listFlowAttachments,
  getFlowAttachment,
  createFlowAttachment,
  updateFlowAttachment,
  deleteFlowAttachment,
  deleteFlowAttachmentFolder,
  bulkCreateFlowAttachments,
  bulkRenameFlowAttachments,
  downloadFlowAttachment,
  downloadFlowAttachmentsArchive,
} from '@/api/client';
import type { FlowAttachmentRead } from '@/api/contract';
import {
  ATTACHMENTS_ROOT_DISPLAY_PATH,
  ATTACHMENTS_ROOT_TREE_PATH,
  buildAttachmentMountTree,
  formatAttachmentMountPath,
  type FileTreeNode,
} from '@/components/files/attachmentTree';
import { FileTree } from '@/components/files/FileTree';
import { CodeMirrorEditor } from '@/components/files/CodeMirrorEditor';
import {
  UploadDropzone,
  type FileEntry,
  type UploadResult,
} from '@/components/files/UploadDropzone';

interface FilesTabProps {
  flowId?: string;
  readOnly?: boolean;
  revisionToken?: number;
  onAttachmentsChanged?: () => void | Promise<void>;
  onDraftStateChange?: (state: FilesTabDraftState) => void;
}

export interface FilesTabDraftState {
  hasUnsavedChanges: boolean;
  savePendingChanges: () => Promise<void>;
  discardPendingChanges: () => void;
}

interface OpenFile {
  attachmentId: string;
  filename: string;
  content: string;
  savedContent: string;
  isDirty: boolean;
  isLoading: boolean;
}

interface PendingFileSelection {
  attachmentId: string;
  path: string;
}

export function FilesTab({
  flowId,
  readOnly,
  revisionToken = 0,
  onAttachmentsChanged,
  onDraftStateChange,
}: FilesTabProps) {
  const [attachments, setAttachments] = useState<FlowAttachmentRead[]>([]);
  const [loading, setLoading] = useState(false);
  const [openFile, setOpenFile] = useState<OpenFile | null>(null);
  const [newFileDialogOpen, setNewFileDialogOpen] = useState(false);
  const [newFilename, setNewFilename] = useState('');
  const [renameDialogOpen, setRenameDialogOpen] = useState(false);
  const [renameFilename, setRenameFilename] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [uploading, setUploading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [moving, setMoving] = useState(false);
  const [copying, setCopying] = useState(false);
  const [copied, setCopied] = useState(false);
  const [archiveDownloading, setArchiveDownloading] = useState(false);
  const [pendingFileSelection, setPendingFileSelection] = useState<PendingFileSelection | null>(
    null,
  );
  const [deleteTarget, setDeleteTarget] = useState<
    | { type: 'file'; id: string; filename: string }
    | { type: 'folder'; path: string; fileCount: number }
    | null
  >(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const folderInputRef = useRef<HTMLInputElement>(null);

  const queryClient = useQueryClient();

  // Fetch manifest
  const loadAttachments = useCallback(async () => {
    if (!flowId) return;
    setLoading(true);
    try {
      const data = await listFlowAttachments(flowId);
      setAttachments(data);
      // Keep the react-query cache in sync so consumers elsewhere (e.g. the
      // Form tab's attachment.csv file picker) see uploads/deletes immediately.
      queryClient.setQueryData(queryKeys.flowAttachments(flowId), data);
    } catch {
      setError('Failed to load files');
    } finally {
      setLoading(false);
    }
  }, [flowId, queryClient]);

  useEffect(() => {
    latestRequestRef.current = null;
    setOpenFile(null);
    setError(null);
    void loadAttachments();
  }, [loadAttachments, revisionToken]);

  const tree = useMemo(() => buildAttachmentMountTree(attachments), [attachments]);
  const openFileMountPath = openFile ? formatAttachmentMountPath(openFile.filename) : null;
  const getAttachmentTreeCopyPath = useCallback(
    (node: FileTreeNode) =>
      node.path === ATTACHMENTS_ROOT_TREE_PATH
        ? ATTACHMENTS_ROOT_DISPLAY_PATH
        : formatAttachmentMountPath(node.path),
    [],
  );

  // Track the latest requested attachment to avoid stale responses
  const latestRequestRef = useRef<string | null>(null);

  const performOpenFile = useCallback(
    async (attachmentId: string, path: string) => {
      if (!flowId) return;

      latestRequestRef.current = attachmentId;
      setOpenFile({
        attachmentId,
        filename: path,
        content: '',
        savedContent: '',
        isDirty: false,
        isLoading: true,
      });
      try {
        const detail = await getFlowAttachment(flowId, attachmentId);
        // Discard if a newer request was made while awaiting
        if (latestRequestRef.current !== attachmentId) return;
        setOpenFile({
          attachmentId,
          filename: path,
          content: detail.content,
          savedContent: detail.content,
          isDirty: false,
          isLoading: false,
        });
      } catch {
        if (latestRequestRef.current !== attachmentId) return;
        setError(`Failed to load ${path}`);
        setOpenFile(null);
      }
    },
    [flowId],
  );

  // Open file: fetch content, but guard against discarding unsaved edits silently.
  const handleOpenFile = useCallback(
    async (attachmentId: string, path: string) => {
      if (openFile?.attachmentId === attachmentId && !openFile.isLoading) return;

      if (openFile?.isDirty && openFile.attachmentId !== attachmentId) {
        setPendingFileSelection({ attachmentId, path });
        return;
      }

      await performOpenFile(attachmentId, path);
    },
    [openFile, performOpenFile],
  );

  const handleDiscardAndOpenPendingFile = useCallback(async () => {
    if (!pendingFileSelection) return;

    const nextFile = pendingFileSelection;
    setPendingFileSelection(null);
    await performOpenFile(nextFile.attachmentId, nextFile.path);
  }, [pendingFileSelection, performOpenFile]);

  // Save current file content explicitly.
  const doSave = useCallback(
    async (attachmentId: string, content: string) => {
      if (!flowId || readOnly) return;
      setSaving(true);
      try {
        await updateFlowAttachment(flowId, attachmentId, { content });
        setOpenFile((prev) =>
          prev?.attachmentId === attachmentId
            ? { ...prev, savedContent: content, isDirty: false }
            : prev,
        );
        // Refresh manifest (size may have changed)
        const data = await listFlowAttachments(flowId);
        setAttachments(data);
        // Keep the react-query cache in sync (e.g. the Form tab's CSV picker
        // and header preview) instead of waiting out the stale time.
        queryClient.setQueryData(queryKeys.flowAttachments(flowId), data);
        await onAttachmentsChanged?.();
      } catch {
        setError('Failed to save file');
      } finally {
        setSaving(false);
      }
    },
    [flowId, onAttachmentsChanged, queryClient, readOnly],
  );

  useEffect(() => {
    if (!onDraftStateChange) return;
    onDraftStateChange({
      hasUnsavedChanges: openFile?.isDirty ?? false,
      savePendingChanges: async () => {
        if (!openFile?.isDirty || readOnly) return;
        await doSave(openFile.attachmentId, openFile.content);
      },
      discardPendingChanges: () => {
        setPendingFileSelection(null);
        setOpenFile((prev) =>
          prev ? { ...prev, content: prev.savedContent, isDirty: false } : prev,
        );
      },
    });
  }, [doSave, onDraftStateChange, openFile, readOnly]);

  const handleEditorChange = useCallback(
    (content: string) => {
      if (!openFile || readOnly) return;
      setOpenFile((prev) => (prev ? { ...prev, content, isDirty: true } : prev));
    },
    [openFile, readOnly],
  );

  // Ctrl+S handler
  const handleManualSave = useCallback(() => {
    if (!openFile || readOnly) return;
    void doSave(openFile.attachmentId, openFile.content);
  }, [openFile, readOnly, doSave]);

  const validateFilename = useCallback((name: string): string | null => {
    if (!name.trim()) return 'Filename is required';
    if (name.includes('\\')) return 'Backslashes are not allowed';
    if (name.includes('\x00')) return 'NUL bytes are not allowed';
    if (name.startsWith('/')) return 'Leading slash is not allowed';
    if (name.endsWith('/')) return 'Trailing slash is not allowed';
    if (name.length > 512) return 'Path exceeds maximum length of 512 characters';

    const segments = name.split('/');
    if (segments.length > 10) return 'Path exceeds maximum depth of 10 levels';

    for (const segment of segments) {
      const stripped = segment.trim();
      if (!stripped) return 'Path contains empty segment';
      if (stripped === '..') return 'Parent directory references (..) are not allowed';
      if (segment.length > 255) return 'Path segment exceeds maximum length of 255 characters';
    }

    return null;
  }, []);

  const handleOpenRenameDialog = useCallback(() => {
    if (!openFile || readOnly) return;
    setRenameFilename(openFile.filename);
    setRenameDialogOpen(true);
  }, [openFile, readOnly]);

  const handleRenameFile = useCallback(async () => {
    if (!flowId || !openFile || readOnly) return;

    const nextName = renameFilename.trim();
    const validationError = validateFilename(nextName);
    if (validationError) {
      setError(validationError);
      return;
    }

    if (nextName === openFile.filename) {
      setRenameDialogOpen(false);
      return;
    }

    setRenaming(true);
    try {
      await updateFlowAttachment(flowId, openFile.attachmentId, {
        filename: nextName,
        content: openFile.content,
      });
      setOpenFile((prev) =>
        prev
          ? {
              ...prev,
              filename: nextName,
              savedContent: prev.content,
              isDirty: false,
            }
          : prev,
      );
      await loadAttachments();
      await onAttachmentsChanged?.();
      setRenameDialogOpen(false);
      toast.success('File renamed');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to rename file');
    } finally {
      setRenaming(false);
    }
  }, [
    flowId,
    loadAttachments,
    onAttachmentsChanged,
    openFile,
    readOnly,
    renameFilename,
    validateFilename,
  ]);

  // Create new file
  const handleCreateFile = useCallback(async () => {
    if (!flowId || !newFilename.trim()) return;

    const nextName = newFilename.trim();
    const validationError = validateFilename(nextName);
    if (validationError) {
      setError(validationError);
      return;
    }

    try {
      await createFlowAttachment(flowId, { filename: nextName, content: '' });
      setNewFileDialogOpen(false);
      setNewFilename('');
      await loadAttachments();
      await onAttachmentsChanged?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to create file');
    }
  }, [flowId, loadAttachments, newFilename, onAttachmentsChanged, validateFilename]);

  // Delete file
  const handleDeleteFile = useCallback((attachmentId: string, filename: string) => {
    setDeleteTarget({ type: 'file', id: attachmentId, filename });
  }, []);

  const handleDeleteFolder = useCallback((path: string, fileCount: number) => {
    setDeleteTarget({ type: 'folder', path, fileCount });
  }, []);

  const handleConfirmDeleteFile = useCallback(async () => {
    if (!flowId || !deleteTarget) return;
    try {
      if (deleteTarget.type === 'file') {
        await deleteFlowAttachment(flowId, deleteTarget.id);
        if (openFile?.attachmentId === deleteTarget.id) setOpenFile(null);
        toast.success('File deleted');
      } else {
        await deleteFlowAttachmentFolder(flowId, deleteTarget.path);
        if (openFile?.filename.startsWith(`${deleteTarget.path}/`)) setOpenFile(null);
        toast.success(
          `Folder deleted (${deleteTarget.fileCount} file${deleteTarget.fileCount === 1 ? '' : 's'})`,
        );
      }
      await loadAttachments();
      await onAttachmentsChanged?.();
      setDeleteTarget(null);
    } catch {
      setError(deleteTarget.type === 'file' ? 'Failed to delete file' : 'Failed to delete folder');
    }
  }, [flowId, deleteTarget, openFile, loadAttachments, onAttachmentsChanged]);

  const triggerBlobDownload = useCallback((blob: Blob, filename: string) => {
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  }, []);

  const handleDownloadFile = useCallback(
    async (attachmentId: string, filename: string) => {
      if (!flowId) return;
      try {
        const blob = await downloadFlowAttachment(flowId, attachmentId);
        triggerBlobDownload(blob, filename.split('/').pop() || filename);
        toast.success('File download started');
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Failed to download file');
      }
    },
    [flowId, triggerBlobDownload],
  );

  const handleDownloadArchive = useCallback(async () => {
    if (!flowId) return;
    setArchiveDownloading(true);
    try {
      const blob = await downloadFlowAttachmentsArchive(flowId);
      triggerBlobDownload(blob, 'flow-attachments.zip');
      toast.success('Attachment archive download started');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to download attachment archive');
    } finally {
      setArchiveDownloading(false);
    }
  }, [flowId, triggerBlobDownload]);

  const handleCopyOpenFile = useCallback(async () => {
    if (!openFile) return;
    if (!window.isSecureContext || !navigator.clipboard?.writeText) {
      setError('Copy unavailable in this context. Use HTTPS/localhost and copy manually.');
      return;
    }

    setCopying(true);
    try {
      await navigator.clipboard.writeText(openFile.content);
      setCopied(true);
      toast.success('Copied file contents to clipboard');
      window.setTimeout(() => setCopied(false), 2000);
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Unknown clipboard error';
      setError(`Failed to copy file contents: ${message}`);
    } finally {
      setCopying(false);
    }
  }, [openFile]);

  const handleMoveNode = useCallback(
    async (
      sourcePath: string,
      sourceType: 'file' | 'folder',
      destinationFolderPath: string | null,
    ) => {
      if (!flowId || readOnly) return;

      const cleanDestination = destinationFolderPath?.trim() || null;
      if (cleanDestination === sourcePath) return;

      if (sourceType === 'folder' && cleanDestination?.startsWith(`${sourcePath}/`)) {
        setError('Cannot move a folder into itself');
        return;
      }

      const renamePlan = new Map<string, string>();

      if (sourceType === 'file') {
        const source = attachments.find((att) => att.filename === sourcePath);
        if (!source) {
          setError('Source file not found');
          return;
        }
        const sourcePathParts = sourcePath.split('/');
        const fileName = sourcePathParts[sourcePathParts.length - 1] ?? sourcePath;
        const nextName = cleanDestination ? `${cleanDestination}/${fileName}` : fileName;
        if (nextName === sourcePath) return;
        renamePlan.set(source.id, nextName);
      } else {
        const sourcePrefix = `${sourcePath}/`;
        const sourceFolderParts = sourcePath.split('/');
        const sourceFolderName = sourceFolderParts[sourceFolderParts.length - 1] ?? sourcePath;
        const sourceFiles = attachments.filter((att) => att.filename.startsWith(sourcePrefix));
        if (sourceFiles.length === 0) return;

        const targetBase = cleanDestination
          ? `${cleanDestination}/${sourceFolderName}`
          : sourceFolderName;

        for (const att of sourceFiles) {
          const relativePath = att.filename.slice(sourcePrefix.length);
          const nextName = `${targetBase}/${relativePath}`;
          if (nextName !== att.filename) {
            renamePlan.set(att.id, nextName);
          }
        }
      }

      if (renamePlan.size === 0) return;

      for (const nextName of renamePlan.values()) {
        const validationError = validateFilename(nextName);
        if (validationError) {
          setError(validationError);
          return;
        }
      }

      const destinationNames = new Set(renamePlan.values());
      if (destinationNames.size !== renamePlan.size) {
        setError('Move would create duplicate destination paths');
        return;
      }

      const unaffected = new Set(
        attachments.filter((att) => !renamePlan.has(att.id)).map((att) => att.filename),
      );
      for (const nextName of renamePlan.values()) {
        if (unaffected.has(nextName)) {
          setError(`Cannot move: destination already exists (${nextName})`);
          return;
        }
      }

      setMoving(true);
      try {
        const items = Array.from(renamePlan.entries()).map(([attachmentId, nextName]) => ({
          attachment_id: attachmentId,
          new_filename: nextName,
        }));
        const response = await bulkRenameFlowAttachments(flowId, items);

        if (response.errors > 0) {
          const firstError = response.results.find((r) => r.status === 'error');
          setError(firstError?.error ?? 'Some renames failed');
        }

        // Update open file reference if it was renamed successfully
        if (openFile && renamePlan.has(openFile.attachmentId)) {
          const renamed = response.results.find(
            (r) => r.attachment_id === openFile.attachmentId && r.status === 'renamed',
          );
          if (renamed) {
            setOpenFile((prev) => (prev ? { ...prev, filename: renamed.new_filename } : prev));
          }
        }

        await loadAttachments();
        await onAttachmentsChanged?.();
        if (response.renamed > 0) {
          toast.success(response.renamed === 1 ? 'File moved' : 'Items moved');
        }
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Failed to move item');
      } finally {
        setMoving(false);
      }
    },
    [
      attachments,
      flowId,
      loadAttachments,
      onAttachmentsChanged,
      openFile,
      readOnly,
      validateFilename,
    ],
  );

  // Bulk upload handler (shared by file picker, folder picker, and drag-and-drop)
  const handleBulkUpload = useCallback(
    async (entries: FileEntry[], skippedBinary = 0, skippedTooLarge = 0) => {
      if (!flowId || readOnly || entries.length === 0) {
        // Even if no entries, still report skipped files
        if (skippedBinary > 0 || skippedTooLarge > 0) {
          const warnings: string[] = [];
          if (skippedBinary > 0) warnings.push(`${skippedBinary} binary`);
          if (skippedTooLarge > 0) warnings.push(`${skippedTooLarge} over 1 MB`);
          toast.warning(`Skipped: ${warnings.join(', ')} (only text files under 1 MB supported)`);
        }
        return;
      }
      setUploading(true);
      try {
        // Batch in chunks of 50
        let totalCreated = 0;
        let totalOverwritten = 0;
        let totalSkipped = 0;
        let totalErrors = 0;

        for (let i = 0; i < entries.length; i += 50) {
          const batch = entries.slice(i, i + 50);
          const result = await bulkCreateFlowAttachments(flowId, {
            items: batch.map((e) => ({ filename: e.filename, content: e.content })),
            on_conflict: 'overwrite',
          });
          totalCreated += result.created;
          totalOverwritten += result.overwritten;
          totalSkipped += result.skipped;
          totalErrors += result.errors;
        }

        // Show summary toast
        const parts: string[] = [];
        if (totalCreated > 0) parts.push(`${totalCreated} created`);
        if (totalOverwritten > 0) parts.push(`${totalOverwritten} updated`);
        if (totalSkipped > 0) parts.push(`${totalSkipped} skipped`);
        if (totalErrors > 0) parts.push(`${totalErrors} failed`);
        if (skippedBinary > 0) parts.push(`${skippedBinary} binary skipped`);
        if (skippedTooLarge > 0) parts.push(`${skippedTooLarge} over 1 MB skipped`);

        if (parts.length > 0) {
          toast.success(`Upload complete: ${parts.join(', ')}`);
        }

        await loadAttachments();
        await onAttachmentsChanged?.();
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Upload failed');
      } finally {
        setUploading(false);
      }
    },
    [flowId, readOnly, loadAttachments, onAttachmentsChanged],
  );

  // File input change handler (multi-file)
  const MAX_FILE_SIZE = 1_048_576; // 1MB

  const handleFileInputChange = useCallback(
    async (e: React.ChangeEvent<HTMLInputElement>) => {
      const files = e.target.files;
      if (!files || files.length === 0) return;

      const entries: FileEntry[] = [];
      let skippedBinary = 0;
      let skippedTooLarge = 0;

      for (let i = 0; i < files.length; i++) {
        const file = files[i];
        const filename = (file.webkitRelativePath || file.name)
          .replace(/\\/g, '/')
          .replace(/^\.\//, '');
        if (file.size > MAX_FILE_SIZE) {
          skippedTooLarge++;
          continue;
        }
        try {
          const buffer = await file.arrayBuffer();
          const bytes = new Uint8Array(buffer);
          // NUL byte check in first 8KB
          const checkLen = Math.min(bytes.length, 8192);
          let isBinary = false;
          for (let j = 0; j < checkLen; j++) {
            if (bytes[j] === 0) {
              isBinary = true;
              break;
            }
          }
          if (isBinary) {
            skippedBinary++;
            continue;
          }
          const decoder = new TextDecoder('utf-8', { fatal: true });
          const content = decoder.decode(buffer);
          entries.push({ filename, content });
        } catch {
          skippedBinary++;
        }
      }

      await handleBulkUpload(entries, skippedBinary, skippedTooLarge);

      // Reset input so the same files can be re-selected
      e.target.value = '';
    },
    [handleBulkUpload],
  );

  // Drag-and-drop handler
  const handleFilesDropped = useCallback(
    (result: UploadResult) => {
      handleBulkUpload(result.entries, result.skippedBinary, result.skippedTooLarge);
    },
    [handleBulkUpload],
  );

  // Empty state: no flowId
  if (!flowId) {
    return (
      <div className="flex flex-col items-center justify-center h-full text-muted-foreground gap-4 p-8">
        <FileText className="w-12 h-12" />
        <div className="text-center space-y-2">
          <h3 className="text-lg font-medium text-foreground">Flow Files</h3>
          <p className="text-sm max-w-md">Save the flow first to manage file attachments.</p>
        </div>
      </div>
    );
  }

  return (
    <div className="flex flex-col h-full">
      {/* Toolbar */}
      <div className="flex items-center gap-2 px-4 py-2 border-b bg-background">
        {!readOnly && (
          <>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => setNewFileDialogOpen(true)}
              disabled={uploading || moving}
            >
              <Plus className="h-3.5 w-3.5 mr-1" />
              New File
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => fileInputRef.current?.click()}
              disabled={uploading || moving}
            >
              <Upload className="h-3.5 w-3.5 mr-1" />
              Upload
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => folderInputRef.current?.click()}
              disabled={uploading || moving}
            >
              <FolderUp className="h-3.5 w-3.5 mr-1" />
              Upload Folder
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => void handleDownloadArchive()}
              disabled={uploading || moving || archiveDownloading || attachments.length === 0}
            >
              {archiveDownloading ? (
                <Loader2 className="h-3.5 w-3.5 mr-1 animate-spin" />
              ) : (
                <Download className="h-3.5 w-3.5 mr-1" />
              )}
              Download ZIP
            </Button>
            {/* Hidden file inputs */}
            <input
              ref={fileInputRef}
              type="file"
              multiple
              className="hidden"
              onChange={handleFileInputChange}
            />
            <input
              ref={folderInputRef}
              type="file"
              // @ts-expect-error webkitdirectory is non-standard but widely supported
              webkitdirectory="true"
              className="hidden"
              onChange={handleFileInputChange}
            />
          </>
        )}
        {(uploading || moving) && (
          <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />
        )}
        <span className="text-xs text-muted-foreground ml-auto">
          {attachments.length} file{attachments.length !== 1 ? 's' : ''}
        </span>
        {readOnly && <span className="text-xs text-amber-500">Read-only</span>}
      </div>

      {/* Error banner */}
      {error && (
        <div className="mx-4 mt-2 bg-destructive/10 text-destructive px-3 py-2 rounded text-sm flex items-center justify-between">
          {error}
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-5 text-xs"
            onClick={() => setError(null)}
          >
            Dismiss
          </Button>
        </div>
      )}

      {/* Split pane with drag-and-drop */}
      {loading ? (
        <div className="flex items-center justify-center flex-1">
          <Loader2 className="w-6 h-6 animate-spin text-muted-foreground" />
        </div>
      ) : (
        <div className="flex-1 min-h-0">
          <UploadDropzone onFilesDropped={handleFilesDropped} disabled={readOnly || uploading}>
            <PanelGroup direction="horizontal" className="flex-1 h-full">
              {/* Tree panel */}
              <ResizablePanel defaultSize={30} minSize={15} maxSize={50}>
                <div className="h-full overflow-y-auto p-2">
                  {tree.length > 0 ? (
                    <FileTree
                      tree={tree}
                      selectedPath={openFile?.filename ?? null}
                      onOpenFile={handleOpenFile}
                      onDelete={readOnly ? undefined : handleDeleteFile}
                      onDeleteFolder={readOnly ? undefined : handleDeleteFolder}
                      onDownloadFile={handleDownloadFile}
                      onMove={readOnly ? undefined : handleMoveNode}
                      getCopyPath={getAttachmentTreeCopyPath}
                      virtualRootPaths={[ATTACHMENTS_ROOT_TREE_PATH]}
                      readOnly={readOnly}
                    />
                  ) : (
                    <div className="flex flex-col items-center justify-center h-full text-muted-foreground gap-2 text-xs">
                      <FileText className="w-8 h-8" />
                      <p>No files yet</p>
                    </div>
                  )}
                </div>
              </ResizablePanel>

              <PanelResizeHandle className="w-1 bg-border hover:bg-primary/20 transition-colors" />

              {/* Editor panel */}
              <ResizablePanel defaultSize={70} minSize={30}>
                {openFile ? (
                  <div className="flex flex-col h-full">
                    {/* Editor tab bar */}
                    <div className="flex items-center gap-2 border-b bg-muted/30 px-3 py-1.5 text-xs">
                      <span className="font-mono truncate">
                        {openFileMountPath ?? openFile.filename}
                      </span>
                      {openFile.isDirty && (
                        <Badge variant="warning" className="rounded-sm px-1.5 py-0 text-[10px]">
                          Unsaved changes
                        </Badge>
                      )}
                      <div className="ml-auto flex items-center gap-1">
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon"
                          className="h-6 w-6"
                          onClick={() => void handleCopyOpenFile()}
                          disabled={openFile.isLoading || copying}
                          title="Copy file contents"
                        >
                          {copied ? (
                            <Check className="h-3.5 w-3.5 text-primary" />
                          ) : (
                            <Copy className="h-3.5 w-3.5" />
                          )}
                        </Button>
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon"
                          className="h-6 w-6"
                          onClick={() =>
                            void handleDownloadFile(openFile.attachmentId, openFile.filename)
                          }
                          disabled={openFile.isLoading}
                          title="Download file"
                        >
                          <Download className="h-3.5 w-3.5" />
                        </Button>
                        {!readOnly && (
                          <>
                            <Button
                              type="button"
                              variant="ghost"
                              size="icon"
                              className="h-6 w-6"
                              onClick={handleOpenRenameDialog}
                              disabled={
                                uploading || saving || renaming || moving || openFile.isLoading
                              }
                              title="Rename file"
                            >
                              <Pencil className="h-3.5 w-3.5" />
                            </Button>
                            <Button
                              type="button"
                              variant="ghost"
                              size="icon"
                              className="h-6 w-6"
                              onClick={handleManualSave}
                              disabled={
                                !openFile.isDirty ||
                                uploading ||
                                saving ||
                                renaming ||
                                moving ||
                                openFile.isLoading
                              }
                              title="Save file"
                            >
                              {saving ? (
                                <Loader2 className="h-3.5 w-3.5 animate-spin" />
                              ) : (
                                <Save className="h-3.5 w-3.5" />
                              )}
                            </Button>
                            <Button
                              type="button"
                              variant="ghost"
                              size="icon"
                              className="h-6 w-6"
                              onClick={() =>
                                handleDeleteFile(openFile.attachmentId, openFile.filename)
                              }
                              disabled={
                                uploading || saving || renaming || moving || openFile.isLoading
                              }
                              title="Delete file"
                            >
                              <Trash2 className="h-3.5 w-3.5 text-destructive" />
                            </Button>
                          </>
                        )}
                      </div>
                      {openFile.isLoading && (
                        <Loader2 className="h-3 w-3 animate-spin text-muted-foreground" />
                      )}
                    </div>
                    {/* Editor */}
                    {openFile.isLoading ? (
                      <div className="flex items-center justify-center flex-1">
                        <Loader2 className="w-6 h-6 animate-spin text-muted-foreground" />
                      </div>
                    ) : (
                      <div className="flex-1 min-h-0 overflow-hidden">
                        <CodeMirrorEditor
                          key={openFile.attachmentId}
                          value={openFile.content}
                          onChange={handleEditorChange}
                          onSave={handleManualSave}
                          filename={openFileMountPath ?? openFile.filename}
                          readOnly={readOnly}
                        />
                      </div>
                    )}
                  </div>
                ) : (
                  <div className="flex items-center justify-center h-full text-muted-foreground text-sm">
                    Select a file to open
                  </div>
                )}
              </ResizablePanel>
            </PanelGroup>
          </UploadDropzone>
        </div>
      )}

      {/* New File Dialog */}
      <Dialog open={newFileDialogOpen} onOpenChange={setNewFileDialogOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>New File</DialogTitle>
            <DialogDescription>
              Enter a filename. Use &quot;/&quot; for folder paths (e.g.,
              &quot;scripts/deploy.sh&quot;).
            </DialogDescription>
          </DialogHeader>
          <Input
            value={newFilename}
            onChange={(e) => setNewFilename(e.target.value)}
            placeholder="e.g., config/settings.yaml"
            autoFocus
            onKeyDown={(e) => {
              if (e.key === 'Enter' && newFilename.trim()) handleCreateFile();
            }}
          />
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => setNewFileDialogOpen(false)}>
              Cancel
            </Button>
            <Button type="button" disabled={!newFilename.trim()} onClick={handleCreateFile}>
              Create
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Rename File Dialog */}
      <Dialog open={renameDialogOpen} onOpenChange={setRenameDialogOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Rename File</DialogTitle>
            <DialogDescription>
              Enter a new path. Use &quot;/&quot; for folder paths (e.g.,
              &quot;scripts/deploy.sh&quot;).
            </DialogDescription>
          </DialogHeader>
          <Input
            value={renameFilename}
            onChange={(e) => setRenameFilename(e.target.value)}
            placeholder="e.g., config/settings.yaml"
            autoFocus
            onKeyDown={(e) => {
              if (e.key === 'Enter' && renameFilename.trim() && !renaming) {
                void handleRenameFile();
              }
            }}
          />
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => setRenameDialogOpen(false)}>
              Cancel
            </Button>
            <Button
              type="button"
              disabled={!renameFilename.trim() || renaming}
              onClick={() => void handleRenameFile()}
            >
              {renaming ? <Loader2 className="h-3.5 w-3.5 mr-1 animate-spin" /> : null}
              Rename
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <ConfirmDialog
        open={pendingFileSelection !== null}
        onOpenChange={(open) => {
          if (!open) setPendingFileSelection(null);
        }}
        title="Discard unsaved changes?"
        description={
          pendingFileSelection
            ? `You have unsaved changes in ${openFile?.filename ?? 'the current file'}. Discard them and open ${pendingFileSelection.path}?`
            : 'You have unsaved changes in the current file.'
        }
        confirmLabel="Discard changes"
        cancelLabel="Stay on file"
        variant="destructive"
        onConfirm={handleDiscardAndOpenPendingFile}
      />

      <ConfirmDialog
        open={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null);
        }}
        title={deleteTarget?.type === 'folder' ? 'Delete Folder' : 'Delete File'}
        description={
          deleteTarget?.type === 'folder'
            ? `Delete folder ${deleteTarget.path} and all ${deleteTarget.fileCount} file${deleteTarget.fileCount === 1 ? '' : 's'} inside it? This action cannot be undone.`
            : `Delete ${deleteTarget?.filename ?? 'this file'}? This action cannot be undone.`
        }
        confirmLabel="Delete"
        variant="destructive"
        onConfirm={handleConfirmDeleteFile}
      />
    </div>
  );
}
