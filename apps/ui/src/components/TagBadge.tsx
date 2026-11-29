// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { tagColorClasses, tagIdentity } from '@/lib/tagColors';

import { Tooltip, TooltipContent, TooltipTrigger } from './ui/tooltip';

interface TagBadgeProps {
  tagKey: string;
  value: string;
  /** Tighter type for dense surfaces — the graph canvas fits several per node. */
  compact?: boolean;
  /** Draw the chip as one set locally (a device's tag overlay), with `markTitle` as its tooltip. */
  marked?: boolean;
  markTitle?: string;
}

/**
 * TagBadge - Consistent tag display component for key=value pairs.
 *
 * The chip's hue comes from {@link tagColorClasses}, so the same `key=value`
 * pair is drawn in the same colour on every surface. The key half sits on a
 * slightly darker tint than the value half. The outer span carries
 * `data-tag="key=value"` so a whole chip can be located by its identity.
 */
export function TagBadge({
  tagKey,
  value,
  compact = false,
  marked = false,
  markTitle,
}: TagBadgeProps) {
  const text = compact ? 'text-[10px]' : 'text-xs';
  const pad = compact ? 'px-1 py-0' : 'px-1.5 py-0.5';
  const color = tagColorClasses(tagKey, value);
  const ring = marked ? ' ring-1 ring-primary/60 ring-offset-1 ring-offset-background' : '';
  return (
    <span
      data-tag={tagIdentity(tagKey, value)}
      data-tag-local={marked ? 'true' : undefined}
      title={marked ? markTitle : undefined}
      className={`inline-flex items-center rounded-md ${text} font-medium border overflow-hidden ${color.outer}${ring}`}
    >
      <span className={`${pad} ${color.key}`}>{tagKey}</span>
      <span className={`${pad} ${color.value}`}>{value}</span>
    </span>
  );
}

interface TagListProps {
  tags: Record<string, unknown>;
  maxVisible?: number;
  emptyText?: string;
  showAll?: boolean;
  compact?: boolean;
  /** Keys to draw as set locally, with `markTitle` as their tooltip. */
  markedKeys?: ReadonlySet<string>;
  markTitle?: string;
}

/**
 * TagList - Display a list of tags with optional truncation.
 *
 * When truncated, hovering the "+N" indicator reveals the hidden tags
 * in a tooltip. Pass `showAll` to render every tag without truncation.
 */
export function TagList({
  tags,
  maxVisible = 3,
  emptyText = '-',
  showAll = false,
  compact = false,
  markedKeys,
  markTitle,
}: TagListProps) {
  const entries = Object.entries(tags || {});

  if (entries.length === 0) {
    return <span className="text-muted-foreground">{emptyText}</span>;
  }

  const visible = showAll ? entries : entries.slice(0, maxVisible);
  const hidden = showAll ? [] : entries.slice(maxVisible);

  return (
    <div className="flex flex-wrap gap-1">
      {visible.map(([k, v]) => (
        <TagBadge
          key={k}
          tagKey={k}
          value={String(v)}
          compact={compact}
          marked={markedKeys?.has(k) ?? false}
          markTitle={markTitle}
        />
      ))}
      {hidden.length > 0 && (
        <Tooltip>
          <TooltipTrigger asChild>
            <button
              type="button"
              className="cursor-default rounded-sm text-xs text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              aria-label={`Show ${hidden.length} more tags`}
            >
              +{hidden.length}
            </button>
          </TooltipTrigger>
          <TooltipContent className="bg-popover text-popover-foreground border">
            <div className="flex flex-wrap gap-1 max-w-xs">
              {hidden.map(([k, v]) => (
                <TagBadge key={k} tagKey={k} value={String(v)} compact={compact} />
              ))}
            </div>
          </TooltipContent>
        </Tooltip>
      )}
    </div>
  );
}
