#!/usr/bin/env node

// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Script to verify every page component under src/pages/ carries a doc block.
 *
 * A page is where a user's task meets the code, and the next person to touch one
 * needs to know which screen it is and what is non-obvious about it before
 * reading 900 lines of JSX. Python has ruff's D100/D101 for this; TSX has no
 * equivalent, so this is it - the presence rule only, never a style rule.
 *
 * A page satisfies the check with a JSDoc block (a comment opening with the
 * double asterisk) that is either a file header, before the first import, or
 * attached directly to an exported declaration. Both shapes are in use and both
 * read fine; what is not acceptable is neither.
 *
 * To exempt a file that genuinely has nothing to say, add a comment containing
 * `@page-docs-exempt` anywhere in it, with the reason:
 *
 *   // Barrel file, re-exports only @page-docs-exempt
 *
 * Run: node scripts/check-page-docs.mjs
 * Or via npm: npm run check:page-docs
 */

import * as fs from 'fs';
import * as path from 'path';
import { fileURLToPath } from 'url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const PAGES_DIR = path.join(__dirname, '../src/pages');
const EXEMPT_MARKER = '@page-docs-exempt';

/** Collect every .tsx file under a directory, recursively. */
function collectPages(dir) {
  /** @type {string[]} */
  const found = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      found.push(...collectPages(full));
    } else if (entry.name.endsWith('.tsx')) {
      found.push(full);
    }
  }
  return found.sort();
}

/**
 * True when the file carries a page-level JSDoc block.
 *
 * Accepts a file header (a block that opens before the first import) or a block
 * that immediately precedes an exported declaration, ignoring blank lines and
 * decorators between the two.
 */
function hasPageDoc(content) {
  const lines = content.split('\n');
  const firstImport = lines.findIndex((line) => /^\s*import\b/.test(line));
  const blockStarts = [];
  for (let i = 0; i < lines.length; i++) {
    if (/^\s*\/\*\*/.test(lines[i])) blockStarts.push(i);
  }
  if (blockStarts.length === 0) return false;

  // File header: a block above the imports (or in a file with no imports).
  if (firstImport === -1 || blockStarts[0] < firstImport) return true;

  // Otherwise: a block whose closing line is followed by an export.
  for (const start of blockStarts) {
    let end = start;
    while (end < lines.length && !/\*\//.test(lines[end])) end++;
    let next = end + 1;
    while (next < lines.length && lines[next].trim() === '') next++;
    if (next < lines.length && /^\s*export\b/.test(lines[next])) return true;
  }
  return false;
}

function checkPageDocs() {
  const pages = collectPages(PAGES_DIR);
  if (pages.length === 0) {
    console.error(`❌ No .tsx files found under ${PAGES_DIR} - has the layout changed?`);
    process.exit(1);
  }

  /** @type {string[]} */
  const violations = [];
  for (const file of pages) {
    const content = fs.readFileSync(file, 'utf-8');
    if (content.includes(EXEMPT_MARKER)) continue;
    if (!hasPageDoc(content)) {
      violations.push(path.relative(path.join(__dirname, '..'), file));
    }
  }

  if (violations.length > 0) {
    console.error('\n❌ Page components with no doc block:\n');
    for (const file of violations) {
      console.error(`  ${file}`);
    }
    console.error(
      `\nFound ${violations.length} undocumented page component(s). Add a JSDoc block\n` +
        `naming the screen and whatever is non-obvious about it - either as a file\n` +
        `header above the imports, or directly above the exported component.\n` +
        `Exemplar: src/components/flow/VariablePicker.tsx\n` +
        `If a file genuinely has nothing to say, add a comment containing\n` +
        `${EXEMPT_MARKER} with the reason.\n`,
    );
    process.exit(1);
  }

  console.log(`✅ src/pages: all ${pages.length} page components carry a doc block`);
}

checkPageDocs();
