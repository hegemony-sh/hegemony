// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * A line-by-line diff for CodeMirror's merge view.
 *
 * The merge view's own diff compares characters and, past a few thousand of
 * them, gives up and marks the rest of the file as one changed block. A flow's
 * YAML is tens of thousands of characters, so a single resized note could show
 * as hundreds of removed and added lines. This diffs whole lines first, which
 * stays exact for any file size, and then compares characters only inside each
 * changed block, so a changed value is still highlighted word by word.
 */
import { Change, diff, type DiffConfig } from '@codemirror/merge';

/** Characters compared inside one changed block before it is shown whole. */
const MAX_REFINED_BLOCK = 5000;

/**
 * Milliseconds the line diff may run before falling back to CodeMirror's
 * faster, coarser comparison. Ordinary edits take a few milliseconds; two
 * large, mostly different texts (a rewritten attachment) can otherwise block
 * the page for many seconds, and the YAML tab runs the diff twice.
 */
const LINE_DIFF_TIMEOUT_MS = 300;
const REFINE_TIMEOUT_MS = 50;

/**
 * The text cut into lines, each keeping its line break. Keeping the break makes
 * "x" and "x\n" different lines, so a change to the final newline is found too.
 */
function splitLines(text: string): string[] {
  return text.match(/[^\n]*\n|[^\n]+$/g) ?? [];
}

/** Start offset of every line, plus the text length at the end. */
function lineStarts(lines: string[]): number[] {
  const starts: number[] = [];
  let offset = 0;
  for (const line of lines) {
    starts.push(offset);
    offset += line.length;
  }
  starts.push(offset);
  return starts;
}

/** The changes between two texts, found line by line. */
export function diffByLine(a: string, b: string): readonly Change[] {
  const linesA = splitLines(a);
  const linesB = splitLines(b);
  // Give each distinct line one character, so the line diff is a character
  // diff of two short strings. Codes start above the ASCII range and stay
  // below the surrogates; a file with more distinct lines than that is far
  // beyond any flow, and falls back to the character diff.
  const codes = new Map<string, string>();
  const encode = (line: string): string => {
    let code = codes.get(line);
    if (code === undefined) {
      code = String.fromCharCode(0x100 + codes.size);
      codes.set(line, code);
    }
    return code;
  };
  const encodedA = linesA.map(encode).join('');
  const encodedB = linesB.map(encode).join('');
  if (codes.size > 0xd800 - 0x100) return diff(a, b, { timeout: LINE_DIFF_TIMEOUT_MS });

  const startsA = lineStarts(linesA);
  const startsB = lineStarts(linesB);
  const changes: Change[] = [];
  for (const block of diff(encodedA, encodedB, { timeout: LINE_DIFF_TIMEOUT_MS })) {
    const fromA = startsA[block.fromA];
    const toA = startsA[block.toA];
    const fromB = startsB[block.fromB];
    const toB = startsB[block.toB];
    if (toA - fromA + (toB - fromB) > MAX_REFINED_BLOCK) {
      changes.push(new Change(fromA, toA, fromB, toB));
      continue;
    }
    for (const inner of diff(a.slice(fromA, toA), b.slice(fromB, toB), {
      timeout: REFINE_TIMEOUT_MS,
    })) {
      changes.push(
        new Change(fromA + inner.fromA, fromA + inner.toA, fromB + inner.fromB, fromB + inner.toB),
      );
    }
  }
  return changes;
}

/** Merge-view settings that use the line diff. */
export const lineDiffConfig: DiffConfig = { override: diffByLine };
