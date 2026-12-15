// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * UploadDropzone — Drag-and-drop zone for file/folder uploads.
 *
 * Wraps child content and shows a visual overlay when files are dragged over.
 * Handles both individual file drops and folder drops (preserving relative paths).
 *
 * Two modes: `onFilesDropped` reads text files (flow attachments, up to 1 MB);
 * `onFiles` hands over the dropped files as they are, any size or kind, with
 * their relative paths (the File Repositories page uploads them). Drags that
 * carry no files, such as a row moved inside the app, are left alone.
 */
import { toast } from 'sonner';
import { useState, useCallback, useRef, type ReactNode, type DragEvent } from 'react';
import { Upload } from 'lucide-react';
import { TREE_MOVE_MIME } from './attachmentTree';

interface UploadDropzoneProps {
  /** Text mode: the dropped text files, read. */
  onFilesDropped?: (result: UploadResult) => void;
  /** File mode: the dropped files as they are, folders walked. */
  onFiles?: (files: DroppedFile[]) => void;
  disabled?: boolean;
  /**
   * What the overlay says; "Drop files to upload" by default. A function gets
   * the number of items dragged (a folder counts as one; 0 when unknown).
   */
  label?: ReactNode | ((count: number) => ReactNode);
  className?: string;
  children: ReactNode;
}

/** A dropped file and its path inside what was dropped ("dir/sub/a.bin"). */
export interface DroppedFile {
  file: File;
  path: string;
}

export interface FileEntry {
  filename: string;
  content: string;
}

export interface UploadResult {
  entries: FileEntry[];
  skippedBinary: number;
  skippedTooLarge: number;
}

/**
 * Read a File as text. Returns null if the file is binary (not valid UTF-8) or exceeds size limit.
 */
const MAX_FILE_SIZE = 1_048_576; // 1MB

async function readFileAsText(file: File): Promise<{ content: string } | { skip: string }> {
  if (file.size > MAX_FILE_SIZE) {
    return { skip: 'exceeds 1 MB' };
  }
  const buffer = await file.arrayBuffer();
  const bytes = new Uint8Array(buffer);

  // Quick binary check: look for NUL bytes in first 8KB
  const checkLen = Math.min(bytes.length, 8192);
  for (let i = 0; i < checkLen; i++) {
    if (bytes[i] === 0) return { skip: 'binary' };
  }

  try {
    const decoder = new TextDecoder('utf-8', { fatal: true });
    return { content: decoder.decode(buffer) };
  } catch {
    return { skip: 'binary' };
  }
}

/**
 * Resolve relative path from a dropped File.
 * Uses webkitRelativePath if available (folder drop), otherwise file.name.
 */
function resolveFilePath(file: File): string {
  // webkitRelativePath is set for folder uploads and some drag-and-drop folder scenarios
  if (file.webkitRelativePath) {
    return file.webkitRelativePath;
  }
  return file.name;
}

/**
 * The files of a drop, folders walked, each with its relative path. Call it
 * from the drop handler itself: the browser only lets the handler read them.
 */
