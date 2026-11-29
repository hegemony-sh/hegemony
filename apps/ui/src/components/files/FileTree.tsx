// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FileTree — Renders a hierarchical file/folder tree with expand/collapse.
 *
 * Uses shadcn Collapsible for folders and Button rows for files.
 */
import { useState, useCallback, useMemo, useRef, useEffect } from 'react';
import {
  ChevronRight,
  ChevronDown,
  Folder,
  File,
  Trash2,
  Download,
  Copy,
  Check,
} from 'lucide-react';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { TREE_MOVE_MIME, type FileTreeNode } from './attachmentTree';

interface FileTreeProps {
  tree: FileTreeNode[];
  selectedPath: string | null;
  onOpenFile: (attachmentId: string, path: string) => void;
  onDelete?: (attachmentId: string, filename: string) => void;
  onDeleteFolder?: (folderPath: string, fileCount: number) => void;
  onDownloadFile?: (attachmentId: string, filename: string) => void;
  onMove?: (
    sourcePath: string,
    sourceType: 'file' | 'folder',
    destinationFolderPath: string | null,
  ) => void;
  getCopyPath?: (node: FileTreeNode) => string | null | undefined;
  virtualRootPaths?: string[];
  readOnly?: boolean;
}

interface DragNode {
  path: string;
  type: 'file' | 'folder';
}

