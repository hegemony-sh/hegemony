// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * File references: a stored file named by its repository's name and its path
 * inside that repository (`folder/filename`, no leading slash), rather than by
 * id. The `files.repository_file` form field submits them and the download
 * steps' `file` setting takes them. Extra keys (the resolved value adds
 * `folder` and `filename`) are kept when read and ignored here.
 */

import type { StoredFileSummary } from '@/api/contract';

export interface FileRef {
  repository: string;
  path: string;
}

/** The most files a field taking several files accepts (the server's MAX_FILES). */
export const MAX_FILE_REFS = 100;

/**
 * A folder path without surrounding whitespace and without leading, trailing
 * or doubled slashes (` /firmware/iosxe/ ` reads as `firmware/iosxe`, as the
 * server reads a field's folder restriction).
 */
export function normalizeFolderPath(folder: string | null | undefined): string {
  return (folder ?? '').trim().split('/').filter(Boolean).join('/');
}

/** True for an object carrying a non-empty `repository` and `path`. */
export function isFileRef(value: unknown): value is FileRef {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) return false;
  const { repository, path } = value as Record<string, unknown>;
  return (
    typeof repository === 'string' &&
    repository.trim() !== '' &&
    typeof path === 'string' &&
    path.trim() !== ''
  );
}

/** The ref of a stored file in the repository named *repositoryName*. */
export function fileRefFromStoredFile(file: StoredFileSummary, repositoryName: string): FileRef {
  const folder = normalizeFolderPath(file.folder_path);
  return {
    repository: repositoryName,
    path: folder ? `${folder}/${file.filename}` : file.filename,
  };
}

/** The folder part of a ref's path ('' for a file in the repository root). */
export function fileRefFolder(ref: FileRef): string {
  const path = normalizeFolderPath(ref.path);
  const slash = path.lastIndexOf('/');
  return slash < 0 ? '' : path.slice(0, slash);
}

/** `repository: path`, how a ref is shown to people. */
export function formatFileRef(ref: FileRef): string {
  return `${ref.repository}: ${ref.path}`;
}

/** Stable identity of a ref, for React keys and de-duplication. */
export function fileRefKey(ref: FileRef): string {
  return JSON.stringify([ref.repository, ref.path]);
}

/**
 * *value* parsed when it is a ref or a list of refs written as JSON text (the
 * server accepts that form too); any other value as it is. A template
 * (`{{ … }}`) is never parsed.
 */
function parseFileRefText(value: unknown): unknown {
  if (typeof value !== 'string' || value.includes('{{')) return value;
  const text = value.trim();
  if (!text.startsWith('{') && !text.startsWith('[')) return value;
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return value;
  }
}

/**
 * Every ref in *value*: a single ref, a list of refs, either written as JSON
 * text, or anything else (none).
 */
export function readFileRefs(value: unknown): FileRef[] {
  const parsed = parseFileRefText(value);
  const items = Array.isArray(parsed) ? parsed : [parsed];
  return items.filter(isFileRef).map((ref) => ({ repository: ref.repository, path: ref.path }));
}

/**
 * The value to store for *refs*: a list when *multiple*, otherwise the first
 * ref alone; `undefined` when there is none.
 */
export function fileRefValue(
  refs: readonly FileRef[],
  multiple: boolean,
): FileRef | FileRef[] | undefined {
  if (refs.length === 0) return undefined;
  return multiple ? [...refs] : refs[0];
}

/**
 * Why *ref* falls outside a field's restriction, or null when it does not.
 * *folder* allows that folder and, unless *includeSubfolders* is false,
 * everything below it.
 */
export function fileRefRestrictionProblem(
  ref: FileRef,
  repository: string | null | undefined,
  folder: string | null | undefined,
  includeSubfolders = true,
): string | null {
  const wantedRepository = (repository ?? '').trim();
  if (wantedRepository && ref.repository !== wantedRepository) {
    return `${formatFileRef(ref)} is not in the ${wantedRepository} repository.`;
  }
  const wantedFolder = normalizeFolderPath(folder);
  // Without subfolders an empty folder means the repository root itself.
  if (wantedFolder || !includeSubfolders) {
    const fileFolder = fileRefFolder(ref);
    const inside =
      fileFolder === wantedFolder ||
      (includeSubfolders && fileFolder.startsWith(`${wantedFolder}/`));
    if (!inside) {
      if (!wantedFolder) return `${formatFileRef(ref)} is not in the repository root.`;
      return includeSubfolders
        ? `${formatFileRef(ref)} is not in the ${wantedFolder} folder.`
        : `${formatFileRef(ref)} is not directly in the ${wantedFolder} folder.`;
    }
  }
  return null;
}

