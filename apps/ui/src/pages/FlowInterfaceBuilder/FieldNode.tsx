// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Field node — matches the canonical editor mockup:
 *   [Icon  TypeLabel]
 *   FieldName (large)
 *   Options: val1 val2 val3   OR   source inventory.X
 *   [filter-badge]
 */

import { Handle, Position, useEdges, useNodes, type NodeProps } from '@xyflow/react';
import { MoreHorizontal } from 'lucide-react';

import { FIELD_TYPE_META } from './fieldTypeMeta';
import type { EdgeRelationUI } from './mapping';
import { NodeToolbar } from '../FlowGraphEditor/NodeToolbar';

/** "from <repository>: <folder>/" for a repository file field's restriction, '' for none. */
function describeFileRestriction(config: Record<string, unknown>): string {
  const text = (key: string) => {
    const value = config[key];
    return typeof value === 'string' ? value.trim() : '';
  };
  const repository = text('repository');
  const folder = text('folder').replace(/^\/+|\/+$/g, '');
  // Without its subfolders the folder is shown without the trailing slash.
  const place = config.include_subfolders === false ? `${folder} only` : `${folder}/`;
  if (repository && folder) return `from ${repository}: ${place}`;
  if (repository) return `from ${repository}`;
  if (folder) return `from folder ${place}`;
  return '';
}