export function FileTree({
  tree,
  selectedPath,
  onOpenFile,
  onDelete,
  onDeleteFolder,
  onDownloadFile,
  onMove,
  getCopyPath,
  virtualRootPaths,
  readOnly,
}: FileTreeProps) {
  const [draggingNode, setDraggingNode] = useState<DragNode | null>(null);
  const [dropTargetPath, setDropTargetPath] = useState<string | null>(null);
  const draggingNodeRef = useRef<DragNode | null>(null);
  const virtualRootPathSet = useMemo(() => new Set(virtualRootPaths ?? []), [virtualRootPaths]);

  const handleDragStart = useCallback(
    (event: React.DragEvent, path: string, type: 'file' | 'folder') => {
      const payload: DragNode = { path, type };
      setDraggingNode(payload);
      draggingNodeRef.current = payload;
      event.dataTransfer.effectAllowed = 'move';
      event.dataTransfer.setData('application/json', JSON.stringify(payload));
      event.dataTransfer.setData('text/plain', path);
      event.dataTransfer.setData(TREE_MOVE_MIME, '1');
    },
    [],
  );

  const handleDragEnd = useCallback(() => {
    setDraggingNode(null);
    draggingNodeRef.current = null;
    setDropTargetPath(null);
  }, []);

  const handleDrop = useCallback(
    (event: React.DragEvent, destinationFolderPath: string | null) => {
      event.preventDefault();
      event.stopPropagation();

      const payloadRaw = event.dataTransfer.getData('application/json');

      try {
        let payload: DragNode | null = null;
        if (payloadRaw) {
          payload = JSON.parse(payloadRaw) as DragNode;
        } else if (draggingNodeRef.current) {
          payload = draggingNodeRef.current;
        }
        if (!payload) return;
        onMove?.(payload.path, payload.type, destinationFolderPath);
      } catch {
        // Ignore malformed payloads
      } finally {
        setDraggingNode(null);
        draggingNodeRef.current = null;
        setDropTargetPath(null);
      }
    },
    [onMove],
  );

  const canMove = !readOnly && !!onMove;
  const showMoveToRoot = canMove && virtualRootPathSet.size === 0;

  const handleCopyPath = useCallback(async (path: string) => {
    const text = path.trim();
    if (!text) {
      return false;
    }

    const fallbackCopy = () => {
      const textarea = document.createElement('textarea');
      textarea.value = text;
      textarea.setAttribute('readonly', 'true');
      textarea.style.position = 'fixed';
      textarea.style.opacity = '0';
      textarea.style.pointerEvents = 'none';
      document.body.appendChild(textarea);
      textarea.focus();
      textarea.select();

      try {
        return document.execCommand('copy');
      } finally {
        document.body.removeChild(textarea);
      }
    };

    let copied = false;

    if (window.isSecureContext && navigator.clipboard) {
      try {
        await navigator.clipboard.writeText(text);
        copied = true;
      } catch {
        copied = fallbackCopy();
      }
    } else {
      copied = fallbackCopy();
    }

    if (!copied) {
      toast.error('Failed to copy path');
      return false;
    }

    return true;
  }, []);

  return (
    <div
      className="text-sm"
      role="region"
      aria-label="File tree with drag and drop support"
      onDragOver={(event) => {
        if (!draggingNode || !showMoveToRoot) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = 'move';
        setDropTargetPath('__root__');
      }}
      onDragLeave={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
          setDropTargetPath(null);
        }
      }}
      onDrop={(event) => {
        if (!draggingNode || !showMoveToRoot) return;
        handleDrop(event, null);
      }}
    >
      {showMoveToRoot && (
        <div
          role="button"
          tabIndex={0}
          aria-label="Move selected item to root folder"
          className={`mb-1 rounded-sm border px-2 py-1 text-xs text-muted-foreground ${
            dropTargetPath === '__root__'
              ? 'border-primary bg-primary/10 text-foreground'
              : 'border-border'
          }`}
          onDragOver={(event) => {
            if (!draggingNode) return;
            event.preventDefault();
            event.dataTransfer.dropEffect = 'move';
            setDropTargetPath('__root__');
          }}
          onDragLeave={() => setDropTargetPath(null)}
          onDrop={(event) => handleDrop(event, null)}
          onKeyDown={(event) => {
            if (event.key === 'Enter' || event.key === ' ') {
              event.preventDefault();
              const source =
                draggingNodeRef.current ??
                (selectedPath ? { path: selectedPath, type: 'file' as const } : null);
              if (source) {
                onMove?.(source.path, source.type, null);
              }
            }
          }}
        >
          Move to root
        </div>
      )}
      {tree.map((node) => (
        <TreeNode
          key={node.path}
          node={node}
          depth={0}
          selectedPath={selectedPath}
          onOpenFile={onOpenFile}
          onDelete={onDelete}
          onDeleteFolder={onDeleteFolder}
          onDownloadFile={onDownloadFile}
          onMove={onMove}
          getCopyPath={getCopyPath}
          virtualRootPathSet={virtualRootPathSet}
          readOnly={readOnly}
          draggingNode={draggingNode}
          dropTargetPath={dropTargetPath}
          setDropTargetPath={setDropTargetPath}
          onCopyPath={handleCopyPath}
          onDragStart={handleDragStart}
          onDragEnd={handleDragEnd}
          onDrop={handleDrop}
        />
      ))}
    </div>
  );
}

