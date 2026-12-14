// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import * as React from 'react';
import {
  Archive,
  ChevronRight,
  CornerLeftUp,
  File as FileIcon,
  FileCode,
  FileText,
  Folder,
  HardDrive,
} from 'lucide-react';
import { DataTable, type Column } from './DataTable';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { EmptyState } from './EmptyState';

/** Disk images, archives, text and config files each get their own icon. */
const FILE_KINDS: { pattern: RegExp; icon: typeof FileIcon; label: string }[] = [
  { pattern: /\.(bin|img|iso|qcow2|vmdk|ova|ovf|pkg)$/i, icon: HardDrive, label: 'Image' },
  { pattern: /\.(tar|tgz|gz|zip|bz2|xz|7z|rpm|deb)$/i, icon: Archive, label: 'Archive' },
  {
    pattern: /\.(cfg|conf|ya?ml|json|j2|jinja2?|py|sh|xml|toml|ini)$/i,
    icon: FileCode,
    label: 'Config or script',
  },
  { pattern: /\.(txt|md|pdf|csv|log|rst)$/i, icon: FileText, label: 'Document' },
];

function FileKindIcon({ name }: { name: string }) {
  const kind = FILE_KINDS.find(({ pattern }) => pattern.test(name));
  const Icon = kind?.icon ?? FileIcon;
  return <Icon className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />;
}

export interface ResourceItem<T = any> {
  id: string;
  name: string;
  type: 'folder' | 'file';
  path: string; // Full path for folders, folder path for files
  size?: number;
  updatedAt?: string;
  raw: T;
}

export interface ResourceBrowserProps<T = any> {
  items: ResourceItem<T>[];
  currentPath: string;
  onNavigate: (path: string) => void;
  onFileClick?: (item: ResourceItem<T>) => void;
  columns: Column<ResourceItem<T>>[];
  /**
   * single / multiple: a picker, where a click on a file selects it.
   * bulk: checkboxes for bulk actions (with select all), while a click on a
   * file still opens it.
   */
  selectionMode?: 'none' | 'single' | 'multiple' | 'bulk';
  selectedIds?: string[];
  onSelectionChange?: (selectedIds: string[]) => void;
  actions?: React.ReactNode;
  emptyMessage?: string;
  /** Title of the empty state at the root (default "Empty"). */
  emptyTitle?: string;
  /** Message for an empty folder below the root (default "This folder is empty."). */
  folderEmptyMessage?: string;
  emptyIcon?: React.ReactNode;
  emptyAction?: React.ReactNode;
  isLoading?: boolean;
  /** Wraps each row, e.g. in a RowContextMenu; see DataTable. */
  wrapRow?: (item: ResourceItem<T>, rowElement: React.ReactElement) => React.ReactNode;
}

