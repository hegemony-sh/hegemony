// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Tinted badge colours that stay readable in both themes.
 *
 * The light theme gets a pale tint with dark text; the dark theme keeps the
 * translucent tint with light text. A pale `-300` text on a translucent tint is
 * fine on a dark surface but nearly invisible on a white one, so a badge must
 * never use the dark-theme classes alone. Each entry is a complete class string
 * so Tailwind finds every class in the source.
 */
export type BadgeTone =
  | 'amber'
  | 'blue'
  | 'cyan'
  | 'emerald'
  | 'fuchsia'
  | 'green'
  | 'red'
  | 'rose'
  | 'sky'
  | 'teal'
  | 'violet';

const BADGE_TONE_CLASSES: Record<BadgeTone, string> = {
  amber:
    'border-amber-600/30 bg-amber-100 text-amber-800 dark:border-amber-500/30 dark:bg-amber-600/20 dark:text-amber-300',
  blue: 'border-blue-600/30 bg-blue-100 text-blue-800 dark:border-blue-500/30 dark:bg-blue-600/20 dark:text-blue-300',
  cyan: 'border-cyan-600/30 bg-cyan-100 text-cyan-800 dark:border-cyan-500/30 dark:bg-cyan-600/20 dark:text-cyan-300',
  emerald:
    'border-emerald-600/30 bg-emerald-100 text-emerald-800 dark:border-emerald-500/30 dark:bg-emerald-600/20 dark:text-emerald-300',
  fuchsia:
    'border-fuchsia-600/30 bg-fuchsia-100 text-fuchsia-800 dark:border-fuchsia-500/30 dark:bg-fuchsia-600/20 dark:text-fuchsia-300',
  green:
    'border-green-600/30 bg-green-100 text-green-800 dark:border-green-500/30 dark:bg-green-600/20 dark:text-green-300',
  red: 'border-red-600/30 bg-red-100 text-red-800 dark:border-red-500/30 dark:bg-red-600/20 dark:text-red-300',
  rose: 'border-rose-600/40 bg-rose-100 text-rose-900 dark:border-rose-500/40 dark:bg-rose-600/25 dark:text-rose-200',
  sky: 'border-sky-600/30 bg-sky-100 text-sky-800 dark:border-sky-500/30 dark:bg-sky-600/20 dark:text-sky-300',
  teal: 'border-teal-600/30 bg-teal-100 text-teal-800 dark:border-teal-500/30 dark:bg-teal-600/20 dark:text-teal-300',
  violet:
    'border-violet-600/30 bg-violet-100 text-violet-800 dark:border-violet-500/30 dark:bg-violet-600/20 dark:text-violet-300',
};

/** The border, background and text classes of a tinted badge in `tone`. */
export function badgeToneClass(tone: BadgeTone): string {
  return BADGE_TONE_CLASSES[tone];
}
