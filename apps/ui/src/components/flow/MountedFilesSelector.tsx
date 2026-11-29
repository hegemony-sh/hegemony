// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * MountedFilesSelector — Multi-select for step-level file attachment mounting.
 *
 * Fetches flow attachments and allows the user to select which files/folders
 * should be mounted in the container workspace for a specific step.
 *
 * Selection semantics:
 * - null/undefined = mount all files (default)
 * - [] = mount no files
 * - ["path/to/file"] = exact file match
 * - ["folder/"] = folder prefix match (recursive)
 */
import { useState, useEffect, useMemo, useCallback } from 'react';
import { FolderOpen, Files, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { listFlowAttachments } from '@/api/client';
import type { FlowAttachmentRead } from '@/api/contract';
import {
  buildAttachmentTree,
  matchesMountedFiles,
  type FileTreeNode,
} from '@/components/files/attachmentTree';

interface MountedFilesSelectorProps {
  flowId?: string;
  value: string[] | null | undefined;
  onChange: (next: string[] | null) => void;
  readOnly?: boolean;
}

export function MountedFilesSelector({
  flowId,
  value,
  onChange,
  readOnly,
}: MountedFilesSelectorProps) {
  const [attachments, setAttachments] = useState<FlowAttachmentRead[]>([]);
  const [loading, setLoading] = useState(false);
  const [fetchError, setFetchError] = useState<string | null>(null);

  const loadAttachments = useCallback(() => {
    if (!flowId) return;
    setLoading(true);
    setFetchError(null);
    listFlowAttachments(flowId)
      .then(setAttachments)
      .catch((err) => {
        console.error('Failed to load flow attachments', err);
        setFetchError(err instanceof Error ? err.message : 'Failed to load attachments');
        setAttachments([]);
      })
      .finally(() => setLoading(false));
  }, [flowId]);

  useEffect(() => {
    loadAttachments();
  }, [loadAttachments]);

  const tree = useMemo(() => buildAttachmentTree(attachments), [attachments]);
  const isAll = value === null || value === undefined;
  const isNone = Array.isArray(value) && value.length === 0;

  // Summary text
  const summaryText = isAll
    ? 'All files'
    : isNone
      ? 'No files'
      : `${value!.length} selector${value!.length !== 1 ? 's' : ''}`;

  const handleToggleFile = useCallback(
    (path: string, isFolder: boolean) => {
      const selector = isFolder ? `${path}/` : path;
      const current = value ?? [];
      const exists = current.includes(selector);
      if (exists) {
        const next = current.filter((s) => s !== selector);
        onChange(next.length === 0 ? [] : next);
      } else {
        onChange([...current, selector]);
      }
    },
    [value, onChange],
  );

  if (!flowId) {
    return (
      <p className="text-xs text-muted-foreground">
        Save the flow first to configure file mounting.
      </p>
    );
  }

  if (loading) {
    return <p className="text-xs text-muted-foreground">Loading files...</p>;
  }

  if (fetchError) {
    return (
      <div className="text-xs text-destructive space-y-1">
        <p>Failed to load files: {fetchError}</p>
        <button type="button" className="underline hover:no-underline" onClick={loadAttachments}>
          Retry
        </button>
      </div>
    );
  }

  if (attachments.length === 0) {
    return (
      <p className="text-xs text-muted-foreground">
        No files attached to this flow. Add files in the Files tab.
      </p>
    );
  }

  return (
    <div className="space-y-2">
      {/* Quick actions */}
      <div className="flex items-center gap-2">
        <Button
          type="button"
          variant={isAll ? 'default' : 'outline'}
          size="sm"
          className="h-6 text-xs"
          onClick={() => onChange(null)}
          disabled={readOnly}
        >
          <Files className="h-3 w-3 mr-1" />
          All
        </Button>
        <Button
          type="button"
          variant={isNone ? 'default' : 'outline'}
          size="sm"
          className="h-6 text-xs"
          onClick={() => onChange([])}
          disabled={readOnly}
        >
          <X className="h-3 w-3 mr-1" />
          None
        </Button>
        <span className="text-xs text-muted-foreground ml-auto">{summaryText}</span>
      </div>

      {/* File tree selection (only when custom) */}
      {!isAll && (
        <div className="border rounded-md p-2 max-h-48 overflow-y-auto text-xs space-y-0.5">
          {tree.map((node: FileTreeNode) => (
            <SelectorNode
              key={node.path}
              node={node}
              depth={0}
              selectors={value ?? []}
              onToggle={handleToggleFile}
              readOnly={readOnly}
            />
          ))}
        </div>
      )}
    </div>
  );
}

function SelectorNode({
  node,
  depth,
  selectors,
  onToggle,
  readOnly,
}: {
  node: FileTreeNode;
  depth: number;
  selectors: string[];
  onToggle: (path: string, isFolder: boolean) => void;
  readOnly?: boolean;
}) {
  const isFolder = node.type === 'folder';
  const selector = isFolder ? `${node.path}/` : node.path;
  const isChecked = selectors.includes(selector);
  // Also check if matched by a parent folder selector
  const isMatchedByParent =
    !isChecked && matchesMountedFiles(isFolder ? `${node.path}/` : node.path, selectors);

  return (
    <>
      <label
        htmlFor={`mount-${node.path}`}
        className="flex items-center gap-1.5 py-0.5 hover:bg-accent rounded-sm cursor-pointer"
        style={{ paddingLeft: depth * 12 + 4 }}
      >
        <Checkbox
          id={`mount-${node.path}`}
          checked={isChecked || isMatchedByParent}
          disabled={readOnly || isMatchedByParent}
          onCheckedChange={() => onToggle(node.path, isFolder)}
          className="h-3.5 w-3.5"
        />
        {isFolder ? <FolderOpen className="h-3 w-3 text-muted-foreground" /> : null}
        <span className={isMatchedByParent ? 'text-muted-foreground' : ''}>{node.name}</span>
      </label>
      {node.children.map((child: FileTreeNode) => (
        <SelectorNode
          key={child.path}
          node={child}
          depth={depth + 1}
          selectors={selectors}
          onToggle={onToggle}
          readOnly={readOnly}
        />
      ))}
    </>
  );
}
