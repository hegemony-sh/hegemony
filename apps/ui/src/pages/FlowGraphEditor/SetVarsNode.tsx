// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Set-variables node — assigns run-scoped variables ({{ run.vars.NAME }}).
 * Success/error outcome handles like a step.
 *
 * The canvas shows only the names the node sets, as compact chips; hovering
 * (or focusing) a chip shows its full `name = expression`, plus the value it
 * was assigned once the node has run.
 */
import { memo, useCallback, useMemo } from 'react';
import { Position } from '@xyflow/react';
import { Variable } from 'lucide-react';
import { NodeToolbar } from './NodeToolbar';
import {
  STACKED_HANDLE_BASE as HANDLE_BASE,
  STACKED_HANDLE_PLACEMENT,
  getStatusStyle,
  isRunningStatus,
} from './nodeStatus';
import { PortHandle } from './PortHandle';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import type { NodeProps, SetVarsNodeData } from './types';

export const SetVarsNode = memo(function SetVarsNode({
  id,
  data,
  selected,
}: NodeProps<SetVarsNodeData>) {
  const onEditFn = data.onEdit;
  const onDuplicateFn = data.onDuplicate;
  const onDeleteFn = data.onDelete;
  const status = data.status;
  const usedOutcome = data.usedOutcome;
  const isReached = data.isReached;
  const statusStyle = getStatusStyle(status);
  const isRunning = isRunningStatus(status);
  const isRunMode = !!status;
  const assignments = data.assignments ?? [];
  const varValues = status?.varValues;
  const lastIndexByName = useMemo(() => {
    const map = new Map<string, number>();
    assignments.forEach((a, idx) => map.set(a.name, idx));
    return map;
  }, [assignments]);

  const handleEdit = useCallback(() => onEditFn?.(id), [id, onEditFn]);
  const handleDuplicate = useCallback(() => onDuplicateFn?.(id), [id, onDuplicateFn]);
  const handleDelete = useCallback(() => onDeleteFn?.(id), [id, onDeleteFn]);

  const getHandleClass = useCallback(
    (handleId: string, activeColor: string, activeBorder: string) => {
      if (isRunMode && usedOutcome !== handleId) {
        return `${HANDLE_BASE} !bg-gray-300 !border-gray-400`;
      }
      return `${HANDLE_BASE} ${activeColor} ${activeBorder}`;
    },
    [isRunMode, usedOutcome],
  );

  const containerClasses = useMemo(() => {
    const base =
      'min-w-[180px] max-w-[320px] rounded-lg border-2 shadow-sm relative transition-colors';
    if (statusStyle) {
      return `${base} ${statusStyle.bg} ${statusStyle.border} ${selected ? `ring-2 ${statusStyle.ring}` : ''}`;
    }
    return `${base} bg-background ${selected ? 'border-teal-500 ring-2 ring-teal-200' : 'border-teal-300'}`;
  }, [statusStyle, selected]);

  const headerClasses = useMemo(() => {
    if (statusStyle) {
      return `flex items-center gap-2 px-3 py-2 border-b ${statusStyle.border} rounded-t-lg`;
    }
    return 'flex items-center gap-2 px-3 py-2 border-b border-teal-200 bg-teal-50 rounded-t-lg';
  }, [statusStyle]);

  return (
    <div className={containerClasses}>
      {isRunning && (
        <div className="absolute -top-1 -right-1 w-3 h-3 bg-teal-500 rounded-full animate-pulse" />
      )}
      {!isRunMode && selected && (
        <NodeToolbar onEdit={handleEdit} onDuplicate={handleDuplicate} onDelete={handleDelete} />
      )}
      <PortHandle
        type="target"
        position={Position.Left}
        className={
          isRunMode && !isReached
            ? '!bg-gray-300 !border-gray-400 !w-4 !h-4'
            : '!bg-muted-foreground !border-border !w-4 !h-4'
        }
      />
      <div className={headerClasses}>
        <Variable className={`w-4 h-4 ${statusStyle?.text || 'text-teal-600'}`} />
        <span className={`font-medium text-sm truncate ${statusStyle?.text || 'text-teal-700'}`}>
          {data.name}
        </span>
      </div>
      <div className="px-3 py-2">
        {assignments.length === 0 ? (
          <div className="text-xs text-muted-foreground italic">no assignments</div>
        ) : (
          <div className="flex flex-wrap gap-1" data-testid="set-vars-tags">
            {assignments.map((a, idx) => (
              // Index-composite key: names may be empty or duplicated while the
              // user is still typing rows in the editor panel.
              <SetVarTag
                key={`${idx}-${a.name}`}
                name={a.name}
                expr={a.expr}
                // `changed` keeps only the final value per name, so when a name
                // is assigned more than once only its last tag shows a value.
                hasValue={
                  !!varValues &&
                  Object.prototype.hasOwnProperty.call(varValues, a.name) &&
                  lastIndexByName.get(a.name) === idx
                }
                value={varValues?.[a.name]}
              />
            ))}
          </div>
        )}
      </div>

      <div className="flex flex-col gap-1 absolute right-0 top-1/2 -translate-y-1/2 translate-x-1/2">
        <PortHandle
          type="source"
          position={Position.Right}
          id="success"
          placementClassName={STACKED_HANDLE_PLACEMENT}
          className={getHandleClass('success', '!bg-green-500', '!border-green-600')}
          title="Success"
        />
        <PortHandle
          type="source"
          position={Position.Right}
          id="error"
          placementClassName={STACKED_HANDLE_PLACEMENT}
          className={getHandleClass('error', '!bg-red-500', '!border-red-600')}
          title="Error - an assignment expression failed"
        />
      </div>
    </div>
  );
});

