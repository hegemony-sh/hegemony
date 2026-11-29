// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * The step's tags: one free-typed `key=value` editor with completions.
 *
 * Every key is the author's. `phase` and `kind` are conventional keys the
 * editor suggests with their usual values, but nothing here holds a value to a
 * list — only the shape and size rules the API enforces are checked at the
 * chip, so a bad pair is refused where the author can still see it.
 *
 * Suggestions come from two places: the keys and values the org's saved flows
 * already carry (the `step-tag-keys` endpoint), and the other steps of the
 * graph being edited, saved or not. The second source is read through React
 * Flow's `useNodes`, so this field must render inside the editor's
 * `ReactFlowProvider` — the node editor and the multi-select panel both do.
 */
import { useCallback, useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useNodes } from '@xyflow/react';
import { Label } from '@/components/ui/label';
import { TagChipInput, chipsToTags, tagsToChips } from '@/components/TagChipInput';
import { fetchStepTagKeys } from '@/api/client';
import { DEFAULT_TAG_KEYS, MAX_STEP_TAGS, validateStepTagPair } from '@/lib/stepTags';
import type { FlowGraphNode } from '../types';

/** One suggested key with the values seen under it, in suggestion order. */
interface KeySuggestion {
  key: string;
  builtin: boolean;
  /** How many nodes of the current graph carry the key. */
  graphUses: number;
  values: string[];
}

function pushUnique(list: string[], value: string) {
  if (value && !list.includes(value)) list.push(value);
}

/**
 * Tag keys are the author's, so one may be named like a property every
 * object inherits (`constructor`, `toString`); `in` would report such a key
 * as present on every step and as a builtin. Own properties only.
 */
function hasOwn(map: object, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(map, key);
}

/**
 * Tags of the steps behind a shared edit that are not on show as chips: the
 * most any one of those steps carries beyond the shared set, and which step
 * that is. A pair added to the shared set lands on every step, so the cap
 * has to leave room for the busiest step's own tags.
 */
export interface ReservedTags {
  count: number;
  stepName: string;
}

