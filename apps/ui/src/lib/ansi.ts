// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * ANSI color codes in step output.
 *
 * Tools such as Ansible color their output with SGR escapes (`ESC [ … m`).
 * The Logs terminal shows the 16 standard colors plus bold, dim, italic and
 * underline, and drops every other escape so none shows up as stray `[32m`
 * text. Colors map to Tailwind classes with a light and a dark shade, so
 * black and white stay readable on either theme.
 *
 * Each line is parsed on its own: the terminal splits output into lines
 * before it renders them, and the tools that color their output reset at the
 * end of each line.
 */

export interface AnsiStyle {
  /** 0-7 standard, 8-15 bright; undefined is the default color */
  fg?: number;
  bold?: boolean;
  dim?: boolean;
  italic?: boolean;
  underline?: boolean;
}

export interface AnsiSegment {
  text: string;
  style: AnsiStyle;
}

// CSI sequences (ESC [ params intermediates final), OSC sequences ending in
// BEL or ST, and other escapes (ESC, optional intermediates such as
// the `(` of a charset switch, final). The first group captures an SGR's
// parameters; everything else matched is dropped.
// eslint-disable-next-line no-control-regex
const ESCAPE_RE =
  /\x1b\[([0-9;:?]*)[ -/]*([@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[ -/]*[0-~]?/g;
// Other control characters a terminal would not print; tab stays.
// eslint-disable-next-line no-control-regex
const CONTROL_RE = /[\x00-\x08\x0b-\x1f\x7f]/g;

function applySgr(params: string, style: AnsiStyle): AnsiStyle {
  const codes = params === '' ? [0] : params.split(/[;:]/).map((p) => Number(p || 0));
  let next = { ...style };
  for (let i = 0; i < codes.length; i++) {
    const code = codes[i];
    if (code === 0) next = {};
    else if (code === 1) next.bold = true;
    else if (code === 2) next.dim = true;
    else if (code === 3) next.italic = true;
    else if (code === 4) next.underline = true;
    else if (code === 22) {
      next.bold = false;
      next.dim = false;
    } else if (code === 23) next.italic = false;
    else if (code === 24) next.underline = false;
    else if (code >= 30 && code <= 37) next.fg = code - 30;
    else if (code >= 90 && code <= 97) next.fg = code - 90 + 8;
    else if (code === 39) next.fg = undefined;
    else if (code === 38 || code === 48) {
      // Extended color: 5;n (256-color) or 2;r;g;b. A 256-color index in the
      // first 16 is a standard color; the rest have no theme shade and keep
      // the default. Backgrounds are not shown.
      const mode = codes[i + 1];
      if (mode === 5) {
        const n = codes[i + 2];
        if (code === 38 && n !== undefined && n < 16) next.fg = n;
        i += 2;
      } else if (mode === 2) {
        i += 4;
      }
    }
  }
  return next;
}

/** Split one line of output into styled segments, dropping escapes. */
export function parseAnsi(text: string): AnsiSegment[] {
  if (!text.includes('\x1b')) {
    return [{ text: text.replace(CONTROL_RE, ''), style: {} }];
  }
  const segments: AnsiSegment[] = [];
  let style: AnsiStyle = {};
  let last = 0;
  const push = (piece: string) => {
    const clean = piece.replace(CONTROL_RE, '');
    if (clean) segments.push({ text: clean, style });
  };
  for (const match of text.matchAll(ESCAPE_RE)) {
    push(text.slice(last, match.index));
    last = match.index + match[0].length;
    if (match[2] === 'm' && !match[1]?.startsWith('?')) {
      style = applySgr(match[1] ?? '', style);
    }
  }
  push(text.slice(last));
  return segments;
}

/** The line as plain text, for copying. */
export function stripAnsi(text: string): string {
  return text.replace(ESCAPE_RE, '').replace(CONTROL_RE, '');
}

// Index = color number: black, red, green, yellow, blue, magenta, cyan, white,
// then the bright eight. Black and white follow the theme's text colors, as
// a fixed black or white would vanish on one of the two backgrounds.
const FG_CLASSES = [
  'text-foreground',
  'text-red-700 dark:text-red-400',
  'text-green-700 dark:text-green-400',
  'text-yellow-700 dark:text-yellow-400',
  'text-blue-700 dark:text-blue-400',
  'text-fuchsia-700 dark:text-fuchsia-400',
  'text-cyan-700 dark:text-cyan-400',
  'text-foreground',
  'text-muted-foreground',
  'text-red-600 dark:text-red-300',
  'text-green-600 dark:text-green-300',
  'text-yellow-600 dark:text-yellow-300',
  'text-blue-600 dark:text-blue-300',
  'text-fuchsia-600 dark:text-fuchsia-300',
  'text-cyan-600 dark:text-cyan-300',
  'text-foreground',
];

/** Tailwind classes for a segment's style; empty for the default style. */
export function ansiClassName(style: AnsiStyle): string {
  const classes: string[] = [];
  if (style.fg !== undefined) classes.push(FG_CLASSES[style.fg]);
  if (style.bold) classes.push('font-bold');
  if (style.dim) classes.push('opacity-70');
  if (style.italic) classes.push('italic');
  if (style.underline) classes.push('underline');
  return classes.join(' ');
}
