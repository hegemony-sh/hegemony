#!/usr/bin/env node

// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Generate TypeScript types from OpenAPI spec
 *
 * This script reads the OpenAPI schema from apps/api/openapi.json and generates
 * TypeScript types to ensure UI types stay in sync with backend schemas.
 *
 * The API's openapi.json is the single source of truth. If the API schema changes,
 * run `task api:export-openapi` first to update the spec, then run this script.
 *
 * Usage:
 *   npm run generate:types
 *   task ui:regenerate-types-from-api
 */

import { execFile } from 'child_process';
import { promisify } from 'util';
import fs from 'fs/promises';
import path from 'path';
import { fileURLToPath } from 'url';

const execFileAsync = promisify(execFile);

const __dirname = path.dirname(fileURLToPath(import.meta.url));

// Both tools are devDependencies, so run the installed binaries directly:
// argv rather than a shell string keeps checkout paths containing spaces or
// shell metacharacters working, and going straight to node_modules/.bin skips
// npx resolution and the `.cmd` shim that plain execFile cannot spawn.
const binDirectory = path.join(__dirname, '../node_modules/.bin');
const openapiTypescript = path.join(binDirectory, 'openapi-typescript');
const oxfmt = path.join(binDirectory, 'oxfmt');
const OUTPUT_FILE = path.join(__dirname, '../src/api/generated/api-types.ts');
const DEFAULTS_FILE = path.join(__dirname, '../src/api/generated/api-defaults.ts');
const OPENAPI_SOURCE = path.join(__dirname, '../../api/openapi.json');

/**
 * Build a deterministic map of schema field defaults from the OpenAPI spec.
 *
 * openapi-typescript only preserves defaults as JSDoc `@default` comments, which
 * are not usable at runtime. This emits the same values as a real, importable
 * `as const` object so UI forms can seed their initial state from a single source
 * of truth instead of re-hardcoding the backend defaults.
 */
function buildDefaultsModule(spec) {
  const schemas = spec?.components?.schemas ?? {};
  const lines = [];

  for (const schemaName of Object.keys(schemas).sort()) {
    const schema = schemas[schemaName];
    const properties = schema?.properties;
    if (!properties || typeof properties !== 'object') continue;

    const entries = [];
    for (const propName of Object.keys(properties).sort()) {
      const prop = properties[propName];
      if (!prop || typeof prop !== 'object') continue;
      if (!Object.prototype.hasOwnProperty.call(prop, 'default')) continue;
      if (prop.default === null) continue;
      entries.push(`    ${JSON.stringify(propName)}: ${JSON.stringify(prop.default)},`);
    }

    if (entries.length === 0) continue;
    lines.push(`  ${JSON.stringify(schemaName)}: {`, ...entries, '  },');
  }

  return `// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * AUTO-GENERATED - DO NOT EDIT
 *
 * Field defaults extracted from the API's OpenAPI specification.
 * Run \`npm run generate:types\` to regenerate.
 *
 * Use these to seed UI form state instead of re-hardcoding backend defaults,
 * e.g. \`useState(apiDefaults.DeviceCreate.platform)\`.
 */
export const apiDefaults = {
${lines.join('\n')}
} as const;
`;
}

async function main() {
  console.log('🔄 Generating TypeScript types from OpenAPI...');

  // Ensure output directory exists
  await fs.mkdir(path.dirname(OUTPUT_FILE), { recursive: true });

  // Read from the API's openapi.json (single source of truth)
  console.log(`📄 Reading OpenAPI spec from: ${OPENAPI_SOURCE}`);

  try {
    await fs.access(OPENAPI_SOURCE);
  } catch {
    throw new Error(
      `OpenAPI spec not found at ${OPENAPI_SOURCE}. ` +
        `Run 'task api:export-openapi' first to generate it.`,
    );
  }

  const openApiJson = await fs.readFile(OPENAPI_SOURCE, 'utf-8');

  // Write temp file for openapi-typescript (it requires a file path)
  const tempFile = path.join(__dirname, '../.openapi-temp.json');
  await fs.writeFile(tempFile, openApiJson);

  try {
    // Run openapi-typescript
    console.log('⚙️  Running openapi-typescript...');
    const { stdout, stderr } = await execFileAsync(openapiTypescript, [
      tempFile,
      '-o',
      OUTPUT_FILE,
    ]);
    if (stdout) console.log(stdout);
    if (stderr) console.error(stderr);

    // Add header comment
    const generated = await fs.readFile(OUTPUT_FILE, 'utf-8');
    const withHeader = `// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * AUTO-GENERATED - DO NOT EDIT
 *
 * This file is generated from the API's OpenAPI specification.
 * Run \`npm run generate:types\` to regenerate.
 */

${generated}`;
    await fs.writeFile(OUTPUT_FILE, withHeader);

    // Format the generated file
    console.log('🎨 Formatting generated file...');
    await execFileAsync(oxfmt, [OUTPUT_FILE]);

    console.log(`✅ Generated: ${OUTPUT_FILE}`);

    // Emit the runtime defaults module derived from the same spec
    console.log('⚙️  Generating API field defaults...');
    const spec = JSON.parse(openApiJson);
    await fs.writeFile(DEFAULTS_FILE, buildDefaultsModule(spec));
    await execFileAsync(oxfmt, [DEFAULTS_FILE]);
    console.log(`✅ Generated: ${DEFAULTS_FILE}`);
  } finally {
    // Cleanup temp file
    await fs.unlink(tempFile).catch(() => {});
  }
}

main().catch((err) => {
  console.error('❌ Error:', err.message);
  process.exit(1);
});
