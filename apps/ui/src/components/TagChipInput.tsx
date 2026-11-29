// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { ChipInput } from '@/components/ui/chip-input';
import { tagColorClasses, tagIdentity } from '@/lib/tagColors';

/** Convert a tag record into `key=value` chip tokens. */
export function tagsToChips(tags: Record<string, unknown> | null | undefined): string[] {
  return Object.entries(tags || {}).map(([key, value]) => `${key}=${String(value)}`);
}

/** Convert `key=value` chip tokens back into a tag record (last value wins).
 *
 * Empty values are preserved: `tagsToChips` emits `key=` for empty-string
 * tags, so dropping them here would silently lose the tag on save. */
export function chipsToTags(chips: string[]): Record<string, string> {
  const tags: Record<string, string> = {};
  for (const chip of chips) {
    const eq = chip.indexOf('=');
    if (eq <= 0) continue;
    const key = chip.slice(0, eq).trim();
    const value = chip.slice(eq + 1).trim();
    if (key) tags[key] = value;
  }
  return tags;
}

/** `existing` is the chip list the token would join (see ChipInput.validate). */
function tagChipValidator(
  value: string,
  existing: string[],
  validatePair?: TagChipInputProps['validatePair'],
): string | null {
  const eq = value.indexOf('=');
  // `key=` (empty value) is valid — it round-trips as an empty-string tag.
  if (eq <= 0) {
    return `"${value}" must be in key=value form`;
  }
  // Duplicate keys would silently lose one value on save (chipsToTags keeps
  // the last) — reject explicitly so the user removes the old chip first.
  const key = value.slice(0, eq);
  if (existing.some((chip) => chip.slice(0, chip.indexOf('=')) === key)) {
    return `key "${key}" is already set — remove the existing chip first`;
  }
  return validatePair?.(key, value.slice(eq + 1), existing) ?? null;
}

/** Normalize whitespace around the `=` so `role = core` becomes `role=core`. */
function normalizeTag(value: string): string {
  const eq = value.indexOf('=');
  if (eq <= 0) return value;
  return `${value.slice(0, eq).trim()}=${value.slice(eq + 1).trim()}`;
}

export interface TagChipInputProps {
  values: string[];
  onChange: (values: string[]) => void;
  /**
   * Extra rule for a well-formed pair, run after the key=value and duplicate
   * checks; `existing` is the chip list the pair would join. Return a message
   * to reject it. Step tags use this for the API's size rules and the
   * per-step cap; inventory tags accept anything.
   */
  validatePair?: (key: string, value: string, existing: string[]) => string | null;
  /** Completions for the pending text; passed through to {@link ChipInput}. */
  getSuggestions?: (pending: string) => string[];
  id?: string;
  placeholder?: string;
  disabled?: boolean;
}

/**
 * Chip editor for `key=value` tags, with the key visually distinguished from
 * the value (matching TagBadge). Values are the raw `key=value` tokens; use
 * {@link tagsToChips} / {@link chipsToTags} to convert to and from the API's
 * tag record.
 */
export function TagChipInput({
  values,
  onChange,
  validatePair,
  getSuggestions,
  id,
  placeholder,
  disabled,
}: TagChipInputProps) {
  return (
    <ChipInput
      id={id}
      values={values}
      onChange={onChange}
      validate={(value, existing) => tagChipValidator(value, existing, validatePair)}
      normalize={normalizeTag}
      // Tags are comma-separated; values may not contain spaces, but keeping
      // space out of the separators lets a user type "key = value" before it
      // is normalized on commit.
      separators={[',']}
      getSuggestions={getSuggestions}
      placeholder={placeholder}
      disabled={disabled}
      renderChipContent={(value) => {
        const eq = value.indexOf('=');
        const key = eq > 0 ? value.slice(0, eq) : value;
        const val = eq > 0 ? value.slice(eq + 1) : '';
        // The ChipInput wrapper already draws the chip's border and muted
        // background, so only the key and value inks (and the key's tint) take
        // the tag's colour — enough for the editor to match TagBadge.
        const color = tagColorClasses(key, val);
        return (
          <span data-tag={tagIdentity(key, val)} className="inline-flex items-center">
            <span className={`rounded-sm px-1 font-medium ${color.key}`}>{key}</span>
            <span className="mx-0.5 text-muted-foreground">=</span>
            <span className={color.value}>{val}</span>
          </span>
        );
      }}
    />
  );
}
