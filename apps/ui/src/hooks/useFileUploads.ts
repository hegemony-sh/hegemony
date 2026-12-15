// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * useFileUploads - a queue of uploads into one file repository, with progress.
 *
 * Every upload on the File Repositories page goes through it: files dropped on
 * the list or a folder, and the Upload dialog. Two files upload at a time; the
 * rest wait. Each file can be cancelled or retried, and a failed one keeps the
 * API's reason. The batch shares one set of tags: changing them applies to the
 * files still waiting and is saved on the files already uploaded.
 *
 * UploadProgressPanel shows the queue.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { apiErrorDetail, updateFile, uploadFile } from '@/api/client';
import type { StoredFile } from '@/api/contract';

/** At most this many files upload at once; large images share the bandwidth. */
const CONCURRENT_UPLOADS = 2;

export type UploadStatus = 'queued' | 'uploading' | 'done' | 'existing' | 'failed' | 'cancelled';

export interface UploadItem {
  id: string;
  /** The repository it goes into: the one shown when it was queued. */
  repositoryId: string;
  file: File;
  /** The folder it goes into ('' for the root). */
  folder: string;
  status: UploadStatus;
  /** Bytes sent so far. */
  loaded: number;
  /** The API's reason for a failed upload. */
  error?: string;
  /** The stored file: the new one, or for "existing" the one with the same content. */
  stored?: StoredFile;
}

/** A file to upload and where it goes. */
export interface UploadRequest {
  file: File;
  folder: string;
}

export interface FileUploads {
  items: UploadItem[];
  /** Files waiting or uploading. */
  active: number;
  /** Bytes of every file in the batch. */
  totalBytes: number;
  /** Tags every file of the batch gets. */
  batchTags: Record<string, string>;
  setBatchTags: (tags: Record<string, string>) => void;
  /** Queue files; tags and attributes, when given, apply to the batch and these files. */
  add: (
    requests: UploadRequest[],
    fields?: { tags?: Record<string, string>; attributes?: Record<string, unknown> },
  ) => void;
  cancel: (id: string) => void;
  cancelAll: () => void;
  retry: (id: string) => void;
  /** Forget the finished files; the panel closes once nothing is left. */
  clear: () => void;
}

const ACTIVE: UploadStatus[] = ['queued', 'uploading'];

function isAbort(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'AbortError';
}

/** Tags of *previous* that *next* drops, and the keys *next* sets or changes. */
function tagsDiff(previous: Record<string, string>, next: Record<string, string>) {
  const removed = Object.keys(previous).filter((key) => !(key in next));
  const set = Object.fromEntries(
    Object.entries(next).filter(([key, value]) => previous[key] !== value),
  );
  return { removed, set };
}