export async function collectDroppedFiles(dataTransfer: DataTransfer): Promise<DroppedFile[]> {
  const items = dataTransfer.items;
  const fileList: File[] = [];
  // Entries are taken before the first await: they are gone once it yields.
  const entries: FileSystemEntry[] = [];
  if (items) {
    for (let i = 0; i < items.length; i++) {
      const entry = items[i].webkitGetAsEntry?.();
      if (entry) entries.push(entry);
    }
  }
  const plain = Array.from(dataTransfer.files);
  if (entries.length > 0) {
    fileList.push(...(await readEntries(entries, '')));
  } else {
    fileList.push(...plain);
  }
  return fileList.map((file) => ({
    file,
    path: resolveFilePath(file).replace(/\\/g, '/').replace(/^\.\//, ''),
  }));
}

/** What to say when the browser could not read a drop, e.g. a folder it may not open. */
export function droppedFilesError(error: unknown): string {
  const reason = error instanceof Error && error.message ? `: ${error.message}` : '';
  return `The dropped files could not be read${reason}. Nothing was uploaded.`;
}

export function UploadDropzone({
  onFilesDropped,
  onFiles,
  disabled,
  label = 'Drop files to upload',
  className,
  children,
}: UploadDropzoneProps) {
  const [isDragOver, setIsDragOver] = useState(false);
  const [dragCount, setDragCount] = useState(0);
  const dragCounterRef = useRef(0);

  const isInternalTreeMove = useCallback(
    (e: DragEvent): boolean => {
      const types = Array.from(e.dataTransfer?.types ?? []);
      if (types.includes(TREE_MOVE_MIME)) return true;
      // File mode takes files only: a drag of text or a link is not an upload.
      return !!onFiles && !types.includes('Files');
    },
    [onFiles],
  );

  const handleDragEnter = useCallback(
    (e: DragEvent) => {
      if (isInternalTreeMove(e)) return;
      e.preventDefault();
      e.stopPropagation();
      if (disabled) return;
      dragCounterRef.current++;
      if (dragCounterRef.current === 1) {
        setIsDragOver(true);
        setDragCount(e.dataTransfer.items?.length ?? 0);
      }
    },
    [disabled, isInternalTreeMove],
  );

  const handleDragLeave = useCallback(
    (e: DragEvent) => {
      if (isInternalTreeMove(e)) return;
      e.preventDefault();
      e.stopPropagation();
      dragCounterRef.current--;
      if (dragCounterRef.current === 0) {
        setIsDragOver(false);
      }
    },
    [isInternalTreeMove],
  );

  const handleDragOver = useCallback(
    (e: DragEvent) => {
      if (isInternalTreeMove(e)) return;
      e.preventDefault();
      e.stopPropagation();
      if (!disabled) {
        e.dataTransfer.dropEffect = 'copy';
      }
    },
    [disabled, isInternalTreeMove],
  );

  const handleDrop = useCallback(
    async (e: DragEvent) => {
      if (isInternalTreeMove(e)) return;
      e.preventDefault();
      e.stopPropagation();
      dragCounterRef.current = 0;
      setIsDragOver(false);

      if (disabled) return;

      let dropped: DroppedFile[];
      try {
        dropped = await collectDroppedFiles(e.dataTransfer);
      } catch (error) {
        toast.error(droppedFilesError(error));
        return;
      }
      if (dropped.length === 0) return;
      if (onFiles) {
        onFiles(dropped);
        return;
      }
      if (!onFilesDropped) return;

      const entries: FileEntry[] = [];
      let skippedBinary = 0;
      let skippedTooLarge = 0;
      for (const { file, path } of dropped) {
        const result = await readFileAsText(file);
        if ('skip' in result) {
          if (result.skip === 'binary') skippedBinary++;
          else skippedTooLarge++;
        } else {
          entries.push({ filename: path, content: result.content });
        }
      }

      if (entries.length > 0 || skippedBinary > 0 || skippedTooLarge > 0) {
        onFilesDropped({ entries, skippedBinary, skippedTooLarge });
      }
    },
    [disabled, onFiles, onFilesDropped, isInternalTreeMove],
  );

  return (
    <section
      aria-label="File upload drop zone"
      className={className ?? 'relative h-full'}
      onDragEnter={handleDragEnter}
      onDragLeave={handleDragLeave}
      onDragOver={handleDragOver}
      onDrop={handleDrop}
    >
      {children}
      {isDragOver && !disabled && (
        <div className="absolute inset-0 z-50 flex items-center justify-center rounded-lg border-2 border-dashed border-primary bg-background/85 backdrop-blur-sm pointer-events-none">
          <div className="flex flex-col items-center gap-2 text-primary">
            <Upload className="h-8 w-8" />
            <span className="text-sm font-medium">
              {typeof label === 'function' ? label(dragCount) : label}
            </span>
          </div>
        </div>
      )}
    </section>
  );
}

/**
 * Recursively read FileSystemEntry items to get all files with relative paths.
 */
async function readEntries(entries: FileSystemEntry[], basePath: string): Promise<File[]> {
  const files: File[] = [];

  for (const entry of entries) {
    if (entry.isFile) {
      const file = await new Promise<File>((resolve, reject) => {
        (entry as FileSystemFileEntry).file(resolve, reject);
      });
      // Create a new File-like with the corrected relative path
      const relativePath = basePath ? `${basePath}/${entry.name}` : entry.name;
      Object.defineProperty(file, 'webkitRelativePath', {
        value: relativePath,
        writable: false,
      });
      files.push(file);
    } else if (entry.isDirectory) {
      const dirReader = (entry as FileSystemDirectoryEntry).createReader();
      const allChildEntries: FileSystemEntry[] = [];
      // readEntries returns batches (browsers cap ~100); loop until empty
      let batch: FileSystemEntry[];
      do {
        batch = await new Promise<FileSystemEntry[]>((resolve, reject) => {
          dirReader.readEntries(resolve, reject);
        });
        allChildEntries.push(...batch);
      } while (batch.length > 0);
      const dirPath = basePath ? `${basePath}/${entry.name}` : entry.name;
      const childFiles = await readEntries(allChildEntries, dirPath);
      files.push(...childFiles);
    }
  }

  return files;
}
