// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 Bytes';
  const k = 1024;
  const sizes = ['Bytes', 'KB', 'MB', 'GB', 'TB'];
  let i = Math.floor(Math.log(bytes) / Math.log(k));
  i = Math.max(0, Math.min(i, sizes.length - 1));
  return parseFloat((bytes / Math.pow(k, i)).toFixed(2)) + ' ' + sizes[i];
}

export function parentFolderPath(path: string): string {
  const idx = path.lastIndexOf('/');
  return idx >= 0 ? path.slice(0, idx) : '';
}

export function joinFolderPath(parent: string, childName: string): string {
  const trimmedParent = parent.trim().replace(/^\/+|\/+$/g, '');
  const trimmedChild = childName.trim().replace(/^\/+|\/+$/g, '');
  if (!trimmedParent) return trimmedChild;
  if (!trimmedChild) return trimmedParent;
  return `${trimmedParent}/${trimmedChild}`;
}

export function listDirectChildFolders(allPaths: string[], currentPath: string): string[] {
  const children = new Set<string>();
  const prefix = currentPath ? `${currentPath}/` : '';

  for (const path of allPaths) {
    if (currentPath && !path.startsWith(prefix)) {
      continue;
    }

    const remainder = currentPath ? path.slice(prefix.length) : path;
    if (!remainder) {
      continue;
    }

    const nextSegment = remainder.split('/')[0];
    if (nextSegment) {
      children.add(joinFolderPath(currentPath, nextSegment));
    }
  }

  return Array.from(children).sort((a, b) => a.localeCompare(b));
}
