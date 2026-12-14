// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FileRepositoryBrowser - the folder and file list of one file repository.
 *
 * One component for the File Repositories page (manage: row actions, folder
 * actions, a click opens the file) and the file picker dialog (pick: single or
 * multiple selection). The data comes from useFileRepositoryBrowser, which the
 * caller holds so it can refresh after its own changes and read the folder
 * list for its dialogs.
 *
 * It adds to ResourceBrowser a search box that asks the server (this folder,
 * or the whole repository), a Folder column for repository-wide results, and
 * "Load more" while the server has more files than are loaded.
 */

import { useMemo } from 'react';
import { Search } from 'lucide-react';

import type { StoredFileSummary } from '@/api/contract';
import type { Column } from '@/components/DataTable';
import { ResourceBrowser, type ResourceItem } from '@/components/ResourceBrowser';
import { Button } from '@/components/ui/button';
import { ErrorBanner } from '@/components/ui/error-banner';
import { Input } from '@/components/ui/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import type { FileRepositoryBrowserData, FileSearchScope } from '@/hooks/useFileRepositoryBrowser';

export type FileBrowserItem = ResourceItem<StoredFileSummary | null>;

export interface FileRepositoryBrowserProps {
  browser: FileRepositoryBrowserData;
  folderPath: string;
  onNavigate: (path: string) => void;
  /** Columns after Name; the browser adds Folder itself for repository-wide results. */
  columns: Column<FileBrowserItem>[];
  selectionMode?: 'none' | 'single' | 'multiple';
  selectedIds?: string[];
  /** The new selection, and the files of it this browser has loaded. */
  onSelectionChange?: (ids: string[], loadedFiles: StoredFileSummary[]) => void;
  onFileClick?: (file: StoredFileSummary) => void;
  /** Shown beside the breadcrumb, e.g. folder actions. */
  actions?: React.ReactNode;
  emptyMessage?: string;
  emptyIcon?: React.ReactNode;
  emptyAction?: React.ReactNode;
  /** Extra loading state of the caller, e.g. its repository list. */
  loading?: boolean;
}

const SCOPE_LABELS: Record<FileSearchScope, string> = {
  folder: 'This folder',
  repository: 'Whole repository',
};

function folderItem(path: string): FileBrowserItem {
  return {
    id: `folder:${path}`,
    name: path.split('/').pop() || path,
    type: 'folder',
    path,
    raw: null,
  };
}

function fileItem(file: StoredFileSummary): FileBrowserItem {
  return {
    id: file.id,
    name: file.filename,
    type: 'file',
    path: file.folder_path || '',
    size: file.size_bytes,
    updatedAt: file.created_at,
    raw: file,
  };
}

export function FileRepositoryBrowser({
  browser,
  folderPath,
  onNavigate,
  columns,
  selectionMode = 'none',
  selectedIds,
  onSelectionChange,
  onFileClick,
  actions,
  emptyMessage = 'No files or folders found.',
  emptyIcon,
  emptyAction,
  loading = false,
}: FileRepositoryBrowserProps) {
  const { files, childFolders, searching, appliedSearch, scope } = browser;
  const repositoryWide = searching && scope === 'repository';

  const items = useMemo(
    () => [...childFolders.map(folderItem), ...files.map(fileItem)],
    [childFolders, files],
  );

  const allColumns = useMemo<Column<FileBrowserItem>[]>(() => {
    if (!repositoryWide) return columns;
    const folderColumn: Column<FileBrowserItem> = {
      id: 'folder',
      header: 'Folder',
      accessor: (item) => (
        <button
          type="button"
          className="font-mono text-xs text-muted-foreground hover:text-foreground hover:underline"
          onClick={(event) => {
            event.stopPropagation();
            browser.setSearch('');
            onNavigate(item.path);
          }}
          title="Open this folder"
        >
          {item.path || '/'}
        </button>
      ),
      sortValue: (item) => item.path,
      filterValue: (item) => item.path,
    };
    return [folderColumn, ...columns];
  }, [browser, columns, onNavigate, repositoryWide]);

  const noMatches = `No files match “${appliedSearch}”${
    repositoryWide ? ' in this repository' : ' in this folder'
  }.`;

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative w-full sm:max-w-sm">
          <Search className="pointer-events-none absolute top-2.5 left-2.5 size-4 text-muted-foreground" />
          <Input
            type="search"
            className="pl-8"
            placeholder="Search file names…"
            aria-label="Search file names"
            value={browser.search}
            onChange={(event) => browser.setSearch(event.target.value)}
          />
        </div>
        <Select value={scope} onValueChange={(value) => browser.setScope(value as FileSearchScope)}>
          <SelectTrigger className="w-44" aria-label="Search in">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {(Object.keys(SCOPE_LABELS) as FileSearchScope[]).map((value) => (
              <SelectItem key={value} value={value}>
                {SCOPE_LABELS[value]}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      {browser.error && <ErrorBanner error={browser.error} />}

      <ResourceBrowser<StoredFileSummary | null>
        items={items}
        currentPath={folderPath}
        onNavigate={(path) => {
          // Leaving a folder from repository-wide results ends that search.
          if (repositoryWide) browser.setSearch('');
          onNavigate(path);
        }}
        onFileClick={onFileClick ? (item) => item.raw && onFileClick(item.raw) : undefined}
        columns={allColumns}
        selectionMode={selectionMode}
        selectedIds={selectedIds}
        onSelectionChange={
          onSelectionChange
            ? (ids) => {
                const wanted = new Set(ids);
                onSelectionChange(
                  ids,
                  files.filter((file) => wanted.has(file.id)),
                );
              }
            : undefined
        }
        actions={actions}
        isLoading={browser.loading || loading}
        emptyTitle={searching ? 'No matches' : undefined}
        emptyMessage={searching ? noMatches : emptyMessage}
        folderEmptyMessage={searching ? noMatches : undefined}
        emptyIcon={emptyIcon}
        emptyAction={searching ? undefined : emptyAction}
      />

      {(browser.hasMore || files.length > 0) && (
        <div className="flex flex-wrap items-center justify-between gap-2 text-sm text-muted-foreground">
          <span>
            {files.length} {files.length === 1 ? 'file' : 'files'} loaded
            {browser.hasMore ? ', more on the server' : ''}
          </span>
          {browser.hasMore && (
            <Button
              variant="outline"
              size="sm"
              onClick={browser.loadMore}
              disabled={browser.loadingMore}
            >
              {browser.loadingMore ? 'Loading…' : 'Load more files'}
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
