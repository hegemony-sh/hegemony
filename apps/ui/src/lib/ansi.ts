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
 * text. Colors map to theme tokens (`--ansi-*` in index.css) with a light and
 * a dark shade, and black and white follow the theme's text colors.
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

// CSI sequences (ESC [ parameter bytes, intermediates, final); string
// controls (OSC, DCS, SOS, PM, APC) with their payload, up to BEL or ST; and
// other escapes (ESC, optional intermediates such as the `(` of a charset
// switch, final). The first group captures a CSI's parameters; everything
// matched is dropped, and only a plain SGR (final `m`) styles the text.
// eslint-disable-next-line no-control-regex
const ESCAPE_RE =
  /\x1b\[([0-?]*)[ -/]*([@-~])|\x1b[\]PX^_][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[ -/]*[0-~]?/g;
// Other control characters a terminal would not print; tab stays.
// eslint-disable-next-line no-control-regex
const CONTROL_RE = /[\x00-\x08\x0b-\x1f\x7f]/g;

const num = (part: string | undefined) => Number(part || 0);

function applySgr(params: string, style: AnsiStyle): AnsiStyle {
  // Parameters are split by ';'. A parameter may carry ':' subparameters
  // (38:2::255:0:0, 4:3): those stay together as one parameter, so an
  // unsupported color spec is skipped whole instead of read as more codes.
  const groups = params === '' ? ['0'] : params.split(';');
  let next = { ...style };
  for (let i = 0; i < groups.length; i++) {
    const sub = groups[i].split(':');
    const code = num(sub[0]);
    if (code === 0) next = {};
    else if (code === 1) next.bold = true;
    else if (code === 2) next.dim = true;
    else if (code === 3) next.italic = true;
    else if (code === 4) next.underline = sub.length === 1 || num(sub[1]) !== 0;
    else if (code === 22) {
      next.bold = false;
      next.dim = false;
    } else if (code === 23) next.italic = false;
    else if (code === 24) next.underline = false;
    else if (code >= 30 && code <= 37) next.fg = code - 30;
    else if (code >= 90 && code <= 97) next.fg = code - 90 + 8;
    else if (code === 39) next.fg = undefined;
    else if (code === 38 || code === 48) {
      // Extended color: 5;n (256-color) or 2;r;g;b, in its own parameters or
      // as subparameters. A 256-color index in the first 16 is a standard
      // color; the rest have no theme shade and show the default color.
      // Backgrounds are not shown.
      let mode: number;
      let index: string | undefined;
      if (sub.length > 1) {
        mode = num(sub[1]);
        index = mode === 5 ? sub[2] : undefined;
      } else {
        mode = num(groups[i + 1]);
        if (mode === 5) {
          index = groups[i + 2];
          i += 2;
        } else if (mode === 2) {
          i += 4;
        }
      }
      if (code === 38 && (mode === 5 || mode === 2)) {
        next.fg = index !== undefined && num(index) < 16 ? num(index) : undefined;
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
    if (match[2] === 'm' && !/[<=>?]/.test(match[1] ?? '')) {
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
// then the bright eight. The colors are theme tokens (--ansi-* in index.css)
// with a shade per theme. Black and white follow the theme's text colors, as
// a fixed black or white would vanish on one of the two backgrounds.
const FG_CLASSES = [
  'text-foreground',
  'text-ansi-red',
  'text-ansi-green',
  'text-ansi-yellow',
  'text-ansi-blue',
  'text-ansi-magenta',
  'text-ansi-cyan',
  'text-foreground',
  'text-muted-foreground',
  'text-ansi-bright-red',
  'text-ansi-bright-green',
  'text-ansi-bright-yellow',
  'text-ansi-bright-blue',
  'text-ansi-bright-magenta',
  'text-ansi-bright-cyan',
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
