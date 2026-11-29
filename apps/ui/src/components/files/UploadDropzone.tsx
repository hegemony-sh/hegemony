// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * UploadDropzone — Drag-and-drop zone for file/folder uploads.
 *
 * Wraps child content and shows a visual overlay when files are dragged over.
 * Handles both individual file drops and folder drops (preserving relative paths).
 */
import { useState, useCallback, useRef, type ReactNode, type DragEvent } from 'react';
import { Upload } from 'lucide-react';
import { TREE_MOVE_MIME } from './attachmentTree';

interface UploadDropzoneProps {
  onFilesDropped: (result: UploadResult) => void;
  disabled?: boolean;
  children: ReactNode;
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

export function UploadDropzone({ onFilesDropped, disabled, children }: UploadDropzoneProps) {
  const [isDragOver, setIsDragOver] = useState(false);
  const dragCounterRef = useRef(0);

  const isInternalTreeMove = useCallback((e: DragEvent): boolean => {
    const types = e.dataTransfer?.types;
    if (!types) return false;
    return Array.from(types).includes(TREE_MOVE_MIME);
  }, []);

  const handleDragEnter = useCallback(
    (e: DragEvent) => {
      if (isInternalTreeMove(e)) return;
      e.preventDefault();
      e.stopPropagation();
      if (disabled) return;
      dragCounterRef.current++;
      if (dragCounterRef.current === 1) {
        setIsDragOver(true);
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

      const items = e.dataTransfer.items;
      const fileList: File[] = [];

      if (items) {
        // Try to get directory entries for folder support
        const entries: FileSystemEntry[] = [];
        for (let i = 0; i < items.length; i++) {
          const entry = items[i].webkitGetAsEntry?.();
          if (entry) {
            entries.push(entry);
          }
        }

        if (entries.length > 0) {
          // Recursively read directory entries
          const files = await readEntries(entries, '');
          fileList.push(...files);
        } else {
          // Fallback: standard file list
          for (let i = 0; i < e.dataTransfer.files.length; i++) {
            fileList.push(e.dataTransfer.files[i]);
          }
        }
      } else {
        for (let i = 0; i < e.dataTransfer.files.length; i++) {
          fileList.push(e.dataTransfer.files[i]);
        }
      }

      if (fileList.length === 0) return;

      const entries: FileEntry[] = [];
      let skippedBinary = 0;
      let skippedTooLarge = 0;
      for (const file of fileList) {
        const result = await readFileAsText(file);
        if ('skip' in result) {
          if (result.skip === 'binary') skippedBinary++;
          else skippedTooLarge++;
        } else {
          const filename = resolveFilePath(file).replace(/\\/g, '/').replace(/^\.\//, '');
          entries.push({ filename, content: result.content });
        }
      }

      if (entries.length > 0 || skippedBinary > 0 || skippedTooLarge > 0) {
        onFilesDropped({ entries, skippedBinary, skippedTooLarge });
      }
    },
    [disabled, onFilesDropped, isInternalTreeMove],
  );

  return (
    <section
      aria-label="File upload drop zone"
      className="relative h-full"
      onDragEnter={handleDragEnter}
      onDragLeave={handleDragLeave}
      onDragOver={handleDragOver}
      onDrop={handleDrop}
    >
      {children}
      {isDragOver && !disabled && (
        <div className="absolute inset-0 z-50 flex items-center justify-center bg-primary/10 border-2 border-dashed border-primary rounded-lg pointer-events-none">
          <div className="flex flex-col items-center gap-2 text-primary">
            <Upload className="h-8 w-8" />
            <span className="text-sm font-medium">Drop files to upload</span>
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
