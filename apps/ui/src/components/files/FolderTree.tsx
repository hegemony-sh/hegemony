// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FolderTree - the folders of a file repository as a tree.
 *
 * Folders only: a click opens the folder (or, in the Move dialog, picks it),
 * and each folder shows how many files sit directly in it. The branch that
 * holds the current folder opens by itself; the chevrons open and close the
 * others.
 *
 * With `drop`, every folder (the root too) takes files dragged from the
 * list, as FileTree (flow attachments) takes its own nodes: native drag and
 * drop, the same highlight. FileTree lists files too and toggles a folder on
 * click, so it does not fit a browser where the table lists the files.
 */

import { useEffect, useMemo, useState } from 'react';
import { ChevronDown, ChevronRight, Folder, FolderOpen, HardDrive } from 'lucide-react';

import { cn } from '@/lib/utils';

export interface FolderTreeEntry {
  path: string;
  /** Files directly in this folder. */
  file_count: number;
}

/** Files dragged onto a folder; see FolderTree's `drop`. */
export interface FolderTreeDrop {
  /**
   * What a drop of this drag on *path* does: "move" (files of the list),
   * "copy" (files from the computer, uploaded), or false when it may not drop.
   */
  canDrop: (path: string, event: React.DragEvent) => 'move' | 'copy' | false;
  onDrop: (path: string, event: React.DragEvent) => void;
}

export interface FolderTreeProps {
  /** Every folder, ancestors included, e.g. the folder summary. */
  folders: FolderTreeEntry[];
  /** The folder shown or picked ('' for the root). */
  currentPath: string;
  onNavigate: (path: string) => void;
  /** Accessible name of the tree, e.g. "Folders". */
  label: string;
  rootLabel?: string;
  className?: string;
  /** Lets each folder take files dragged onto it. */
  drop?: FolderTreeDrop;
}

interface FolderNode {
  path: string;
  name: string;
  fileCount: number;
  children: FolderNode[];
}

function buildTree(folders: FolderTreeEntry[]): FolderNode[] {
  const nodes = new Map<string, FolderNode>();
  const roots: FolderNode[] = [];
  const counts = new Map(folders.map((folder) => [folder.path, folder.file_count]));
  const node = (path: string): FolderNode => {
    let found = nodes.get(path);
    if (found) return found;
    found = {
      path,
      name: path.split('/').pop() || path,
      fileCount: counts.get(path) ?? 0,
      children: [],
    };
    nodes.set(path, found);
    const slash = path.lastIndexOf('/');
    if (slash < 0) {
      roots.push(found);
    } else {
      node(path.slice(0, slash)).children.push(found);
    }
    return found;
  };
  for (const folder of folders) if (folder.path) node(folder.path);
  const sort = (list: FolderNode[]) => {
    list.sort((a, b) => a.name.localeCompare(b.name));
    for (const child of list) sort(child.children);
  };
  sort(roots);
  return roots;
}

/** "a/b/c" -> ["a", "a/b"]: the folders that must be open to show it. */
function ancestorsOf(path: string): string[] {
  const parts = path.split('/').filter(Boolean);
  return parts.slice(0, -1).map((_, index) => parts.slice(0, index + 1).join('/'));
}

