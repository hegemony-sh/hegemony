// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Stable colours for `key=value` tags.
 *
 * A tag looks the same wherever it is drawn — device and site tables, flow
 * cards, step nodes, run detail, the chip editor — because its colour is a
 * pure function of its identity. The identity is the whole pair, `key=value`,
 * so `env=prod` and `env=staging` get different hues while `env=prod` matches
 * itself on every screen. Colouring by key alone would make every `env` chip
 * the same colour and hide the one bit of information that matters most.
 *
 * Every class below is a complete literal string: Tailwind v4 has no safelist
 * here, so a class only exists in the build if it appears verbatim in source.
 * Never assemble these from templates.
 */

export interface TagColorClasses {
  /** The chip's frame: tinted background and border. */
  outer: string;
  /** The key half: a slightly darker tint, muted ink. */
  key: string;
  /** The value half: plain tinted background (from the frame), strong ink. */
  value: string;
}

// Twelve hues spread around the wheel, ordered so neighbours in the palette are
// far apart on screen. Light-theme ink is the 800/900 shade, dark-theme ink the
// 200/100 shade; the /10 and /15 tints stay readable on both grounds.
const TAG_PALETTE: readonly TagColorClasses[] = [
  {
    outer: 'border-red-500/30 bg-red-500/10',
    key: 'bg-red-500/15 text-red-800 dark:text-red-200',
    value: 'text-red-900 dark:text-red-100',
  },
  {
    outer: 'border-orange-500/30 bg-orange-500/10',
    key: 'bg-orange-500/15 text-orange-800 dark:text-orange-200',
    value: 'text-orange-900 dark:text-orange-100',
  },
  {
    outer: 'border-amber-500/30 bg-amber-500/10',
    key: 'bg-amber-500/15 text-amber-800 dark:text-amber-200',
    value: 'text-amber-900 dark:text-amber-100',
  },
  {
    outer: 'border-lime-500/30 bg-lime-500/10',
    key: 'bg-lime-500/15 text-lime-800 dark:text-lime-200',
    value: 'text-lime-900 dark:text-lime-100',
  },
  {
    outer: 'border-emerald-500/30 bg-emerald-500/10',
    key: 'bg-emerald-500/15 text-emerald-800 dark:text-emerald-200',
    value: 'text-emerald-900 dark:text-emerald-100',
  },
  {
    outer: 'border-teal-500/30 bg-teal-500/10',
    key: 'bg-teal-500/15 text-teal-800 dark:text-teal-200',
    value: 'text-teal-900 dark:text-teal-100',
  },
  {
    outer: 'border-sky-500/30 bg-sky-500/10',
    key: 'bg-sky-500/15 text-sky-800 dark:text-sky-200',
    value: 'text-sky-900 dark:text-sky-100',
  },
  {
    outer: 'border-blue-500/30 bg-blue-500/10',
    key: 'bg-blue-500/15 text-blue-800 dark:text-blue-200',
    value: 'text-blue-900 dark:text-blue-100',
  },
  {
    outer: 'border-indigo-500/30 bg-indigo-500/10',
    key: 'bg-indigo-500/15 text-indigo-800 dark:text-indigo-200',
    value: 'text-indigo-900 dark:text-indigo-100',
  },
  {
    outer: 'border-violet-500/30 bg-violet-500/10',
    key: 'bg-violet-500/15 text-violet-800 dark:text-violet-200',
    value: 'text-violet-900 dark:text-violet-100',
  },
  {
    outer: 'border-fuchsia-500/30 bg-fuchsia-500/10',
    key: 'bg-fuchsia-500/15 text-fuchsia-800 dark:text-fuchsia-200',
    value: 'text-fuchsia-900 dark:text-fuchsia-100',
  },
  {
    outer: 'border-rose-500/30 bg-rose-500/10',
    key: 'bg-rose-500/15 text-rose-800 dark:text-rose-200',
    value: 'text-rose-900 dark:text-rose-100',
  },
];

/** Number of distinct hues; two tags share a colour once there are more than this. */
export const TAG_PALETTE_SIZE = TAG_PALETTE.length;

/** The string a tag is hashed as: the whole pair, `key=value`. */
export function tagIdentity(key: string, value: string): string {
  return `${key}=${value}`;
}

/** 32-bit FNV-1a over the UTF-16 code units of `text`. Stable across sessions and browsers. */
export function fnv1a(text: string): number {
  let hash = 0x811c9dc5;
  for (let i = 0; i < text.length; i++) {
    hash ^= text.charCodeAt(i);
    // Multiply by the FNV prime (16777619) with 32-bit overflow, without
    // losing precision to floating point.
    hash = Math.imul(hash, 0x01000193);
  }
  return hash >>> 0;
}

/** The palette entry a tag lands on, chosen by hashing `key=value`. */
export function tagColorClasses(key: string, value: string): TagColorClasses {
  return TAG_PALETTE[fnv1a(tagIdentity(key, value)) % TAG_PALETTE_SIZE];
}