/** Longest value text shown in a chip's tooltip before it is cut short. */
const MAX_VALUE_CHARS = 400;

function formatVarValue(value: unknown): string {
  let text: string;
  if (typeof value === 'string') {
    text = value;
  } else {
    try {
      text = JSON.stringify(value) ?? String(value);
    } catch {
      text = String(value);
    }
  }
  return text.length > MAX_VALUE_CHARS ? `${text.slice(0, MAX_VALUE_CHARS)}…` : text;
}

const SetVarTag = memo(function SetVarTag({
  name,
  expr,
  hasValue,
  value,
}: {
  name: string;
  expr: string;
  hasValue: boolean;
  value: unknown;
}) {
  const label = name || '(unnamed)';
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          data-var={name}
          aria-label={`${label} = ${expr}`}
          className={`inline-flex max-w-full items-center rounded-md border px-1.5 py-0 font-mono text-[10px] leading-4 cursor-default focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
            hasValue
              ? 'border-teal-400 bg-teal-100 text-teal-900 dark:border-teal-600 dark:bg-teal-900/60 dark:text-teal-100'
              : 'border-teal-200 bg-teal-50 text-teal-800 dark:border-teal-800 dark:bg-teal-950/40 dark:text-teal-200'
          }`}
        >
          <span className="truncate">{label}</span>
        </button>
      </TooltipTrigger>
      <TooltipContent
        side="top"
        align="start"
        className="max-w-[520px] bg-popover text-popover-foreground"
      >
        <div className="font-mono text-xs whitespace-pre-wrap break-all">
          <span className="font-semibold text-teal-700 dark:text-teal-300">{label}</span>
          {' = '}
          {expr || <span className="italic text-muted-foreground">(empty)</span>}
        </div>
        {hasValue && (
          <div className="mt-1.5 border-t pt-1.5 text-xs">
            <span className="text-muted-foreground">Value: </span>
            <span className="font-mono whitespace-pre-wrap break-all">{formatVarValue(value)}</span>
          </div>
        )}
      </TooltipContent>
    </Tooltip>
  );
});
