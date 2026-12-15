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
 * "Load more" while the server has more files than are loaded. The page also
 * turns on a folder tree beside the list, a "…" menu on each file (the same
 * menu opens on right-click) and checkboxes with a bulk action bar.
 *
 * With onDropFiles, files can be dragged onto a folder in the tree or in the
 * list (".." too). Dragging a ticked file takes every ticked file along. Like
 * FileTree (flow attachments) it uses native drag and drop and marks the drag
 * with TREE_MOVE_MIME, so an upload drop zone ignores it.
 *
 * With onUploadFiles, files dragged from the computer upload: dropped on the
 * list into the open folder, on a folder of the tree into that folder. A
 * dropped folder keeps its structure (UploadDropzone walks it).
 */

import { toast } from 'sonner';
import { cloneElement, useMemo, useState } from 'react';
import { Search } from 'lucide-react';
import { Panel, PanelGroup, PanelResizeHandle } from 'react-resizable-panels';

import type { StoredFileSummary } from '@/api/contract';
import { BulkActionToolbar, type BulkActionToolbarAction } from '@/components/BulkActionToolbar';
import type { Column } from '@/components/DataTable';
import { ResourceBrowser, type ResourceItem } from '@/components/ResourceBrowser';
import { RowActions, RowContextMenu, type RowAction } from '@/components/RowActions';
import { FolderTree, type FolderTreeDrop } from '@/components/files/FolderTree';
import { TREE_MOVE_MIME } from '@/components/files/attachmentTree';
import {
  UploadDropzone,
  collectDroppedFiles,
  droppedFilesError,
  type DroppedFile,
} from '@/components/files/UploadDropzone';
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
import { cn } from '@/lib/utils';

export type FileBrowserItem = ResourceItem<StoredFileSummary | null>;