function TreeNode({
  node,
  depth,
  selectedPath,
  onOpenFile,
  onDelete,
  onDeleteFolder,
  onDownloadFile,
  onMove,
  getCopyPath,
  virtualRootPathSet,
  readOnly,
  draggingNode,
  dropTargetPath,
  setDropTargetPath,
  onCopyPath,
  onDragStart,
  onDragEnd,
  onDrop,
}: {
  node: FileTreeNode;
  depth: number;
  selectedPath: string | null;
  onOpenFile: (attachmentId: string, path: string) => void;
  onDelete?: (attachmentId: string, filename: string) => void;
  onDeleteFolder?: (folderPath: string, fileCount: number) => void;
  onDownloadFile?: (attachmentId: string, filename: string) => void;
  onMove?: (
    sourcePath: string,
    sourceType: 'file' | 'folder',
    destinationFolderPath: string | null,
  ) => void;
  getCopyPath?: (node: FileTreeNode) => string | null | undefined;
  virtualRootPathSet: Set<string>;
  readOnly?: boolean;
  draggingNode: DragNode | null;
  dropTargetPath: string | null;
  setDropTargetPath: (path: string | null) => void;
  onCopyPath: (path: string) => Promise<boolean>;
  onDragStart: (event: React.DragEvent, path: string, type: 'file' | 'folder') => void;
  onDragEnd: () => void;
  onDrop: (event: React.DragEvent, destinationFolderPath: string | null) => void;
}) {
  const [open, setOpen] = useState(depth < 2);
  const isSelected = selectedPath === node.path;
  const paddingLeft = depth * 16 + 4;
  const canMove = !!onMove && !readOnly;
  const isVirtualRoot = virtualRootPathSet.has(node.path);
  const canDragNode = canMove && !isVirtualRoot;
  const fileCount = countFiles(node);
  const copyPath = getCopyPath?.(node)?.trim() || null;

  const handleDelete = useCallback(
    (e: React.MouseEvent) => {
      e.stopPropagation();
      if (node.attachmentId) onDelete?.(node.attachmentId, node.path);
    },
    [node.attachmentId, node.path, onDelete],
  );

  const handleDeleteFolder = useCallback(
    (e: React.MouseEvent) => {
      e.stopPropagation();
      onDeleteFolder?.(node.path, fileCount);
    },
    [fileCount, node.path, onDeleteFolder],
  );

  const handleDownload = useCallback(
    (e: React.MouseEvent) => {
      e.stopPropagation();
      if (node.attachmentId) onDownloadFile?.(node.attachmentId, node.path);
    },
    [node.attachmentId, node.path, onDownloadFile],
  );

  if (node.type === 'folder') {
    return (
      <Collapsible open={open} onOpenChange={setOpen}>
        <div className="group flex items-center">
          <div className="flex min-w-0 items-center">
            <CollapsibleTrigger asChild>
              <button
                type="button"
                className={`flex min-w-0 items-center gap-1 rounded-sm px-1 py-0.5 text-left ${
                  dropTargetPath === node.path
                    ? 'bg-primary/10 ring-1 ring-primary'
                    : 'hover:bg-accent'
                } ${isVirtualRoot ? 'font-mono text-foreground' : ''}`}
                style={{ paddingLeft }}
                draggable={canDragNode}
                onDragStart={(event) => {
                  if (!canDragNode) return;
                  onDragStart(event, node.path, 'folder');
                }}
                onDragEnd={onDragEnd}
                onDragOver={(event) => {
                  if (!draggingNode) return;
                  event.preventDefault();
                  event.stopPropagation();
                  event.dataTransfer.dropEffect = 'move';
                  setDropTargetPath(node.path);
                }}
                onDragLeave={(event) => {
                  event.stopPropagation();
                  setDropTargetPath(null);
                }}
                onDrop={(event) => onDrop(event, isVirtualRoot ? null : node.path)}
              >
                {open ? (
                  <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                )}
                <Folder className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                <span className="truncate">{node.name}</span>
              </button>
            </CollapsibleTrigger>
            {copyPath && <CopyPathButton path={copyPath} onCopy={onCopyPath} />}
          </div>
          {!readOnly && onDeleteFolder && fileCount > 0 && !isVirtualRoot ? (
            <div className="ml-auto mr-1 flex items-center gap-0.5 shrink-0">
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="h-5 w-5 opacity-0 group-hover:opacity-100 focus-visible:opacity-100"
                onClick={handleDeleteFolder}
                title={`Delete folder and ${fileCount} file${fileCount === 1 ? '' : 's'}`}
              >
                <Trash2 className="h-3 w-3 text-destructive" />
              </Button>
            </div>
          ) : null}
        </div>
        <CollapsibleContent>
          {node.children.map((child) => (
            <TreeNode
              key={child.path}
              node={child}
              depth={depth + 1}
              selectedPath={selectedPath}
              onOpenFile={onOpenFile}
              onDelete={onDelete}
              onDeleteFolder={onDeleteFolder}
              onDownloadFile={onDownloadFile}
              onMove={onMove}
              getCopyPath={getCopyPath}
              virtualRootPathSet={virtualRootPathSet}
              readOnly={readOnly}
              draggingNode={draggingNode}
              dropTargetPath={dropTargetPath}
              setDropTargetPath={setDropTargetPath}
              onCopyPath={onCopyPath}
              onDragStart={onDragStart}
              onDragEnd={onDragEnd}
              onDrop={onDrop}
            />
          ))}
        </CollapsibleContent>
      </Collapsible>
    );
  }

  // File node
  return (
    <div className="group flex items-center">
      <div className="flex min-w-0 items-center">
        <button
          type="button"
          className={`flex min-w-0 items-center gap-1 rounded-sm px-1 py-0.5 text-left ${
            isSelected ? 'bg-accent text-accent-foreground' : 'hover:bg-accent'
          }`}
          style={{ paddingLeft: paddingLeft + 18 }}
          onClick={() => node.attachmentId && onOpenFile(node.attachmentId, node.path)}
          draggable={canMove}
          onDragStart={(event) => onDragStart(event, node.path, 'file')}
          onDragEnd={onDragEnd}
        >
          <File className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
          <span className="truncate">{node.name}</span>
        </button>
        {copyPath && <CopyPathButton path={copyPath} onCopy={onCopyPath} />}
      </div>
      {node.attachmentId && (
        <div className="ml-auto mr-1 flex items-center gap-0.5 shrink-0">
          {node.attachmentId && onDownloadFile && (
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="h-5 w-5 opacity-0 group-hover:opacity-100 focus-visible:opacity-100"
              onClick={handleDownload}
              title="Download file"
            >
              <Download className="h-3 w-3" />
            </Button>
          )}
          {node.attachmentId && !readOnly && onDelete && (
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="h-5 w-5 opacity-0 group-hover:opacity-100 focus-visible:opacity-100"
              onClick={handleDelete}
              title="Delete file"
            >
              <Trash2 className="h-3 w-3 text-destructive" />
            </Button>
          )}
        </div>
      )}
    </div>
  );
}