/** The limits on which files a Repository file field accepts, as the form sees them. */
export interface FileFieldLimits {
  repository: string | null;
  folder: string | null;
  includeSubfolders: boolean;
  /** Why the value of the field the folder or repository comes from cannot be used. */
  problem: string | null;
}

function linkedText(values: Record<string, unknown>, fieldId: string): string | null | Error {
  let linked = values[fieldId];
  // A multi-select holding one value (or none) still names one folder.
  if (Array.isArray(linked)) {
    if (linked.length > 1) return new Error('must hold one value, not several');
    linked = linked[0];
  }
  if (linked == null || (typeof linked === 'string' && linked.trim() === '')) return null;
  if (typeof linked === 'object' || typeof linked === 'boolean') return new Error('must hold text');
  const text = String(linked).trim();
  return TEMPLATE.test(text) ? null : text;
}

/**
 * A file field's repository and folder limits with the parts other fields fill
 * in (`folder_from` / `repository_from`, set by a Filter options edge) taken
 * from *values*. Mirrors `RepositoryFileField.link_definition` on the server.
 */
export function fileFieldLimits(
  config: Record<string, unknown> | undefined,
  values: Record<string, unknown> = {},
): FileFieldLimits {
  const cfg = config ?? {};
  let repository = typeof cfg.repository === 'string' ? cfg.repository.trim() || null : null;
  let folder = typeof cfg.folder === 'string' ? normalizeFolderPath(cfg.folder) || null : null;
  let problem: string | null = null;
  if (typeof cfg.folder_from === 'string' && cfg.folder_from) {
    const sub = linkedText(values, cfg.folder_from);
    if (sub instanceof Error) {
      problem = `The folder comes from field '${cfg.folder_from}', which ${sub.message}.`;
    } else if (sub !== null) {
      const parts = sub.split('/').filter(Boolean);
      if (parts.some((part) => part === '.' || part === '..') || sub.includes('\\')) {
        problem = `The folder comes from field '${cfg.folder_from}', whose value is not a folder path.`;
      } else {
        folder = normalizeFolderPath(folder ? `${folder}/${sub}` : sub) || null;
      }
    }
  }
  if (typeof cfg.repository_from === 'string' && cfg.repository_from) {
    const linked = linkedText(values, cfg.repository_from);
    if (linked instanceof Error) {
      problem = `The repository comes from field '${cfg.repository_from}', which ${linked.message}.`;
    } else if (linked !== null) {
      repository = linked;
    }
  }
  return { repository, folder, includeSubfolders: cfg.include_subfolders !== false, problem };
}

// ── File names: extension and pattern checks (validation rules, conditions) ──

const TEMPLATE = /\{\{.*?\}\}|\{%.*?%\}/s;

/** The extensions *raw* lists, lowercase, without leading dots ("bin, .pkg"). */
export function parseExtensions(raw: unknown): string[] {
  if (raw == null) return [];
  const out: string[] = [];
  for (const part of String(raw).split(/[,;\s]+/)) {
    const ext = part.trim().replace(/^\.+/, '').toLowerCase();
    if (ext && !out.includes(ext)) out.push(ext);
  }
  return out;
}

/** Whether *filename* ends with one of *extensions* (any letter case). */
export function hasExtension(filename: string, extensions: readonly string[]): boolean {
  const lowered = filename.toLowerCase();
  return extensions.some((ext) => lowered.endsWith(`.${ext}`));
}

/** The file name of one picked file; null while a template names it. */
export function fileItemName(item: unknown): string | null {
  if (item === null || typeof item !== 'object' || Array.isArray(item)) return null;
  const { repository, path, file_id: fileId } = item as Record<string, unknown>;
  if (typeof path !== 'string') return null;
  // A file the API looked up has its stored name, braces and all.
  const lookedUp = typeof fileId === 'string';
  if (!lookedUp && TEMPLATE.test(path)) return null;
  if (!lookedUp && typeof repository === 'string' && TEMPLATE.test(repository)) return null;
  // The name comes from the path, which the file lookup uses, never from a
  // `filename` key a submitter could set.
  const trimmed = path.replace(/^\/+|\/+$/g, '');
  return trimmed.slice(trimmed.lastIndexOf('/') + 1) || null;
}

/**
 * The file names a condition's source value holds: each picked file's name, or
 * plain text read as a file name. Names with a template are left out. Mirrors
 * `_condition_file_names` in `apps/api/services/flow_interface/resolver.py`.
 */
export function conditionFileNames(raw: unknown): string[] {
  const items = Array.isArray(raw) ? raw : [raw];
  const names: string[] = [];
  for (const item of items) {
    let name: string | null;
    if (typeof item === 'string') {
      const text = item.trim();
      name = !text || TEMPLATE.test(text) ? null : text.slice(text.lastIndexOf('/') + 1);
    } else {
      name = fileItemName(item);
    }
    if (name) names.push(name);
  }
  return names;
}