export function StepTagsField({
  value,
  onChange,
  nodeId,
  id = 'step-tags',
  reservedTags,
}: {
  value: Record<string, string>;
  onChange: (next: Record<string, string>) => void;
  /**
   * The node being edited, so its own tags are not offered back to it. Leave
   * unset when the field edits several nodes at once.
   */
  nodeId?: string;
  /**
   * Id of the input (its label points at it). The node editor and the
   * multi-select popover can be open at the same time, so the second field
   * on the page must pass its own.
   */
  id?: string;
  /** Set when the field edits several steps at once (see {@link ReservedTags}). */
  reservedTags?: ReservedTags;
}) {
  const chips = useMemo(() => tagsToChips(value), [value]);

  // Suggestions are a hint, never a constraint: the field stays free-typed and
  // a failed lookup simply leaves the conventional keys on show. A short
  // staleness window and a refetch on every mount keep a tag saved a moment
  // ago from missing the list; the save path also invalidates this key.
  const { data: knownKeys } = useQuery({
    queryKey: ['step-tag-keys'],
    queryFn: fetchStepTagKeys,
    staleTime: 30_000,
    refetchOnMount: 'always',
  });

  const graphNodes = useNodes<FlowGraphNode>();

  const suggestions = useMemo<KeySuggestion[]>(() => {
    const byKey = new Map<string, KeySuggestion>();
    const entry = (key: string): KeySuggestion => {
      let found = byKey.get(key);
      if (!found) {
        found = { key, builtin: hasOwn(DEFAULT_TAG_KEYS, key), graphUses: 0, values: [] };
        byKey.set(key, found);
      }
      return found;
    };
    // The server's keys first: builtin ahead of the org's, values in the
    // server's (defaults first, then by use) order.
    for (const known of knownKeys ?? []) {
      const item = entry(known.key);
      for (const knownValue of known.values ?? []) pushUnique(item.values, knownValue);
    }
    // Then the graph being edited: its other steps count whether saved or not.
    for (const node of graphNodes) {
      if (node.id === nodeId || node.data.type !== 'step') continue;
      for (const [key, tagValue] of Object.entries(node.data.tags ?? {})) {
        const item = entry(key);
        item.graphUses += 1;
        pushUnique(item.values, tagValue);
      }
    }
    // The conventional keys are always on offer, even before the query lands.
    for (const [key, defaults] of Object.entries(DEFAULT_TAG_KEYS)) {
      const item = entry(key);
      for (const defaultValue of defaults) pushUnique(item.values, defaultValue);
    }
    const builtinOrder = Object.keys(DEFAULT_TAG_KEYS);
    return [...byKey.values()].sort((a, b) => {
      if (a.builtin !== b.builtin) return a.builtin ? -1 : 1;
      if (a.builtin) return builtinOrder.indexOf(a.key) - builtinOrder.indexOf(b.key);
      if (a.graphUses !== b.graphUses) return b.graphUses - a.graphUses;
      return a.key.localeCompare(b.key);
    });
  }, [knownKeys, graphNodes, nodeId]);

  const getSuggestions = useCallback(
    (pending: string): string[] => {
      const eq = pending.indexOf('=');
      if (eq < 0) {
        const prefix = pending.toLowerCase();
        return suggestions
          .filter((item) => !hasOwn(value, item.key) && item.key.toLowerCase().startsWith(prefix))
          .map((item) => `${item.key}=`);
      }
      const key = pending.slice(0, eq).trim();
      const prefix = pending
        .slice(eq + 1)
        .trim()
        .toLowerCase();
      const item = suggestions.find((candidate) => candidate.key === key);
      if (!item) return [];
      return item.values
        .filter((candidate) => candidate.toLowerCase().startsWith(prefix))
        .map((candidate) => `${key}=${candidate}`);
    },
    [suggestions, value],
  );

  const otherKeys = useMemo(
    () => (knownKeys || []).filter((entry) => !entry.builtin).map((entry) => entry.key),
    [knownKeys],
  );

  // The same contract the API enforces, checked at the chip. The cap counts
  // the chips the pair would join (pasted ones included) plus, in a shared
  // edit, the tags the busiest selected step carries beyond them; the
  // duplicate-key check lives in TagChipInput.
  const validatePair = useCallback(
    (key: string, tagValue: string, existing: string[]): string | null => {
      const reserved = reservedTags?.count ?? 0;
      if (existing.length + reserved >= MAX_STEP_TAGS) {
        return reservedTags && reserved > 0
          ? `Adding this tag would give "${reservedTags.stepName}" more than ${MAX_STEP_TAGS} tags`
          : `A step may carry at most ${MAX_STEP_TAGS} tags`;
      }
      return validateStepTagPair(key, tagValue);
    },
    [reservedTags],
  );

  return (
    <div className="space-y-1.5">
      <Label htmlFor={id}>
        Tags <span className="text-xs font-normal text-muted-foreground">(optional)</span>
      </Label>
      <TagChipInput
        id={id}
        values={chips}
        onChange={(next) => onChange(chipsToTags(next))}
        validatePair={validatePair}
        getSuggestions={getSuggestions}
        placeholder="env=prod, phase=VERIFY"
      />
      <p className="text-xs text-muted-foreground">
        Tags group and colour steps; they never change the order steps run in or which handler runs
        them. A step can read its own as <code className="font-mono">{'{{ tags.env }}'}</code>.
        Suggested keys:{' '}
        {Object.keys(DEFAULT_TAG_KEYS).map((key, index) => (
          <span key={key}>
            {index > 0 && ', '}
            <code className="font-mono">{key}</code>
          </span>
        ))}
        .
        {otherKeys.length > 0 && (
          <> Already used in your flows: {otherKeys.slice(0, 12).join(', ')}.</>
        )}
      </p>
    </div>
  );
}
