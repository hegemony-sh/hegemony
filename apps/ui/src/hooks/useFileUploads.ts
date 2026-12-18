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

import { apiErrorDetail, resumableUploadFile, updateFile } from '@/api/client';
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
  /** Why the batch tags could not be saved on this uploaded file; retry saves them again. */
  tagsError?: string;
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
  /** Upload a failed or cancelled file again, or save the batch tags again. */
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

/**
 * What a stored file holds of the tags an upload sent. A fresh file holds them
 * all; one the API had already (same name, folder and content) keeps its own
 * values. Its other tags are not the batch's to remove.
 */
function batchTagsHeld(held: Record<string, string> | undefined, sent: Record<string, string>) {
  return Object.fromEntries(
    Object.keys(sent)
      .filter((key) => held?.[key] !== undefined)
      .map((key) => [key, held?.[key] as string]),
  );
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
  // The batch tags each stored file has, and the queue of saves per stored
  // file (kept across batches: the same file can come back in a later one):
  // one save at a time, each from what the file has to the batch tags then.
  const appliedTags = useRef(new Map<string, Record<string, string>>());
  const tagSaves = useRef(new Map<string, Promise<void>>());
  const onUploadedRef = useRef(onUploaded);
  onUploadedRef.current = onUploaded;
  const nextId = useRef(0);

  const patch = useCallback((id: string, change: Partial<UploadItem>) => {
    setItems((previous) =>
      previous.map((item) => (item.id === id ? { ...item, ...change } : item)),
    );
  }, []);

  // Bring an uploaded file's tags to the batch tags; a failure shows on it.
  const syncTags = useCallback(
    (id: string, fileId: string, uploadedWith?: Record<string, string>) => {
      // The batch tags when this save was asked for: a later batch must not
      // reach a save that waits behind another one.
      const want = batchTagsRef.current;
      const previous = tagSaves.current.get(fileId) ?? Promise.resolve();
      const next = previous.then(async () => {
        if (uploadedWith) appliedTags.current.set(fileId, uploadedWith);
        const have = appliedTags.current.get(fileId) ?? {};
        const { removed, set } = tagsDiff(have, want);
        if (removed.length === 0 && Object.keys(set).length === 0) {
          patch(id, { tagsError: undefined });
          return;
        }
        try {
          await updateFile(fileId, { tags: set, remove_tags: removed });
          appliedTags.current.set(fileId, want);
          patch(id, { tagsError: undefined });
        } catch (error) {
          patch(id, {
            tagsError: `Tags not saved: ${apiErrorDetail(error) ?? 'request failed'}`,
          });
        }
      });
      tagSaves.current.set(fileId, next);
    },
    [patch],
  );

  const start = useCallback(
    async (item: UploadItem) => {
      const controller = new AbortController();
      controllers.current.set(item.id, controller);
      patch(item.id, { status: 'uploading', loaded: 0, error: undefined });
      try {
        const tags = batchTagsRef.current;
        // Sent in chunks: a dropped connection resumes instead of starting over.
        const stored = await resumableUploadFile(
          item.repositoryId,
          item.file,
          'file',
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
        // A file stored before in another place keeps its own tags. One in
        // this place comes back unchanged: its baseline is what it holds.
        if (!elsewhere) {
          syncTags(item.id, stored.id, batchTagsHeld(stored.tags, tags));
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
    [patch, syncTags],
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

  // Files already uploaded in this batch get every change of its tags too.
  const setBatchTags = useCallback(
    (tags: Record<string, string>) => {
      setBatchTagsState(tags);
      batchTagsRef.current = tags;
      for (const item of itemsRef.current) {
        if (item.status === 'done' && item.stored) syncTags(item.id, item.stored.id);
      }
    },
    [syncTags],
  );

  const add = useCallback<FileUploads['add']>(
    (requests, fields) => {
      if (fields?.tags) setBatchTags(fields.tags);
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
    [repositoryId, setBatchTags],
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
    (id: string) => {
      const item = itemsRef.current.find((each) => each.id === id);
      if (item?.status === 'done' && item.stored) {
        syncTags(id, item.stored.id);
        return;
      }
      patch(id, { status: 'queued', loaded: 0, error: undefined });
    },
    [patch, syncTags],
  );

  const clear = useCallback(() => {
    setItems((previous) => previous.filter((item) => ACTIVE.includes(item.status)));
  }, []);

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
