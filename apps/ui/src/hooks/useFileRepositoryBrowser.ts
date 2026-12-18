// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * useFileRepositoryBrowser - the data one file repository browser shows.
 *
 * Shared by the File Repositories page and the file picker dialog, so both
 * page through a folder the same way and search on the server rather than in
 * the rows that happen to be loaded.
 *
 * - Folders come from one summary request per repository: the folders created
 *   on their own and those the files' paths imply. Nothing lists every file to
 *   discover folders.
 * - Files load PAGE_SIZE at a time, newest first; `loadMore` fetches the next
 *   page while the last one came back full.
 * - A search matches file names across the current folder or, with scope
 *   `repository`, the whole repository. Folder rows are not listed then.
 */

import { useEffect, useMemo, useState } from 'react';
import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query';

import { listFileRepositoryFolderSummary, listFilesQuery } from '@/api/client';
import type { FileRepositoryFolderSummary, StoredFileSummary } from '@/api/contract';
import { listDirectChildFolders } from '@/lib/folder-utils';
import { queryKeys } from '@/lib/queries';

/** Files fetched per request; the API allows up to 1000. */
export const FILE_BROWSER_PAGE_SIZE = 200;
/** How long typing pauses before a search request goes out. */
const SEARCH_DEBOUNCE_MS = 300;

export type FileSearchScope = 'folder' | 'repository';

export interface UseFileRepositoryBrowserOptions {
  /** The repository shown; nothing loads while it is null. */
  repositoryId: string | null;
  /** The folder shown ('' for the root). */
  folderPath: string;
  /** Only files of this type (the API's `file_type`). */
  fileType?: string;
  /** False keeps every request back, e.g. while a dialog is closed. */
  enabled?: boolean;
}

export interface FileRepositoryBrowserData {
  search: string;
  setSearch: (value: string) => void;
  scope: FileSearchScope;
  setScope: (value: FileSearchScope) => void;
  /** Whether a search is applied (typed text after the debounce). */
  searching: boolean;
  /** The search text the listed files match, once the debounce settled. */
  appliedSearch: string;
  folders: FileRepositoryFolderSummary[];
  /** Every folder path of the repository, sorted. */
  folderPaths: string[];
  /** Folders directly inside the current one; empty while searching. */
  childFolders: string[];
  files: StoredFileSummary[];
  hasMore: boolean;
  loadMore: () => void;
  loadingMore: boolean;
  /** Any fetch of the file list, a refresh included; Load more waits for it. */
  busy: boolean;
  /** The first page (or the folder summary) is still loading. */
  loading: boolean;
  error: string | null;
  /** Refetch folders and files, e.g. after an upload, move or delete. */
  refresh: () => Promise<void>;
}

function useDebouncedValue<T>(value: T, delayMs: number): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const timer = setTimeout(() => setDebounced(value), delayMs);
    return () => clearTimeout(timer);
  }, [value, delayMs]);
  return debounced;
}

function errorMessage(error: unknown): string | null {
  if (!error) return null;
  return error instanceof Error ? error.message : 'Failed to load files';
}

export function useFileRepositoryBrowser({
  repositoryId,
  folderPath,
  fileType,
  enabled = true,
}: UseFileRepositoryBrowserOptions): FileRepositoryBrowserData {
  const queryClient = useQueryClient();
  const [search, setSearch] = useState('');
  const [scope, setScope] = useState<FileSearchScope>('folder');
  const appliedSearch = useDebouncedValue(search.trim(), SEARCH_DEBOUNCE_MS);
  const searching = appliedSearch !== '';
  const active = enabled && repositoryId !== null;

  const foldersQuery = useQuery({
    queryKey: queryKeys.fileRepositoryFolderSummary(repositoryId ?? 'none'),
    queryFn: () => listFileRepositoryFolderSummary(repositoryId as string),
    enabled: active,
    staleTime: 10000,
  });

  // A repository-wide search names no folder; everything else lists one.
  const listedFolder = searching && scope === 'repository' ? null : folderPath;
  const filesQuery = useInfiniteQuery({
    queryKey: queryKeys.fileRepositoryFiles(repositoryId ?? 'none', {
      folderPath: listedFolder,
      search: appliedSearch,
      fileType: fileType ?? null,
    }),
    queryFn: ({ pageParam }) =>
      listFilesQuery({
        fileRepositoryId: repositoryId as string,
        folderPath: listedFolder ?? undefined,
        search: appliedSearch || undefined,
        type: fileType,
        limit: FILE_BROWSER_PAGE_SIZE,
        offset: pageParam,
      }),
    initialPageParam: 0,
    getNextPageParam: (lastPage, _pages, lastOffset) =>
      lastPage.length === FILE_BROWSER_PAGE_SIZE ? lastOffset + FILE_BROWSER_PAGE_SIZE : undefined,
    enabled: active,
    staleTime: 10000,
  });

  const folders = useMemo(() => foldersQuery.data ?? [], [foldersQuery.data]);
  const folderPaths = useMemo(() => folders.map((folder) => folder.path), [folders]);
  const childFolders = useMemo(
    () => (searching ? [] : listDirectChildFolders(folderPaths, folderPath)),
    [folderPaths, folderPath, searching],
  );
  const files = useMemo(() => {
    // Offsets over a list ordered newest first shift when a file is added
    // between two pages, so one file can come back twice.
    const seen = new Set<string>();
    const rows: StoredFileSummary[] = [];
    for (const page of filesQuery.data?.pages ?? []) {
      for (const file of page) {
        if (!seen.has(file.id)) {
          seen.add(file.id);
          rows.push(file);
        }
      }
    }
    return rows;
  }, [filesQuery.data]);

  // A next page fetched during a refresh would cancel it and be appended to
  // the stale pages, so loading more waits until the list is not fetching.
  const { fetchNextPage, hasNextPage, isFetching, isFetchingNextPage } = filesQuery;

  return {
    search,
    setSearch,
    scope,
    setScope,
    searching,
    appliedSearch,
    folders,
    folderPaths,
    childFolders,
    files,
    hasMore: hasNextPage,
    loadMore: () => {
      if (hasNextPage && !isFetching) void fetchNextPage();
    },
    loadingMore: isFetchingNextPage,
    busy: isFetching,
    loading: active && (foldersQuery.isPending || filesQuery.isPending),
    error: errorMessage(filesQuery.error) ?? errorMessage(foldersQuery.error),
    refresh: async () => {
      if (!repositoryId) return;
      await queryClient.invalidateQueries({
        queryKey: queryKeys.fileRepositoryBrowser(repositoryId),
      });
    },
  };
}
