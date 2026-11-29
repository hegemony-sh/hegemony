#!/usr/bin/env node

// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Script to verify contract.ts only re-exports types from the generated api-types.ts.
 *
 * Manual `export interface` or `export type X = { ... }` inline definitions drift
 * from the OpenAPI-generated types over time. This script ensures all exported types
 * in contract.ts are `components['schemas']` re-exports.
 *
 * To allow a UI-only type that intentionally doesn't come from the API schema,
 * add a comment containing `@contract-manual` on the line before the declaration:
 *
 *   // UI-only: Typed metrics structure @contract-manual
 *   export interface MonitorSampleMetrics { ... }
 *
 * Run: node scripts/check-contract-types.mjs
 * Or via npm: npm run check:contract-types
 */

import * as fs from 'fs';
import * as path from 'path';
import { fileURLToPath } from 'url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const CONTRACT_PATH = path.join(__dirname, '../src/api/contract.ts');

function checkContractTypes() {
  const content = fs.readFileSync(CONTRACT_PATH, 'utf-8');
  const lines = content.split('\n');

  /** @type {Array<{lineNumber: number, line: string, name: string}>} */
  const violations = [];

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const lineNum = i + 1;

    // Check if previous line has @contract-manual opt-out
    const prevLine = i > 0 ? lines[i - 1] : '';
    if (prevLine.includes('@contract-manual')) {
      continue;
    }

    // Detect `export interface Foo {` — should be `export type Foo = components[...]`
    const ifaceMatch = line.match(/^export\s+interface\s+(\w+)/);
    if (ifaceMatch) {
      violations.push({ lineNumber: lineNum, line: line.trim(), name: ifaceMatch[1] });
    }

    // Detect `export type Foo = {` (inline object type, NOT a re-export)
    const inlineTypeMatch = line.match(/^export\s+type\s+(\w+)\s*=\s*\{/);
    if (inlineTypeMatch) {
      violations.push({ lineNumber: lineNum, line: line.trim(), name: inlineTypeMatch[1] });
    }
  }

  if (violations.length > 0) {
    console.error('\n❌ Found manually defined types in contract.ts:\n');
    for (const v of violations) {
      console.error(`  Line ${v.lineNumber}: ${v.name}`);
      console.error(`    ${v.line}`);
      console.error(
        `    ⚠️  Should be: export type ${v.name} = components['schemas']['${v.name}'];`,
      );
      console.error(
        `    💡 If this is a UI-only type, add // @contract-manual on the line before.\n`,
      );
    }
    console.error(
      `Found ${violations.length} manually defined type(s). All exported types in contract.ts\n` +
        `should be re-exports from the generated api-types.ts via components['schemas'].\n` +
        `Run \`task api:regenerate\` if the schema is missing, then update contract.ts.\n`,
    );
    process.exit(1);
  }

  console.log(
    `✅ contract.ts: all exported types are components['schemas'] re-exports (or @contract-manual)`,
  );
}

checkContractTypes();