export function ResourceBrowser<T = any>({
  items,
  currentPath,
  onNavigate,
  onFileClick,
  columns,
  selectionMode = 'none',
  selectedIds = [],
  onSelectionChange,
  actions,
  emptyMessage = 'No items found.',
  emptyTitle = 'Empty',
  folderEmptyMessage = 'This folder is empty.',
  emptyIcon,
  emptyAction,
  isLoading = false,
  wrapRow,
}: ResourceBrowserProps<T>) {
  const breadcrumbParts = React.useMemo(() => {
    return currentPath.split('/').filter(Boolean);
  }, [currentPath]);

  const displayItems = React.useMemo(() => {
    if (!currentPath) return items;

    const parentPath = breadcrumbParts.slice(0, -1).join('/');
    const upItem: ResourceItem<T> = {
      id: '..',
      name: '..',
      type: 'folder',
      path: parentPath,
      raw: null as any,
    };

    return [upItem, ...items];
  }, [currentPath, items, breadcrumbParts]);

  const handleRowClick = (item: ResourceItem<T>) => {
    if (item.type === 'folder') {
      onNavigate(item.path);
    } else if ((selectionMode === 'single' || selectionMode === 'multiple') && onSelectionChange) {
      if (selectionMode === 'single') {
        onSelectionChange([item.id]);
      } else {
        const newSelection = selectedIds.includes(item.id)
          ? selectedIds.filter((id) => id !== item.id)
          : [...selectedIds, item.id];
        onSelectionChange(newSelection);
      }
    } else if (onFileClick) {
      onFileClick(item);
    }
  };

  const browserColumns = React.useMemo(() => {
    const cols: Column<ResourceItem<T>>[] = [];

    if (selectionMode === 'multiple') {
      cols.push({
        id: 'select',
        header: '',
        accessor: (item) => {
          if (item.type === 'folder') return null;
          return (
            <div className="flex items-center justify-center" onClick={(e) => e.stopPropagation()}>
              <Checkbox
                checked={selectedIds.includes(item.id)}
                onCheckedChange={(checked) => {
                  if (!onSelectionChange) return;
                  const newSelection = checked
                    ? [...selectedIds, item.id]
                    : selectedIds.filter((id) => id !== item.id);
                  onSelectionChange(newSelection);
                }}
                aria-label={`Select ${item.name}`}
              />
            </div>
          );
        },
        className: 'w-[40px]',
        sortable: false,
        filterable: false,
      });
    } else if (selectionMode === 'single') {
      cols.push({
        id: 'select',
        header: '',
        accessor: (item) => {
          if (item.type === 'folder') return null;
          return (
            <div className="flex items-center justify-center" onClick={(e) => e.stopPropagation()}>
              <Checkbox
                checked={selectedIds.includes(item.id)}
                onCheckedChange={(checked) => {
                  if (!onSelectionChange) return;
                  onSelectionChange(checked ? [item.id] : []);
                }}
                aria-label={`Select ${item.name}`}
              />
            </div>
          );
        },
        className: 'w-[40px]',
        sortable: false,
        filterable: false,
      });
    }

    // Name column with icon
    cols.push({
      id: 'name',
      header: 'Name',
      accessor: (item) => (
        <div className="flex items-center gap-2">
          {item.id === '..' ? (
            <CornerLeftUp className="h-4 w-4 text-muted-foreground" />
          ) : item.type === 'folder' ? (
            <Folder className="h-4 w-4 text-primary fill-primary/20" />
          ) : (
            <FileKindIcon name={item.name} />
          )}
          <span className="font-medium text-foreground">{item.name}</span>
        </div>
      ),
      sortValue: (item) =>
        item.id === '..' ? '-1' : `${item.type === 'folder' ? '0' : '1'}_${item.name}`,
      // The search box asks the server; a filter per column would only see
      // the loaded rows.
      filterable: false,
    });

    cols.push(...columns.map((column) => ({ ...column, filterable: false })));

    return cols;
  }, [columns, selectionMode, selectedIds, onSelectionChange]);

  const bulk = selectionMode === 'bulk' && onSelectionChange !== undefined;
  const selectedSet = React.useMemo(() => new Set(selectedIds), [selectedIds]);

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-4 flex-wrap bg-muted/30 p-2 rounded-lg border">
        <div className="flex items-center gap-1 text-sm overflow-x-auto">
          <Button
            variant="ghost"
            size="sm"
            className="h-8 px-2 text-muted-foreground hover:text-foreground"
            onClick={() => onNavigate('')}
          >
            Root
          </Button>
          {breadcrumbParts.map((part, idx) => {
            const crumbPath = breadcrumbParts.slice(0, idx + 1).join('/');
            const isLast = idx === breadcrumbParts.length - 1;
            return (
              <React.Fragment key={crumbPath}>
                <ChevronRight className="h-4 w-4 text-muted-foreground shrink-0" />
                <Button
                  variant={isLast ? 'secondary' : 'ghost'}
                  size="sm"
                  className={`h-8 px-2 ${isLast ? 'font-medium' : 'text-muted-foreground hover:text-foreground'}`}
                  onClick={() => onNavigate(crumbPath)}
                >
                  {part}
                </Button>
              </React.Fragment>
            );
          })}
        </div>
        {actions && <div className="flex items-center gap-2">{actions}</div>}
      </div>

      {isLoading ? (
        <div
          className="flex items-center justify-center h-64 border rounded-lg bg-card"
          role="status"
          aria-live="polite"
        >
          <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary"></div>
          <span className="sr-only">Loading...</span>
        </div>
      ) : displayItems.length === 0 && currentPath === '' ? (
        <div className="border rounded-lg bg-card">
          <EmptyState
            title={emptyTitle}
            description={emptyMessage}
            icon={emptyIcon}
            action={emptyAction}
          />
        </div>
      ) : (
        <div className="border rounded-lg bg-card overflow-hidden">
          <DataTable
            columns={browserColumns}
            data={displayItems}
            keyAccessor="id"
            onRowClick={handleRowClick}
            selectedRowIds={bulk ? selectedSet : undefined}
            onSelectedRowIdsChange={bulk ? (next) => onSelectionChange([...next]) : undefined}
            isRowSelectable={(item) => item.type === 'file'}
            unselectableRows="hidden"
            getSelectionLabel={(item) => item.name}
            selectAllLabel="Select all files shown"
            wrapRow={wrapRow}
            // Every loaded row shows; the caller counts them and loads more.
            paged={false}
            emptyMessage={currentPath ? folderEmptyMessage : emptyMessage}
            getRowClassName={(item) =>
              item.type === 'folder' ? 'cursor-pointer hover:bg-muted/50' : ''
            }
          />
          {/* In a folder the ".." row keeps the table from being empty. */}
          {currentPath && items.length === 0 && (
            <p className="border-t px-4 py-6 text-center text-sm text-muted-foreground">
              {folderEmptyMessage}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