export function FolderTree({
  folders,
  currentPath,
  onNavigate,
  label,
  rootLabel = 'Root',
  className,
  drop,
}: FolderTreeProps) {
  const tree = useMemo(() => buildTree(folders), [folders]);
  const [dropTargetPath, setDropTargetPath] = useState<string | null>(null);

  const dropProps = (path: string): React.HTMLAttributes<HTMLElement> | undefined =>
    drop && {
      onDragOver: (event) => {
        const effect = drop.canDrop(path, event);
        if (!effect) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = effect;
        setDropTargetPath(path);
      },
      onDragLeave: () => setDropTargetPath((current) => (current === path ? null : current)),
      onDrop: (event) => {
        setDropTargetPath(null);
        if (!drop.canDrop(path, event)) return;
        event.preventDefault();
        drop.onDrop(path, event);
      },
    };
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set(ancestorsOf(currentPath)));

  // Opening a deep folder elsewhere (breadcrumb, search result) shows it here.
  useEffect(() => {
    const needed = ancestorsOf(currentPath);
    setExpanded((previous) =>
      needed.every((path) => previous.has(path)) ? previous : new Set([...previous, ...needed]),
    );
  }, [currentPath]);

  const toggle = (path: string) =>
    setExpanded((previous) => {
      const next = new Set(previous);
      if (next.has(path)) next.delete(path);
      else next.add(path);
      return next;
    });

  const renderNodes = (nodes: FolderNode[]) => (
    <ul className="space-y-0.5 pl-4">
      {nodes.map((folder) => {
        const open = expanded.has(folder.path);
        const current = folder.path === currentPath;
        const hasChildren = folder.children.length > 0;
        return (
          <li key={folder.path}>
            <div className="flex items-center">
              {hasChildren ? (
                <button
                  type="button"
                  className="flex size-5 shrink-0 items-center justify-center rounded-sm text-muted-foreground hover:bg-muted hover:text-foreground"
                  aria-expanded={open}
                  aria-label={`${open ? 'Collapse' : 'Expand'} ${folder.name}`}
                  onClick={() => toggle(folder.path)}
                >
                  {open ? (
                    <ChevronDown className="size-3.5" />
                  ) : (
                    <ChevronRight className="size-3.5" />
                  )}
                </button>
              ) : (
                <span className="size-5 shrink-0" aria-hidden="true" />
              )}
              <FolderButton
                name={folder.name}
                fileCount={folder.fileCount}
                current={current}
                dropTarget={dropTargetPath === folder.path}
                dropProps={dropProps(folder.path)}
                icon={
                  current || open ? (
                    <FolderOpen className="size-4 shrink-0 text-primary" />
                  ) : (
                    <Folder className="size-4 shrink-0 text-muted-foreground" />
                  )
                }
                onClick={() => {
                  // Opening a folder also unfolds it; clicking the open folder
                  // again folds it.
                  if (hasChildren && (current || !open)) toggle(folder.path);
                  onNavigate(folder.path);
                }}
              />
            </div>
            {hasChildren && open && renderNodes(folder.children)}
          </li>
        );
      })}
    </ul>
  );

  return (
    <nav aria-label={label} className={cn('text-sm', className)}>
      <FolderButton
        name={rootLabel}
        current={currentPath === ''}
        dropTarget={dropTargetPath === ''}
        dropProps={dropProps('')}
        icon={<HardDrive className="size-4 shrink-0 text-muted-foreground" />}
        onClick={() => onNavigate('')}
      />
      {tree.length > 0 && <div className="-ml-3">{renderNodes(tree)}</div>}
    </nav>
  );
}

function FolderButton({
  name,
  fileCount,
  current,
  dropTarget = false,
  dropProps,
  icon,
  onClick,
}: {
  name: string;
  fileCount?: number;
  current: boolean;
  dropTarget?: boolean;
  dropProps?: React.HTMLAttributes<HTMLElement>;
  icon: React.ReactNode;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      aria-current={current ? 'true' : undefined}
      {...dropProps}
      className={cn(
        'flex min-w-0 flex-1 items-center gap-2 rounded-sm border border-transparent px-1.5 py-1 text-left',
        current ? 'bg-muted font-medium text-foreground' : 'text-foreground hover:bg-muted/60',
        dropTarget && 'border-primary bg-primary/10 text-foreground',
      )}
      onClick={onClick}
    >
      {icon}
      <span className="truncate">{name}</span>
      {fileCount !== undefined && fileCount > 0 && (
        <span
          className="ml-auto shrink-0 text-xs tabular-nums text-muted-foreground"
          aria-label={`${fileCount} ${fileCount === 1 ? 'file' : 'files'}`}
        >
          {fileCount}
        </span>
      )}
    </button>
  );
}
