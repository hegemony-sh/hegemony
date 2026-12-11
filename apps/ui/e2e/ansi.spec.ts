// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import { ansiClassName, parseAnsi, stripAnsi } from '../src/lib/ansi';

const ESC = '\x1b';

test('@smoke splits a colored line into styled segments', () => {
  expect(parseAnsi(`${ESC}[0;32mok: [r1]${ESC}[0m done`)).toEqual([
    { text: 'ok: [r1]', style: { fg: 2 } },
    { text: ' done', style: {} },
  ]);
  expect(parseAnsi(`${ESC}[1;91mfatal${ESC}[22m!${ESC}[39m`)).toEqual([
    { text: 'fatal', style: { fg: 9, bold: true } },
    { text: '!', style: { fg: 9, bold: false, dim: false } },
  ]);
});

test('@smoke maps 256-color codes in the first 16, and shows the rest in the default', () => {
  expect(parseAnsi(`${ESC}[38;5;4mblue${ESC}[38;5;200mdefault`)).toEqual([
    { text: 'blue', style: { fg: 4 } },
    { text: 'default', style: {} },
  ]);
  // Truecolor and backgrounds consume their arguments, so 2 is not "dim";
  // a truecolor foreground clears red, a background leaves it.
  expect(parseAnsi(`${ESC}[1;31m${ESC}[38;2;1;2;3;48;5;2mx${ESC}[31;48;2;0;0;31my`)).toEqual([
    { text: 'x', style: { bold: true } },
    { text: 'y', style: { bold: true, fg: 1 } },
  ]);
});

test('@smoke keeps colon subparameters together', () => {
  // An empty color-space field must not shift the RGB values into codes:
  // the trailing 0 is a blue channel, not a reset that drops bold.
  expect(parseAnsi(`${ESC}[1m${ESC}[38:2::255:0:0mred`)).toEqual([
    { text: 'red', style: { bold: true } },
  ]);
  expect(parseAnsi(`${ESC}[38:5:2mgreen${ESC}[4:3mcurly${ESC}[4:0mplain`)).toEqual([
    { text: 'green', style: { fg: 2 } },
    { text: 'curly', style: { fg: 2, underline: true } },
    { text: 'plain', style: { fg: 2, underline: false } },
  ]);
});

test('@smoke drops private CSI sequences and string controls whole', () => {
  expect(stripAnsi(`A${ESC}P$qm${ESC}\\B${ESC}_apc${ESC}\\C${ESC}[>0cD`)).toBe('ABCD');
  expect(parseAnsi(`${ESC}[31m${ESC}[>4;2mred`)).toEqual([{ text: 'red', style: { fg: 1 } }]);
  // A background in colon form never changes the foreground.
  expect(parseAnsi(`${ESC}[48:2::0:0:31mx`)).toEqual([{ text: 'x', style: {} }]);
});

test('@smoke drops escapes it does not render, and stray control characters', () => {
  const noisy = `${ESC}[2K${ESC}[1Gstart${ESC}]0;title\x07 ${ESC}[?25lmid${ESC}(B\bend${ESC}[`;
  expect(parseAnsi(noisy)).toEqual([
    { text: 'start', style: {} },
    { text: ' ', style: {} },
    { text: 'mid', style: {} },
    { text: 'end', style: {} },
  ]);
  expect(stripAnsi(`${ESC}[31mred${ESC}[0m\tplain\x07`)).toBe('red\tplain');
  expect(parseAnsi('plain\ttext')).toEqual([{ text: 'plain\ttext', style: {} }]);
});

test('@smoke gives classes only for styled segments', () => {
  expect(ansiClassName({})).toBe('');
  expect(ansiClassName({ fg: 1, bold: true, underline: true })).toBe(
    'text-ansi-red font-bold underline',
  );
  // Black and white follow the theme so they never vanish on its background.
  expect(ansiClassName({ fg: 0 })).toBe('text-foreground');
  expect(ansiClassName({ fg: 7 })).toBe('text-foreground');
});
