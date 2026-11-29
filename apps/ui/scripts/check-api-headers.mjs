#!/usr/bin/env node

// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Script to verify all API fetch calls include Authorization headers.
 *
 * This script parses the API client and ensures all fetch() calls to API_BASE
 * include `headers: createHeaders()` to include the Authorization header.
 *
 * Run: node scripts/check-api-headers.mjs
 * Or via npm: npm run check:api-headers
 */

import * as fs from 'fs';
import * as path from 'path';
import { fileURLToPath } from 'url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const CLIENT_PATH = path.join(__dirname, '../src/api/client.ts');

function checkApiHeaders() {
  const content = fs.readFileSync(CLIENT_PATH, 'utf-8');
  const lines = content.split('\n');

  /** @type {Array<{lineNumber: number, line: string, hasHeaders: boolean, functionName: string | null}>} */
  const fetchCalls = [];
  let currentFunction = null;
  let inFetchBlock = false;
  let fetchStartLine = 0;
  let fetchLine = '';
  let hasHeaders = false;
  let braceCount = 0;

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const lineNum = i + 1;

    // Track current function name
    const funcMatch = line.match(/^export\s+async\s+function\s+(\w+)/);
    if (funcMatch) {
      currentFunction = funcMatch[1];
    }

    // Detect start of fetch call to API_BASE
    if (line.includes('await fetch(`${API_BASE}')) {
      inFetchBlock = true;
      fetchStartLine = lineNum;
      fetchLine = line.trim();
      hasHeaders = line.includes('headers:'); // Check on same line
      braceCount = 0; // Reset to 0, will be incremented in the general per-line update
    }

    // Track braces and headers within fetch block
    if (inFetchBlock) {
      if (line.includes('headers:')) {
        hasHeaders = true;
      }
      braceCount += (line.match(/{/g) || []).length - (line.match(/}/g) || []).length;

      // End of fetch call (closing brace and parenthesis)
      if (line.includes('});') || (braceCount <= 0 && line.includes(')'))) {
        fetchCalls.push({
          lineNumber: fetchStartLine,
          line: fetchLine,
          hasHeaders,
          functionName: currentFunction,
        });
        inFetchBlock = false;
      }
    }
  }

  // Report missing headers
  const missingHeaders = fetchCalls.filter((f) => !f.hasHeaders);

  if (missingHeaders.length > 0) {
    console.error('\n❌ Found API fetch calls without Authorization headers:\n');
    for (const call of missingHeaders) {
      console.error(`  Line ${call.lineNumber}: ${call.functionName || 'unknown'}()`);
      console.error(`    ${call.line}`);
      console.error('    ⚠️  Missing: headers: createHeaders()\n');
    }
    console.error(`\nTotal: ${missingHeaders.length} fetch call(s) missing headers.\n`);
    console.error(
      'Fix by adding `headers: createHeaders()` or `headers: createHeaders("application/json")` to each fetch call.\n',
    );
    process.exit(1);
  }

  console.log(`\n✅ All ${fetchCalls.length} API fetch calls include Authorization headers.\n`);
  process.exit(0);
}

checkApiHeaders();