export function useFileUploads(
  repositoryId: string,
  /** Called after each file is stored, e.g. to refresh the list. */
  onUploaded?: (stored: StoredFile) => void,
): FileUploads {
  const [items, setItems] = useState<UploadItem[]>([]);
  const [batchTags, setBatchTagsState] = useState<Record<string, string>>({});
  const itemsRef = useRef(items);
  itemsRef.current = items;
  const batchTagsRef = useRef(batchTags);
  batchTagsRef.current = batchTags;
  const attributesRef = useRef(new Map<string, Record<string, unknown>>());
  const controllers = useRef(new Map<string, AbortController>());
  const onUploadedRef = useRef(onUploaded);
  onUploadedRef.current = onUploaded;
  const nextId = useRef(0);

  const patch = useCallback((id: string, change: Partial<UploadItem>) => {
    setItems((previous) =>
      previous.map((item) => (item.id === id ? { ...item, ...change } : item)),
    );
  }, []);

  const start = useCallback(
    async (item: UploadItem) => {
      const controller = new AbortController();
      controllers.current.set(item.id, controller);
      patch(item.id, { status: 'uploading', loaded: 0, error: undefined });
      try {
        const tags = batchTagsRef.current;
        const stored = await uploadFile(
          item.repositoryId,
          item.file,
          'file',
          undefined,
          {
            tags: Object.keys(tags).length > 0 ? tags : undefined,
            attributes: attributesRef.current.get(item.id),
          },
          item.folder,
          {
            signal: controller.signal,
            onProgress: (loaded) => patch(item.id, { loaded }),
          },
        );
        // The same content stored before is not stored again: the API answers
        // with that file, which may have another name or folder.
        const elsewhere =
          stored.filename !== item.file.name || (stored.folder_path || '') !== item.folder;
        patch(item.id, {
          status: elsewhere ? 'existing' : 'done',
          loaded: item.file.size,
          stored,
        });
        // Tags changed while this file was on its way are saved on it too.
        if (!elsewhere) {
          const { removed, set } = tagsDiff(tags, batchTagsRef.current);
          if (removed.length > 0 || Object.keys(set).length > 0) {
            await updateFile(stored.id, { tags: set, remove_tags: removed }).catch(() => {});
          }
        }
        onUploadedRef.current?.(stored);
      } catch (error) {
        if (isAbort(error)) {
          patch(item.id, { status: 'cancelled' });
        } else {
          patch(item.id, {
            status: 'failed',
            error:
              apiErrorDetail(error) ?? (error instanceof Error ? error.message : 'Upload failed'),
          });
        }
      } finally {
        controllers.current.delete(item.id);
      }
    },
    [patch],
  );

  // Start waiting files while fewer than CONCURRENT_UPLOADS run.
  useEffect(() => {
    const running = items.filter((item) => item.status === 'uploading').length;
    const waiting = items.filter((item) => item.status === 'queued');
    for (const item of waiting.slice(0, Math.max(0, CONCURRENT_UPLOADS - running))) {
      if (!controllers.current.has(item.id)) void start(item);
    }
  }, [items, start]);

  // Leaving the page stops the uploads; switching repository does not (each
  // file keeps the repository it was queued for).
  useEffect(() => {
    const running = controllers.current;
    return () => {
      for (const controller of running.values()) controller.abort();
    };
  }, []);

  const add = useCallback<FileUploads['add']>(
    (requests, fields) => {
      if (fields?.tags) setBatchTagsState(fields.tags);
      const added = requests.map((request) => {
        const id = `upload-${++nextId.current}`;
        if (fields?.attributes) attributesRef.current.set(id, fields.attributes);
        const item: UploadItem = {
          id,
          repositoryId,
          file: request.file,
          folder: request.folder,
          status: 'queued',
          loaded: 0,
        };
        return item;
      });
      setItems((previous) => [...previous, ...added]);
    },
    [repositoryId],
  );

  const cancel = useCallback(
    (id: string) => {
      const controller = controllers.current.get(id);
      if (controller) controller.abort();
      else patch(id, { status: 'cancelled' });
    },
    [patch],
  );

  const cancelAll = useCallback(() => {
    for (const item of itemsRef.current) {
      if (ACTIVE.includes(item.status)) cancel(item.id);
    }
  }, [cancel]);

  const retry = useCallback(
    (id: string) => patch(id, { status: 'queued', loaded: 0, error: undefined }),
    [patch],
  );

  const clear = useCallback(() => {
    setItems((previous) => previous.filter((item) => ACTIVE.includes(item.status)));
  }, []);

  const setBatchTags = useCallback(
    (tags: Record<string, string>) => {
      const { removed, set } = tagsDiff(batchTagsRef.current, tags);
      setBatchTagsState(tags);
      batchTagsRef.current = tags;
      if (removed.length === 0 && Object.keys(set).length === 0) return;
      // Files already uploaded in this batch get the change too.
      for (const item of itemsRef.current) {
        if (item.status === 'done' && item.stored) {
          void updateFile(item.stored.id, { tags: set, remove_tags: removed }).catch((error) =>
            patch(item.id, {
              error: `Tags not saved: ${apiErrorDetail(error) ?? 'request failed'}`,
            }),
          );
        }
      }
    },
    [patch],
  );

  const active = items.filter((item) => ACTIVE.includes(item.status)).length;
  const totalBytes = useMemo(() => items.reduce((sum, item) => sum + item.file.size, 0), [items]);

  // A new batch starts with no tags once the panel is closed.
  useEffect(() => {
    if (items.length === 0) setBatchTagsState({});
  }, [items.length]);

  return {
    items,
    active,
    totalBytes,
    batchTags,
    setBatchTags,
    add,
    cancel,
    cancelAll,
    retry,
    clear,
  };
}
