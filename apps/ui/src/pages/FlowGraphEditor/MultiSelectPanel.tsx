// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Toolbar group for a multi-node selection in the flow graph editor.
 *
 * Shows how many nodes are selected and offers the actions that make sense
 * for the whole set at once: clone, delete, and editing the tags the selected
 * steps have in common. Tags that only some of the steps carry are listed
 * read-only so the author can see what a shared edit will not touch.
 */
import { useState } from 'react';
import { Copy, Tag, Trash2 } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { StepTagsField, type ReservedTags } from './NodeEditorPanel/StepTagsField';

export interface PartialTag {
  key: string;
  value: string;
  /** How many of the taggable selected nodes carry exactly this pair. */
  onCount: number;
}

export interface MultiSelectPanelProps {
  /** Number of selected nodes (start and loop-end ports excluded). */
  count: number;
  onClone: () => void;
  onDelete: () => void;
  /** Tags present with the same value on every taggable selected node. */
  sharedTags: Record<string, string>;
  /** Tags present on some but not all taggable selected nodes. */
  partialTags: PartialTag[];
  /** Number of selected nodes that can carry tags. */
  taggableCount: number;
  /** The busiest selected step's tags beyond the shared set, for the cap. */
  reservedTags?: ReservedTags;
  onTagsChange: (next: Record<string, string>) => void;
}

export function MultiSelectPanel({
  count,
  onClone,
  onDelete,
  sharedTags,
  partialTags,
  taggableCount,
  reservedTags,
  onTagsChange,
}: MultiSelectPanelProps) {
  const [tagsOpen, setTagsOpen] = useState(false);
  const canTag = taggableCount > 0;

  return (
    <div
      className="flex items-center gap-1 rounded-md border bg-background px-1"
      data-testid="multi-select-panel"
    >
      <span className="px-1 text-xs text-muted-foreground whitespace-nowrap">{count} selected</span>
      <Button
        type="button"
        variant="ghost"
        size="sm"
        aria-label="Clone selected nodes"
        title="Clone selected nodes"
        onClick={onClone}
      >
        <Copy className="w-4 h-4" />
      </Button>
      <Button
        type="button"
        variant="ghost"
        size="sm"
        aria-label="Delete selected nodes"
        title="Delete selected nodes"
        onClick={onDelete}
      >
        <Trash2 className="w-4 h-4" />
      </Button>
      <Popover open={tagsOpen && canTag} onOpenChange={setTagsOpen}>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label="Edit tags of selected steps"
            disabled={!canTag}
            title={canTag ? 'Edit tags of selected steps' : 'Select at least one step node'}
          >
            <Tag className="w-4 h-4 mr-1" />
            Tags
          </Button>
        </PopoverTrigger>
        <PopoverContent align="start" className="w-80 space-y-3">
          <p className="text-xs text-muted-foreground">
            Shared by all {taggableCount} selected step{taggableCount === 1 ? '' : 's'}. Adding or
            changing a tag applies it to every one; removing a chip removes that key from every one.
          </p>
          {/* Its own id: the node editor's field may be on the page as well. */}
          <StepTagsField
            id="shared-step-tags"
            value={sharedTags}
            onChange={onTagsChange}
            reservedTags={reservedTags}
          />
          {partialTags.length > 0 && (
            <div className="space-y-1">
              <p className="text-xs font-medium text-muted-foreground">Only on some steps</p>
              <ul className="space-y-0.5 text-xs text-muted-foreground">
                {partialTags.map((tag) => (
                  <li key={`${tag.key}=${tag.value}`} className="font-mono">
                    {tag.key}={tag.value}{' '}
                    <span className="font-sans">
                      ({tag.onCount}/{taggableCount})
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </PopoverContent>
      </Popover>
    </div>
  );
}
