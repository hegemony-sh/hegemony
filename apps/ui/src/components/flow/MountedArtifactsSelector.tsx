// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * MountedArtifactsSelector — Multi-select for upstream step artifact mounting.
 *
 * Selection semantics:
 * - null/undefined = mount all upstream step artifacts (default)
 * - [] = mount no upstream step artifacts
 * - ["step-a", "step-b"] = only mount artifacts from those upstream steps
 */
import { useCallback, useMemo } from 'react';
import { FolderTree, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';

interface ArtifactStepOption {
  id: string;
  name: string;
}

interface MountedArtifactsSelectorProps {
  stepNodes: ArtifactStepOption[];
  value: string[] | null | undefined;
  onChange: (next: string[] | null) => void;
  readOnly?: boolean;
  summaryAllLabel?: string;
  summaryNoneLabel?: string;
  emptyMessage?: string;
  checkboxIdPrefix?: string;
}

export function MountedArtifactsSelector({
  stepNodes,
  value,
  onChange,
  readOnly,
  summaryAllLabel = 'All upstream steps',
  summaryNoneLabel = 'No upstream artifacts',
  emptyMessage = 'No upstream steps available yet. Artifacts from earlier steps will become selectable here.',
  checkboxIdPrefix = 'mount-artifact',
}: MountedArtifactsSelectorProps) {
  const options = useMemo(() => {
    const next = [...stepNodes];
    const seen = new Set(next.map((node) => node.id));
    if (Array.isArray(value)) {
      for (const stepId of value) {
        if (!seen.has(stepId)) {
          next.push({ id: stepId, name: stepId });
          seen.add(stepId);
        }
      }
    }
    return next;
  }, [stepNodes, value]);

  const isAll = value === null || value === undefined;
  const isNone = Array.isArray(value) && value.length === 0;
  let summaryText = `${value?.length ?? 0} selected`;
  if (isAll) {
    summaryText = `${summaryAllLabel}${options.length > 0 ? ` (${options.length})` : ''}`;
  } else if (isNone) {
    summaryText = summaryNoneLabel;
  }
  const hasOptions = options.length > 0;

  const handleToggleStep = useCallback(
    (stepId: string) => {
      const current = value ?? [];
      const exists = current.includes(stepId);
      if (exists) {
        const next = current.filter((entry) => entry !== stepId);
        onChange(next.length > 0 ? next : []);
      } else {
        onChange([...current, stepId]);
      }
    },
    [onChange, value],
  );

  return (
    <div className="space-y-2">
      <div className="flex items-center gap-2">
        <Button
          type="button"
          variant={isAll ? 'default' : 'outline'}
          size="sm"
          className="h-6 text-xs"
          onClick={() => onChange(null)}
          disabled={readOnly}
        >
          <FolderTree className="mr-1 h-3 w-3" />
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
          <X className="mr-1 h-3 w-3" />
          None
        </Button>
        <span className="ml-auto text-xs text-muted-foreground">{summaryText}</span>
      </div>

      {!hasOptions ? (
        <p className="text-xs text-muted-foreground">{emptyMessage}</p>
      ) : !isAll ? (
        <div
          className={
            'max-h-48 space-y-0.5 overflow-y-auto rounded-md border border-border p-2 text-xs'
          }
        >
          {options.map((node) => {
            const checked = Array.isArray(value) && value.includes(node.id);
            return (
              <label
                key={node.id}
                htmlFor={`${checkboxIdPrefix}-${node.id}`}
                className={
                  'flex cursor-pointer items-start gap-2 rounded-sm px-1 py-1 hover:bg-accent'
                }
              >
                <Checkbox
                  id={`${checkboxIdPrefix}-${node.id}`}
                  checked={checked}
                  disabled={readOnly}
                  onCheckedChange={() => handleToggleStep(node.id)}
                  className="mt-0.5 h-3.5 w-3.5"
                />
                <span className="min-w-0 space-y-0.5">
                  <span className="block truncate text-foreground">{node.name || node.id}</span>
                  {node.name && node.name !== node.id ? (
                    <span className="block truncate text-[11px] text-muted-foreground">
                      {node.id}
                    </span>
                  ) : null}
                </span>
              </label>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}