function CopyPathButton({
  path,
  onCopy,
}: {
  path: string;
  onCopy: (path: string) => Promise<boolean>;
}) {
  const [copied, setCopied] = useState(false);
  const resetTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (resetTimerRef.current !== null) {
        window.clearTimeout(resetTimerRef.current);
      }
    };
  }, []);

  const handleCopy = useCallback(
    async (event: React.MouseEvent) => {
      event.stopPropagation();

      const didCopy = await onCopy(path);
      if (!didCopy) {
        return;
      }

      if (resetTimerRef.current !== null) {
        window.clearTimeout(resetTimerRef.current);
      }

      setCopied(true);
      resetTimerRef.current = window.setTimeout(() => {
        setCopied(false);
        resetTimerRef.current = null;
      }, 2000);
    },
    [onCopy, path],
  );

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className={
            copied
              ? 'h-5 w-5 opacity-100'
              : 'h-5 w-5 opacity-0 group-hover:opacity-100 focus-visible:opacity-100'
          }
          onClick={(event) => {
            void handleCopy(event);
          }}
          aria-label={`${copied ? 'Copied' : 'Copy'} path ${path}`}
          title={`${copied ? 'Copied' : 'Copy'} path`}
        >
          {copied ? <Check className="h-3 w-3 text-primary" /> : <Copy className="h-3 w-3" />}
        </Button>
      </TooltipTrigger>
      <TooltipContent side="left" className="max-w-sm break-all font-mono text-xs">
        {copied ? `Copied ${path}` : path}
      </TooltipContent>
    </Tooltip>
  );
}

function countFiles(node: FileTreeNode): number {
  if (node.type === 'file') return 1;
  return node.children.reduce((total, child) => total + countFiles(child), 0);
}
