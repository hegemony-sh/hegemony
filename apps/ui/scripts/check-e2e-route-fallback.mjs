#!/usr/bin/env node

// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Script to keep E2E route handlers from sending requests to the network.
 *
 * In a `page.route` handler, `route.continue()` sends the request on to the
 * real network. E2E runs start no API, so Vite's proxy fails with
 * `ECONNREFUSED 127.0.0.1:8000` and the request also skips the shared mocks
 * and the unmocked-request tracker in e2e/fixtures/base.ts. The call a handler
 * means is `route.fallback()`, which passes the request to the next handler.
 *
 * oxlint has no rule that bans a method call, so this check does it.
 *
 * Only real calls count: text in comments and strings is ignored, and a call
 * split across lines (`route.continue` then `()` on the next line) is found.
 *
 * To allow a call that really must reach the network, end the line holding
 * `.continue(` with a comment `// e2e-allow-continue: <reason>`.
 *
 * Run: node scripts/check-e2e-route-fallback.mjs
 * Or via npm: npm run check:e2e-route-fallback
 */

import * as fs from 'fs';
import * as path from 'path';
import { fileURLToPath } from 'url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const E2E_DIR = path.join(__dirname, '../e2e');
const ALLOW_MARKER = 'e2e-allow-continue';
/** A `.continue(` call on code with comments and strings blanked out. */
const CONTINUE_CALL = /\.\s*continue\s*\(/g;
/** The exemption: the marker, a colon and a reason with a letter or digit. */
const ALLOW_COMMENT = new RegExp(`${ALLOW_MARKER}:\\s*[^\\s]*[A-Za-z0-9]`);

/**
 * Split TypeScript source into code and comments.
 *
 * Returns the code with every comment and every string literal's text
 * replaced by spaces, so offsets and line numbers still match the file, plus
 * the text of the comments on each line, without their delimiters. The
 * `${}` parts of template literals are code and stay. A
 * hand-rolled scanner is enough: the E2E specs use no regex literals that
 * contain quotes or comment markers.
 */
function splitSource(source) {
  const out = [];
  /** @type {Map<number, string>} */
  const comments = new Map();
  let line = 1;
  let i = 0;
  const blank = (ch) => (ch === '\n' ? '\n' : ' ');
  const addComment = (text) => comments.set(line, `${comments.get(line) ?? ''} ${text}`);
  const skip = (count) => {
    for (let k = 0; k < count; k += 1) {
      if (source[i] === '\n') line += 1;
      out.push(blank(source[i]));
      i += 1;
    }
  };
  // Open `${` expressions in template literals: each entry counts the `{`
  // seen inside that expression, so its closing `}` resumes the template.
  const templateDepths = [];
  let inTemplate = false;

  while (i < source.length) {
    const ch = source[i];
    const next = source[i + 1];
    if (inTemplate) {
      if (ch === '\\') {
        skip(2);
      } else if (ch === '`') {
        inTemplate = false;
        skip(1);
      } else if (ch === '$' && next === '{') {
        templateDepths.push(0);
        inTemplate = false;
        out.push('$', '{');
        i += 2;
      } else {
        skip(1);
      }
    } else if (ch === '/' && next === '/') {
      const stop = source.indexOf('\n', i);
      const endAt = stop === -1 ? source.length : stop;
      addComment(source.slice(i + 2, endAt));
      skip(endAt - i);
    } else if (ch === '/' && next === '*') {
      const stop = source.indexOf('*/', i + 2);
      const endAt = stop === -1 ? source.length : stop + 2;
      const body = source.slice(i + 2, stop === -1 ? source.length : stop);
      // Credit each line of a block comment to the line it is on, so an
      // exemption only covers a call on that same line.
      body.split('\n').forEach((part, offset) => {
        const at = line + offset;
        comments.set(at, `${comments.get(at) ?? ''} ${part}`);
      });
      skip(endAt - i);
    } else if (ch === "'" || ch === '"') {
      skip(1);
      while (i < source.length && source[i] !== ch && source[i] !== '\n') {
        skip(source[i] === '\\' ? 2 : 1);
      }
      skip(1);
    } else if (ch === '`') {
      inTemplate = true;
      skip(1);
    } else if (templateDepths.length > 0 && ch === '{') {
      templateDepths[templateDepths.length - 1] += 1;
      out.push(ch);
      i += 1;
    } else if (templateDepths.length > 0 && ch === '}') {
      if (templateDepths[templateDepths.length - 1] === 0) {
        templateDepths.pop();
        inTemplate = true;
      } else {
        templateDepths[templateDepths.length - 1] -= 1;
      }
      out.push(ch);
      i += 1;
    } else {
      if (ch === '\n') line += 1;
      out.push(ch);
      i += 1;
    }
  }
  return { code: out.join(''), comments };
}

/** Collect every .ts file under a directory, recursively. */
function collectFiles(dir) {
  /** @type {string[]} */
  const found = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      found.push(...collectFiles(full));
    } else if (entry.name.endsWith('.ts')) {
      found.push(full);
    }
  }
  return found.sort();
}

/** 1-based line number of an offset in the text. */
function lineAt(text, offset) {
  let line = 1;
  for (let i = 0; i < offset; i += 1) if (text[i] === '\n') line += 1;
  return line;
}

const problems = [];
for (const file of collectFiles(E2E_DIR)) {
  const source = fs.readFileSync(file, 'utf8');
  const lines = source.split('\n');
  const { code, comments } = splitSource(source);
  for (const match of code.matchAll(CONTINUE_CALL)) {
    const line = lineAt(code, match.index);
    if (ALLOW_COMMENT.test(comments.get(line) ?? '')) continue;
    problems.push(`${path.relative(process.cwd(), file)}:${line}: ${lines[line - 1].trim()}`);
  }
}

if (problems.length > 0) {
  console.error('E2E route handlers must not send requests to the network:\n');
  for (const problem of problems) {
    console.error(`  ${problem}`);
  }
  console.error(
    '\nUse route.fallback() to pass the request to the next handler (the shared mocks,' +
      ' or the unmocked-request tracker).',
  );
  console.error(
    `If a call really must reach the network, end its line with "// ${ALLOW_MARKER}: <reason>".`,
  );
  process.exit(1);
}

console.log('No route.continue() calls in E2E route handlers.');