export interface FileRepositoryBrowserProps {
  browser: FileRepositoryBrowserData;
  folderPath: string;
  onNavigate: (path: string) => void;
  /** Columns after Name; the browser adds Folder itself for repository-wide results. */
  columns: Column<FileBrowserItem>[];
  /** single / multiple pick on click; bulk adds checkboxes and the bulk bar. */
  selectionMode?: 'none' | 'single' | 'multiple' | 'bulk';
  selectedIds?: string[];
  /** The new selection, and the files of it this browser has loaded. */
  onSelectionChange?: (ids: string[], loadedFiles: StoredFileSummary[]) => void;
  onFileClick?: (file: StoredFileSummary) => void;
  /** Shown beside the breadcrumb, e.g. folder actions. */
  actions?: React.ReactNode;
  emptyMessage?: string;
  emptyIcon?: React.ReactNode;
  emptyAction?: React.ReactNode;
  /** Shown in an empty folder below the root. */
  folderEmptyMessage?: string;
  /** Extra loading state of the caller, e.g. its repository list. */
  loading?: boolean;
  /** A resizable folder tree beside the list. */
  showFolderTree?: boolean;
  /** The file's "…" menu, also opened by right-clicking its row. */
  fileActions?: (file: StoredFileSummary) => RowAction[];
  /** The bar shown while files are ticked (selectionMode "bulk"). */
  bulkActions?: BulkActionToolbarAction[];
  /** Moves files dragged onto a folder; without it, nothing can be dragged. */
  onDropFiles?: (files: StoredFileSummary[], destination: string) => void;
  /** Uploads files dropped from the computer; without it, nothing can be dropped in. */
  onUploadFiles?: (files: DroppedFile[], destination: string) => void;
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
  folderEmptyMessage,
  loading = false,
  showFolderTree = false,
  fileActions,
  bulkActions,
  onDropFiles,
  onUploadFiles,
}: FileRepositoryBrowserProps) {
  const { files, childFolders, searching, appliedSearch, scope } = browser;
  const repositoryWide = searching && scope === 'repository';

  // Leaving a folder from repository-wide results ends that search.
  const navigate = (path: string) => {
    if (repositoryWide) browser.setSearch('');
    onNavigate(path);
  };

  const items = useMemo(
    () => [...childFolders.map(folderItem), ...files.map(fileItem)],
    [childFolders, files],
  );

  const allColumns = useMemo<Column<FileBrowserItem>[]>(() => {
    const withMenu: Column<FileBrowserItem>[] = fileActions
      ? [
          ...columns,
          {
            id: 'actions',
            header: 'Actions',
            accessor: (item) =>
              item.type === 'file' && item.raw ? (
                <div className="flex justify-end">
                  <RowActions actions={fileActions(item.raw)} />
                </div>
              ) : null,
            className: 'w-12',
            sortable: false,
            filterable: false,
          },
        ]
      : columns;
    if (!repositoryWide) return withMenu;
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
    return [folderColumn, ...withMenu];
  }, [browser, columns, fileActions, onNavigate, repositoryWide]);

  // A refresh can drop a ticked file: count only the ones still listed.
  const selectedLoaded = useMemo(() => {
    const wanted = new Set(selectedIds ?? []);
    return files.filter((file) => wanted.has(file.id));
  }, [files, selectedIds]);

  // Drag and drop: the files being dragged, and the folder row under them.
  const [dragged, setDragged] = useState<StoredFileSummary[] | null>(null);
  const [rowDropTarget, setRowDropTarget] = useState<string | null>(null);

  const endDrag = () => {
    setDragged(null);
    setRowDropTarget(null);
  };

  /** The dragged files not already in *path*: the ones a drop there moves. */
  const movingTo = (path: string) =>
    (dragged ?? []).filter((file) => (file.folder_path || '') !== path);

  const dropOn = (path: string) => {
    const moving = movingTo(path);
    endDrag();
    if (moving.length > 0) onDropFiles?.(moving, path);
  };

  const fromComputer = (event: React.DragEvent) =>
    Array.from(event.dataTransfer.types).includes('Files');

  const treeDrop: FolderTreeDrop | undefined =
    onDropFiles || onUploadFiles
      ? {
          canDrop: (path, event) => {
            if (fromComputer(event)) return onUploadFiles ? 'copy' : false;
            return onDropFiles && movingTo(path).length > 0 ? 'move' : false;
          },
          onDrop: (path, event) => {
            if (!fromComputer(event)) {
              dropOn(path);
              return;
            }
            void collectDroppedFiles(event.dataTransfer).then(
              (files) => files.length > 0 && onUploadFiles?.(files, path),
              (error) => toast.error(droppedFilesError(error)),
            );
          },
        }
      : undefined;

  const startDrag = (event: React.DragEvent, file: StoredFileSummary) => {
    const ticked = selectedLoaded.some((selected) => selected.id === file.id);
    const files = ticked ? selectedLoaded : [file];
    setDragged(files);
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData(TREE_MOVE_MIME, '1');
    event.dataTransfer.setData('text/plain', files.map((each) => each.filename).join('\n'));
  };

  const wrapRow = (item: FileBrowserItem, row: React.ReactElement): React.ReactNode => {
    let element = row;
    if (onDropFiles && item.type === 'file' && item.raw) {
      const file = item.raw;
      element = cloneElement(row, {
        draggable: true,
        onDragStart: (event: React.DragEvent) => startDrag(event, file),
        onDragEnd: endDrag,
      });
    } else if (onDropFiles && item.type === 'folder') {
      element = cloneElement(row, {
        onDragOver: (event: React.DragEvent) => {
          if (movingTo(item.path).length === 0) return;
          event.preventDefault();
          event.dataTransfer.dropEffect = 'move';
          setRowDropTarget(item.id);
        },
        onDragLeave: () => setRowDropTarget((current) => (current === item.id ? null : current)),
        onDrop: (event: React.DragEvent) => {
          if (movingTo(item.path).length === 0) return;
          event.preventDefault();
          dropOn(item.path);
        },
        className: cn(
          row.props.className,
          rowDropTarget === item.id && 'bg-primary/10 outline outline-1 outline-primary',
        ),
      });
    }
    if (fileActions && item.type === 'file' && item.raw) {
      return <RowContextMenu actions={fileActions(item.raw)}>{element}</RowContextMenu>;
    }
    return element;
  };

  const noMatches = `No files match “${appliedSearch}”${
    repositoryWide ? ' in this repository' : ' in this folder'
  }.`;

  const list = (
    <ResourceBrowser<StoredFileSummary | null>
      items={items}
      currentPath={folderPath}
      onNavigate={navigate}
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
      wrapRow={fileActions || onDropFiles ? wrapRow : undefined}
      actions={actions}
      isLoading={browser.loading || loading}
      emptyTitle={searching ? 'No matches' : undefined}
      emptyMessage={searching ? noMatches : emptyMessage}
      folderEmptyMessage={searching ? noMatches : folderEmptyMessage}
      emptyIcon={emptyIcon}
      emptyAction={searching ? undefined : emptyAction}
    />
  );

  const where = repositoryWide
    ? 'in this repository'
    : folderPath
      ? `in ${folderPath}`
      : 'in the root';

  const body = (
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

      {selectionMode === 'bulk' && bulkActions && onSelectionChange && (
        <BulkActionToolbar
          className="mb-0"
          selectedCount={selectedLoaded.length}
          onClearSelection={() => onSelectionChange([], [])}
          actions={bulkActions}
          itemLabel="file"
        />
      )}

      {list}

      {(browser.hasMore || files.length > 0) && (
        <div className="flex flex-wrap items-center justify-between gap-2 text-sm text-muted-foreground">
          <span>
            Showing {files.length} {files.length === 1 ? 'file' : 'files'} {where}
            {browser.hasMore ? ', more on the server' : ''}
          </span>
          {browser.hasMore && (
            <Button variant="outline" size="sm" onClick={browser.loadMore} disabled={browser.busy}>
              {browser.loadingMore ? 'Loading…' : 'Load more files'}
            </Button>
          )}
        </div>
      )}
    </div>
  );

  const droppable = onUploadFiles ? (
    <UploadDropzone
      className="relative h-full p-3"
      onFiles={(files) => onUploadFiles(files, folderPath)}
      label={(count: number) => (
        <span className="flex flex-col items-center gap-1 text-center">
          <span className="text-base font-semibold">
            Drop {count > 0 ? `${count} ${count === 1 ? 'item' : 'items'}` : 'files'} to upload into{' '}
            {folderPath || 'the root'}
          </span>
          <span className="text-xs font-normal">Folders keep their structure</span>
        </span>
      )}
    >
      {body}
    </UploadDropzone>
  ) : (
    <div className={showFolderTree ? 'p-3' : undefined}>{body}</div>
  );

  if (!showFolderTree) return droppable;

  // The tree is a full-height column; search, list and footer sit beside it.
  return (
    <PanelGroup
      direction="horizontal"
      autoSaveId="file-repository-browser"
      className="min-h-[28rem] rounded-lg border bg-card"
    >
      <Panel defaultSize={22} minSize={12} maxSize={45}>
        <div className="h-full overflow-y-auto p-2">
          <p className="px-2 pt-1 pb-2 text-xs font-medium text-muted-foreground">Folders</p>
          <FolderTree
            label="Folders"
            folders={browser.folders}
            currentPath={folderPath}
            onNavigate={navigate}
            drop={treeDrop}
          />
        </div>
      </Panel>
      <PanelResizeHandle
        className="w-px bg-border transition-colors hover:bg-primary/40 data-[resize-handle-state=drag]:bg-primary/40"
        aria-label="Resize the folder tree"
      />
      <Panel minSize={40}>{droppable}</Panel>
    </PanelGroup>
  );
}
