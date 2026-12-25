// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * FileFieldSettings - the Properties tab of a Repository file field.
 *
 * `FileSourceSettings` sets how many files and where they come from: the
 * repository (a list of the existing ones, so a typo cannot lock the field),
 * the folder (with the chosen repository's folders as suggestions) and whether
 * folders below it count. `FileDefaultSetting` sets the default: files picked
 * like the value itself, or a reference written with variables.
 */

import { useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';

import { listFileRepositories, listFileRepositoryFolders } from '../../api/client';
import type { FileRepository } from '../../api/contract';
import { Button } from '../../components/ui/button';
import { Input } from '../../components/ui/input';
import { Label } from '../../components/ui/label';
import { RepositoryFileRefPicker } from '../../components/flow/RepositoryFileRefPicker';
import { StringInputWithPicker } from '../../components/flow/StringInputWithPicker';
import {
  fileRefValue,
  formatFileRef,
  normalizeFolderPath,
  readFileRefs,
  type FileRef,
} from '../../lib/fileRefs';

const TEMPLATE = /\{\{.*?\}\}|\{%.*?%\}/s;

type Patch = Record<string, unknown>;

interface SettingsProps {
  data: Record<string, unknown>;
  config: Record<string, unknown>;
  update: (patch: Patch) => void;
  updateConfig: (patch: Patch) => void;
}

export function Setting({
  label,
  htmlFor,
  children,
}: {
  label: string;
  htmlFor?: string;
  children: ReactNode;
}) {
  return (
    <div className="space-y-1.5">
      <Label className="text-xs font-medium" htmlFor={htmlFor}>
        {label}
      </Label>
      {children}
    </div>
  );
}

export function Switch({
  label,
  description,
  checked,
  onToggle,
  disabled = false,
}: {
  label: string;
  description: ReactNode;
  checked: boolean;
  onToggle: () => void;
  disabled?: boolean;
}) {
  return (
    <div className="flex items-center justify-between gap-3 py-1">
      <div>
        <p className="text-sm font-medium text-foreground">{label}</p>
        <p className="text-xs text-muted-foreground">{description}</p>
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        aria-label={label}
        onClick={onToggle}
        disabled={disabled}
        className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors focus:outline-none disabled:cursor-not-allowed disabled:opacity-50 ${
          checked ? 'bg-primary' : 'bg-muted-foreground/30'
        }`}
      >
        <span
          className={`inline-block h-4 w-4 rounded-full bg-background shadow-sm transition-transform ${
            checked ? 'translate-x-6' : 'translate-x-1'
          }`}
        />
      </button>
    </div>
  );
}

/**
 * The repositories a field can name, one per name: the organization's own
 * wins over a shared one of the same name (as the server looks names up).
 */
function repositoriesByName(all: FileRepository[]): FileRepository[] {
  const byName = new Map<string, FileRepository>();
  for (const repo of [...all].sort((a, b) => Number(a.shared) - Number(b.shared))) {
    if (!byName.has(repo.name)) byName.set(repo.name, repo);
  }
  return [...byName.values()].sort((a, b) => a.name.localeCompare(b.name));
}

export function FileSourceSettings({ data, config, update, updateConfig }: SettingsProps) {
  const multiple = config.multiple === true;
  const repository = typeof config.repository === 'string' ? config.repository : '';
  const folder = typeof config.folder === 'string' ? config.folder : '';
  const [droppedNotice, setDroppedNotice] = useState<string | null>(null);

  const repositoriesQuery = useQuery({
    queryKey: ['file-repositories'],
    queryFn: listFileRepositories,
  });
  const repositories = repositoriesByName(repositoriesQuery.data ?? []);
  const chosen = repositories.find((r) => r.name === repository.trim());
  const repositoryMissing =
    repository.trim() !== '' && repositoriesQuery.isSuccess && chosen === undefined;

  const foldersQuery = useQuery({
    queryKey: ['file-repository-folders', chosen?.id],
    queryFn: () => listFileRepositoryFolders(chosen!.id),
    enabled: !!chosen,
  });
  const folderSuggestions = (foldersQuery.data ?? [])
    .map((f) => normalizeFolderPath(f.path))
    .filter(Boolean)
    .sort();

  const toggleMultiple = () => {
    const nextMultiple = !multiple;
    const defaults = readFileRefs(data.default_value);
    const kept = nextMultiple ? defaults : defaults.slice(0, 1);
    const dropped = defaults.slice(kept.length);
    // Say which default files a single-file field cannot keep, instead of
    // dropping them silently.
    setDroppedNotice(
      dropped.length > 0
        ? `A single-file field keeps one default file: ${formatFileRef(kept[0])}. Removed: ${dropped
            .map(formatFileRef)
            .join(', ')}.`
        : null,
    );
    const defaultHasTemplate = isTemplateDefault(data.default_value);
    update({
      default_value: defaultHasTemplate
        ? templateDefaultValue(firstTemplateRef(data.default_value), nextMultiple)
        : fileRefValue(kept, nextMultiple),
      config: { ...config, multiple: nextMultiple },
    });
  };

  return (
    <>
      <Switch
        label="Multiple files"
        description="Allow picking more than one file; the value is then a list."
        checked={multiple}
        onToggle={toggleMultiple}
      />
      {droppedNotice && (
        <p role="status" className="rounded-md bg-warning/10 px-3 py-2 text-xs text-warning">
          {droppedNotice}
        </p>
      )}

      <div className="space-y-3 rounded-md border border-border p-3">
        <div>
          <p className="text-sm font-semibold text-foreground">Where files come from</p>
          <p className="text-xs text-muted-foreground">
            These limit the file browser and are checked again when a run starts. A &quot;Filter
            options&quot; connection from another field can set the folder or repository from that
            field&apos;s value.
          </p>
        </div>

        <Setting label="Repository" htmlFor="file-field-repository">
          {repositoriesQuery.isError ? (
            <Input
              id="file-field-repository"
              className="h-8 text-sm"
              value={repository}
              onChange={(e) => updateConfig({ repository: e.target.value || undefined })}
              onBlur={(e) => {
                const trimmed = e.target.value.trim();
                if (trimmed !== e.target.value) updateConfig({ repository: trimmed || undefined });
              }}
              placeholder="Any repository"
            />
          ) : (
            <select
              id="file-field-repository"
              className="h-8 w-full rounded border border-border bg-background px-2 text-sm focus:outline-none focus:ring-1 focus:ring-ring"
              value={repository.trim()}
              disabled={repositoriesQuery.isLoading}
              onChange={(e) => updateConfig({ repository: e.target.value || undefined })}
            >
              <option value="">Any repository</option>
              {repositoryMissing && (
                <option value={repository.trim()}>{repository.trim()} (not found)</option>
              )}
              {repositories.map((repo) => (
                <option key={repo.id} value={repo.name}>
                  {repo.shared ? `${repo.name} (shared)` : repo.name}
                </option>
              ))}
            </select>
          )}
          {repositoryMissing ? (
            <p className="text-xs text-destructive" role="alert">
              No file repository is named &quot;{repository.trim()}&quot;, so the operator can pick
              no file. Choose one from the list.
            </p>
          ) : (
            <p className="text-xs text-muted-foreground">
              {repositoriesQuery.isError
                ? 'The repository list could not be loaded; type the repository name.'
                : 'Only files of this file repository.'}
            </p>
          )}
        </Setting>

        <Setting label="Folder" htmlFor="file-field-folder">
          <Input
            id="file-field-folder"
            className="h-8 text-sm font-mono"
            value={folder}
            list={folderSuggestions.length > 0 ? 'file-field-folders' : undefined}
            onChange={(e) => updateConfig({ folder: e.target.value || undefined })}
            // ` /firmware/iosxe/ ` is stored as `firmware/iosxe`, the folder the
            // picker and the server read it as.
            onBlur={(e) => {
              const normalized = normalizeFolderPath(e.target.value);
              if (normalized !== e.target.value) updateConfig({ folder: normalized || undefined });
            }}
            placeholder="Any folder"
          />
          {folderSuggestions.length > 0 && (
            <datalist id="file-field-folders">
              {folderSuggestions.map((path) => (
                <option key={path} value={path} />
              ))}
            </datalist>
          )}
          <p className="text-xs text-muted-foreground">
            {chosen
              ? `Type or pick one of the ${chosen.name} repository's folders, e.g. firmware/iosxe.`
              : 'Only files in this folder, e.g. firmware/iosxe. Choose a repository to get its folders as suggestions.'}
          </p>
        </Setting>

        <Switch
          label="Include subfolders"
          description={
            folder.trim()
              ? 'Files in folders below the folder can be picked too.'
              : 'When off and no folder is set, only files in the repository root can be picked.'
          }
          checked={config.include_subfolders !== false}
          onToggle={() =>
            updateConfig({
              // true is the default, so it is not stored.
              include_subfolders: config.include_subfolders === false ? undefined : false,
            })
          }
        />
      </div>
    </>
  );
}

/** Whether *value* names its file(s) with a template (`{{ vars.X }}`). */
function isTemplateDefault(value: unknown): boolean {
  const items = Array.isArray(value) ? value : [value];
  return items.some(
    (item) =>
      item !== null &&
      typeof item === 'object' &&
      Object.values(item as Record<string, unknown>).some(
        (v) => typeof v === 'string' && TEMPLATE.test(v),
      ),
  );
}

function firstTemplateRef(value: unknown): FileRef {
  const item = (Array.isArray(value) ? value[0] : value) as Record<string, unknown> | undefined;
  return {
    repository: typeof item?.repository === 'string' ? item.repository : '',
    path: typeof item?.path === 'string' ? item.path : '',
  };
}

function templateDefaultValue(ref: FileRef, multiple: boolean): FileRef | FileRef[] | undefined {
  if (!ref.repository && !ref.path) return undefined;
  return multiple ? [ref] : ref;
}

export function FileDefaultSetting({
  data,
  config,
  update,
  flowId,
}: Omit<SettingsProps, 'updateConfig'> & { flowId?: string }) {
  const multiple = config.multiple === true;
  const required = !!data.required;
  const [useVariables, setUseVariables] = useState(() => isTemplateDefault(data.default_value));
  const templateRef = firstTemplateRef(data.default_value);
  const setTemplateRef = (patch: Partial<FileRef>) =>
    update({
      default_value: templateDefaultValue({ ...templateRef, ...patch }, multiple),
      required: false,
    });

  return (
    <Setting label={multiple ? 'Default files' : 'Default file'}>
      {useVariables ? (
        <div className="space-y-2">
          <div className="space-y-1">
            <p className="text-[11px] text-muted-foreground">Repository</p>
            <StringInputWithPicker
              flowId={flowId}
              context="flow"
              value={templateRef.repository}
              onChange={(repository) => setTemplateRef({ repository })}
              placeholder="e.g. {{ vars.FW_REPO }}"
              disabled={required}
            />
          </div>
          <div className="space-y-1">
            <p className="text-[11px] text-muted-foreground">Path (folder and file name)</p>
            <StringInputWithPicker
              flowId={flowId}
              context="flow"
              value={templateRef.path}
              onChange={(path) => setTemplateRef({ path })}
              placeholder="e.g. iosxe/{{ vars.IOSXE_IMAGE }}"
              disabled={required}
            />
          </div>
        </div>
      ) : (
        <RepositoryFileRefPicker
          value={data.default_value}
          onChange={(next) => update({ default_value: next, required: false })}
          multiple={multiple}
          repository={(config.repository as string | undefined) ?? null}
          folder={(config.folder as string | undefined) ?? null}
          includeSubfolders={config.include_subfolders !== false}
          disabled={required}
        />
      )}
      <Button
        type="button"
        variant="link"
        size="sm"
        className="h-auto px-0 text-xs"
        disabled={required}
        onClick={() => {
          setUseVariables(!useVariables);
          update({ default_value: undefined });
        }}
      >
        {useVariables ? 'Pick a file instead' : 'Name the file with variables instead'}
      </Button>
      <p className="text-xs text-muted-foreground">
        {required
          ? 'Required fields cannot have a default value.'
          : useVariables
            ? 'Rendered when the run starts; the download step checks the file then. Validation rules do not check a file named this way.'
            : 'Used when the operator picks no file.'}
      </p>
    </Setting>
  );
}