export function FieldNode({ id, data, selected }: NodeProps) {
  const fieldType = (data?.field_type as string) || 'core.text';
  const label = (data?.label as string) || (data?.field_id as string) || 'Field';
  const isRequired = data?.required === true;
  const isDeviceField = fieldType === 'inventory.device';
  const deviceRole =
    (((data?.config as Record<string, unknown>) ?? {}).role as string) ||
    (data?.field_id as string) ||
    'role';
  const onDeleteFn = data?.onDelete as ((id: string) => void) | undefined;
  const onEditFn = data?.onEdit as ((id: string) => void) | undefined;
  const onDuplicateFn = data?.onDuplicate as ((id: string) => void) | undefined;
  const meta = FIELD_TYPE_META[fieldType] ?? {
    icon: MoreHorizontal,
    label: fieldType.split('.').pop(),
    color: 'text-muted-foreground',
  };
  const Icon = meta.icon;
  const config = (data?.config as Record<string, unknown>) ?? {};
  const optionSrc = config.option_source as
    | {
        kind?: string;
        filters?: Record<string, unknown>;
        static_options?: Array<{ label: string }>;
      }
    | undefined;
  const staticOpts = optionSrc?.static_options;
  const fileRestriction =
    fieldType === 'files.repository_file' ? describeFileRestriction(config) : '';
  // Only dynamic (inventory-backed) sources show a "source …" line; static
  // selects show their option badges instead.
  const dynamicKind =
    optionSrc?.kind && optionSrc.kind !== 'core.static' ? optionSrc.kind : undefined;

  // Derive filter badges from incoming options_filter edges — cascades are
  // authored as edges, so node config never carries the filters itself. A
  // blank relation value falls back to the source *field id* (mirroring the
  // compiler), never the internal React Flow node id.
  const edges = useEdges();
  const nodes = useNodes();
  const sourceFieldId = (nodeId: string): string => {
    const source = nodes.find((n) => n.id === nodeId);
    const sourceData = (source?.data ?? {}) as Record<string, unknown>;
    const sourceConfig = (sourceData.config as Record<string, unknown>) ?? {};
    return (sourceData.field_id as string) || (sourceConfig.role as string) || nodeId;
  };
  const filterKeys = edges
    .filter((e) => e.target === id)
    .flatMap((e) => ((e.data?.relations as EdgeRelationUI[]) ?? []).map((r) => ({ e, r })))
    .filter(({ r }) => r.semanticType === 'options_filter')
    .map(({ e, r }) =>
      typeof r.value === 'string' && r.value ? r.value : sourceFieldId(e.source),
    );
  // A file field's folder or repository can come from another field instead.
  const fileLinks =
    fieldType === 'files.repository_file'
      ? edges
          .filter((e) => e.target === id)
          .flatMap((e) => ((e.data?.relations as EdgeRelationUI[]) ?? []).map((r) => ({ e, r })))
          .filter(({ r }) => r.semanticType === 'options_filter')
          .map(
            ({ e, r }) =>
              `${r.value === 'repository' ? 'repository' : 'folder'} from ${sourceFieldId(e.source)}`,
          )
      : [];

  return (
    <div
      className={`rounded-lg border bg-card shadow-sm w-[200px] select-none ${
        selected ? 'border-primary ring-2 ring-primary/20' : 'border-border'
      }`}
    >
      {selected && (
        <NodeToolbar
          onEdit={onEditFn ? () => onEditFn(id) : undefined}
          onDuplicate={onDuplicateFn ? () => onDuplicateFn(id) : undefined}
          onDelete={onDeleteFn ? () => onDeleteFn(id) : undefined}
        />
      )}
      {/* Type header */}
      <div className="flex items-center gap-1.5 px-2.5 pt-2 pb-1">
        <Icon className={`h-3.5 w-3.5 shrink-0 ${meta.color}`} />
        <span className="text-[11px] text-muted-foreground">{meta.label}</span>
      </div>

      {/* Field name */}
      <div className="px-2.5 pb-1.5 flex items-start gap-1.5">
        <p className="min-w-0 flex-1 text-sm font-semibold text-foreground leading-tight">
          {label}
        </p>
        {isRequired && (
          <span
            className="shrink-0 text-lg font-bold leading-none text-destructive"
            aria-label="Required field"
            title="Required field"
          >
            *
          </span>
        )}
      </div>

      {/* Device target: show the target name it fills */}
      {isDeviceField && (
        <div className="px-2.5 pb-2 space-y-1">
          <span className="inline-flex items-center gap-1 rounded border border-info/30 bg-info/10 px-1.5 py-0.5 text-[10px] font-medium text-info">
            target: {deviceRole}
          </span>
          {filterKeys.map((fk, i) => (
            <span
              key={i}
              className="inline-block rounded border border-primary/30 bg-primary/10 px-1.5 py-0.5 text-[10px] text-primary"
            >
              filtered by {fk}
            </span>
          ))}
        </div>
      )}

      {/* Repository file: the repository / folder its files are limited to */}
      {(fileRestriction || fileLinks.length > 0) && (
        <div className="px-2.5 pb-2 space-y-1">
          {fileRestriction && (
            <p className="truncate text-[10px] text-muted-foreground" title={fileRestriction}>
              {fileRestriction}
            </p>
          )}
          {fileLinks.map((link, i) => (
            <span
              key={i}
              className="inline-block rounded border border-primary/30 bg-primary/10 px-1.5 py-0.5 text-[10px] text-primary"
            >
              {link}
            </span>
          ))}
        </div>
      )}

      {/* Options / source (not for device fields — they have a fixed source) */}
      {!isDeviceField && (staticOpts?.length || dynamicKind) && (
        <div className="px-2.5 pb-2 space-y-1">
          {staticOpts?.length ? (
            <>
              <p className="text-[10px] font-medium text-muted-foreground">Options</p>
              <div className="flex flex-wrap gap-1">
                {staticOpts.slice(0, 3).map((o, i) => (
                  <span
                    key={i}
                    className="text-[10px] bg-muted text-foreground px-1.5 py-0.5 rounded"
                  >
                    {o.label}
                  </span>
                ))}
                {staticOpts.length > 3 && (
                  <span className="text-[10px] text-muted-foreground">
                    +{staticOpts.length - 3}
                  </span>
                )}
              </div>
            </>
          ) : dynamicKind ? (
            <>
              <p className="text-[10px] font-medium text-muted-foreground">Options</p>
              <p className="text-[10px] text-muted-foreground">source {dynamicKind}</p>
              {filterKeys.map((fk, i) => (
                <span
                  key={i}
                  className="inline-block rounded border border-primary/30 bg-primary/10 px-1.5 py-0.5 text-[10px] text-primary"
                >
                  filtered by {fk}
                </span>
              ))}
            </>
          ) : null}
        </div>
      )}

      <Handle
        type="target"
        position={Position.Left}
        className="!h-3 !w-3 !bg-background !border-2 !border-border hover:!border-primary"
      />
      <Handle
        type="source"
        position={Position.Right}
        className="!h-3 !w-3 !bg-background !border-2 !border-border hover:!border-primary"
      />
    </div>
  );
}
