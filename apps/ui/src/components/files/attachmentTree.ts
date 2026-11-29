// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Utility to build a tree structure from flat attachment list.
 * Splits attachment filenames on "/" to create folder hierarchy.
 */
import type { FlowAttachmentRead } from '@/api/contract';

export const TREE_MOVE_MIME = 'application/x-hegemony-tree-move';
export const ATTACHMENTS_ROOT_DISPLAY_PATH = '/attachments';
export const ATTACHMENTS_ROOT_TREE_PATH = '\0__attachments_root__';

/** Node in the file tree (folder or file) */
export interface FileTreeNode {
  /** Segment name (e.g., "playbooks" or "main.yml") */
  name: string;
  /** Full path from root (e.g., "ansible/playbooks/main.yml") */
  path: string;
  type: 'file' | 'folder';
  children: FileTreeNode[];
  /** Attachment ID (files only) */
  attachmentId?: string;
  /** File size (files only) */
  sizeBytes?: number;
}

/**
 * Build a tree from a flat list of attachments.
 * Folders are inferred from path segments. Sorted: folders first, then files, alphabetical.
 */
export function buildAttachmentTree(attachments: FlowAttachmentRead[]): FileTreeNode[] {
  const root: FileTreeNode[] = [];

  for (const att of attachments) {
    const segments = att.filename.split('/');
    let current = root;
    let pathSoFar = '';

    for (let i = 0; i < segments.length; i++) {
      const seg = segments[i];
      pathSoFar = pathSoFar ? `${pathSoFar}/${seg}` : seg;
      const isFile = i === segments.length - 1;

      let existing = current.find((n) => n.name === seg && n.type === (isFile ? 'file' : 'folder'));
      if (!existing) {
        existing = {
          name: seg,
          path: pathSoFar,
          type: isFile ? 'file' : 'folder',
          children: [],
          ...(isFile && { attachmentId: att.id, sizeBytes: att.size_bytes }),
        };
        current.push(existing);
      }
      current = existing.children;
    }
  }

  sortTree(root);
  return root;
}

/**
 * Wrap a file tree under a visible synthetic root folder.
 *
 * This keeps the underlying attachment-relative paths intact while showing the
 * in-container mount root (for example `/attachments`) in the UI.
 */
export function wrapTreeWithSyntheticRoot(
  tree: FileTreeNode[],
  rootName: string,
  rootPath: string,
): FileTreeNode[] {
  if (tree.length === 0) return [];
  return [
    {
      name: rootName,
      path: rootPath,
      type: 'folder',
      children: tree,
    },
  ];
}

/** Build the attachment tree as mounted inside container steps under /attachments. */
export function buildAttachmentMountTree(attachments: FlowAttachmentRead[]): FileTreeNode[] {
  return wrapTreeWithSyntheticRoot(
    buildAttachmentTree(attachments),
    ATTACHMENTS_ROOT_DISPLAY_PATH,
    ATTACHMENTS_ROOT_TREE_PATH,
  );
}

/** Format an attachment-relative path as its in-container mount path. */
export function formatAttachmentMountPath(path: string): string {
  return `${ATTACHMENTS_ROOT_DISPLAY_PATH}/${path}`;
}

function sortTree(nodes: FileTreeNode[]): void {
  nodes.sort((a, b) => {
    if (a.type !== b.type) return a.type === 'folder' ? -1 : 1;
    return a.name.localeCompare(b.name);
  });
  for (const n of nodes) {
    if (n.children.length > 0) sortTree(n.children);
  }
}

/**
 * Check if a filename matches a mounted_files selector.
 * - selector ending with "/" → folder prefix match
 * - otherwise → exact match
 */
export function matchesMountedFiles(filename: string, selectors: string[]): boolean {
  for (const sel of selectors) {
    if (sel.endsWith('/')) {
      if (filename.startsWith(sel) || filename + '/' === sel) return true;
    } else {
      if (filename === sel) return true;
    }
  }
  return false;
}
