// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import fs from 'node:fs';
import path from 'node:path';

const uiRoot = process.cwd();
const inputDir = path.join(uiRoot, '.v8-coverage');
const outputDir = path.join(uiRoot, 'coverage');
const args = new Set(process.argv.slice(2));
const summaryOnly = args.has('--summary');
const htmlEnabled = args.has('--html') || !summaryOnly;

function normalizeUrlToFilePath(url) {
  try {
    const parsed = new URL(url);
    return parsed.pathname;
  } catch {
    return String(url || 'unknown');
  }
}

function getCoveredIntervals(entry) {
  const intervals = [];
  for (const fn of entry.functions || []) {
    for (const range of fn.ranges || []) {
      if (
        (range.count || 0) > 0 &&
        Number.isInteger(range.startOffset) &&
        Number.isInteger(range.endOffset)
      ) {
        intervals.push([range.startOffset, range.endOffset]);
      }
    }
  }
  return intervals;
}

function mergeIntervals(intervals) {
  if (intervals.length === 0) return [];
  intervals.sort((a, b) => a[0] - b[0]);
  const merged = [intervals[0]];

  for (let i = 1; i < intervals.length; i += 1) {
    const [start, end] = intervals[i];
    const last = merged[merged.length - 1];
    if (start <= last[1]) {
      last[1] = Math.max(last[1], end);
    } else {
      merged.push([start, end]);
    }
  }
  return merged;
}

function buildCoverageMask(length, intervals) {
  const mask = new Uint8Array(length);
  for (const [rawStart, rawEnd] of mergeIntervals(intervals)) {
    const start = Math.max(0, Math.min(length, rawStart));
    const end = Math.max(0, Math.min(length, rawEnd));
    for (let i = start; i < end; i += 1) {
      mask[i] = 1;
    }
  }
  return mask;
}

function countCovered(mask) {
  let total = 0;
  for (let i = 0; i < mask.length; i += 1) {
    total += mask[i];
  }
  return total;
}

function ensureDir(dir) {
  if (!fs.existsSync(dir)) {
    fs.mkdirSync(dir, { recursive: true });
  }
}

function toInlineJson(value) {
  return JSON.stringify(value)
    .replace(/</g, '\\u003c')
    .replace(/<\/script/gi, '<\\/script');
}

if (!fs.existsSync(inputDir)) {
  console.error('❌ No V8 coverage directory found (.v8-coverage).');
  process.exit(1);
}

const coverageFiles = fs
  .readdirSync(inputDir)
  .filter((f) => f.endsWith('.json'))
  .map((f) => path.join(inputDir, f));

if (coverageFiles.length === 0) {
  console.error('❌ No V8 coverage files found. Run: npm run test:e2e:coverage');
  process.exit(1);
}

const byFile = new Map();

for (const file of coverageFiles) {
  let entries;
  try {
    entries = JSON.parse(fs.readFileSync(file, 'utf8'));
  } catch {
    continue;
  }

  if (!Array.isArray(entries)) continue;

  for (const entry of entries) {
    const src = entry?.source;
    const url = entry?.url;
    if (!src || !url) continue;

    const filePath = normalizeUrlToFilePath(url);
    if (!filePath.includes('/src/') || filePath.includes('/node_modules/')) continue;

    const intervals = getCoveredIntervals(entry);
    if (src.length === 0) continue;

    const nextMask = buildCoverageMask(src.length, intervals);
    const existing = byFile.get(filePath);
    if (!existing) {
      byFile.set(filePath, { bytes: src.length, mask: nextMask });
      continue;
    }

    const len = Math.max(existing.mask.length, nextMask.length);
    if (existing.mask.length !== len) {
      const resized = new Uint8Array(len);
      resized.set(existing.mask);
      existing.mask = resized;
      existing.bytes = len;
    }

    for (let i = 0; i < nextMask.length; i += 1) {
      if (nextMask[i]) existing.mask[i] = 1;
    }
  }
}

if (byFile.size === 0) {
  console.error('❌ Coverage files loaded, but no app source files matched (/src/*).');
  process.exit(1);
}

let totalBytes = 0;
let totalCovered = 0;
const files = [];

for (const [filePath, data] of [...byFile.entries()].sort((a, b) => a[0].localeCompare(b[0]))) {
  const covered = countCovered(data.mask);
  totalBytes += data.bytes;
  totalCovered += covered;
  files.push({
    file: filePath,
    bytes: data.bytes,
    covered,
    pct: data.bytes ? (covered / data.bytes) * 100 : 0,
  });
}

const totalPct = totalBytes ? (totalCovered / totalBytes) * 100 : 0;

console.log('\nV8 coverage summary (app source):');
console.log(`Files: ${files.length}`);
console.log(`Total bytes: ${totalBytes}`);
console.log(`Covered bytes: ${totalCovered}`);
console.log(`Coverage: ${totalPct.toFixed(2)}%\n`);

for (const f of files.slice(0, 25)) {
  console.log(`${f.pct.toFixed(2).padStart(7)}%  ${f.file}`);
}
if (files.length > 25) {
  console.log(`... and ${files.length - 25} more files`);
}

ensureDir(outputDir);
const summary = {
  generatedAt: new Date().toISOString(),
  kind: 'v8-byte-coverage',
  total: {
    files: files.length,
    bytes: totalBytes,
    coveredBytes: totalCovered,
    pct: Number(totalPct.toFixed(2)),
  },
  files: files.map((f) => ({
    file: f.file,
    bytes: f.bytes,
    coveredBytes: f.covered,
    pct: Number(f.pct.toFixed(2)),
  })),
};

fs.writeFileSync(path.join(outputDir, 'coverage-summary.json'), JSON.stringify(summary, null, 2));

if (htmlEnabled) {
  const tableRowsData = files.map((f) => ({
    file: f.file,
    bytes: f.bytes,
    covered: f.covered,
    pct: Number(f.pct.toFixed(2)),
  }));
  const summaryData = {
    generatedAt: summary.generatedAt,
    files: summary.total.files,
    pct: summary.total.pct,
  };

  const html = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>UI E2E Coverage</title>
  <style>
    body { font-family: Inter, system-ui, -apple-system, Segoe UI, Roboto, sans-serif; margin: 24px; color: #111827; }
    h1 { margin: 0 0 8px 0; }
    .muted { color: #6b7280; margin-bottom: 20px; }
    table { border-collapse: collapse; width: 100%; font-size: 14px; }
    th, td { border: 1px solid #e5e7eb; padding: 8px 10px; }
    th { background: #f9fafb; text-align: left; }
    tr:nth-child(even) { background: #fcfcfd; }
  </style>
</head>
<body>
  <h1>UI E2E Coverage</h1>
  <p class="muted" id="coverage-meta"></p>
  <table>
    <thead>
      <tr><th>File</th><th>Bytes</th><th>Covered Bytes</th><th>Coverage</th></tr>
    </thead>
    <tbody id="coverage-rows"></tbody>
  </table>
  <script>
    const summaryData = ${toInlineJson(summaryData)};
    const tableRowsData = ${toInlineJson(tableRowsData)};

    const metaEl = document.getElementById('coverage-meta');
    metaEl.textContent =
      'Generated: ' +
      summaryData.generatedAt +
      ' · Files: ' +
      summaryData.files +
      ' · Coverage: ' +
      summaryData.pct +
      '%';

    const tbody = document.getElementById('coverage-rows');
    for (const row of tableRowsData) {
      const tr = document.createElement('tr');

      const tdFile = document.createElement('td');
      tdFile.textContent = row.file;
      tr.appendChild(tdFile);

      const tdBytes = document.createElement('td');
      tdBytes.style.textAlign = 'right';
      tdBytes.textContent = String(row.bytes);
      tr.appendChild(tdBytes);

      const tdCovered = document.createElement('td');
      tdCovered.style.textAlign = 'right';
      tdCovered.textContent = String(row.covered);
      tr.appendChild(tdCovered);

      const tdPct = document.createElement('td');
      tdPct.style.textAlign = 'right';
      tdPct.textContent = String(row.pct) + '%';
      tr.appendChild(tdPct);

      tbody.appendChild(tr);
    }
  </script>
</body>
</html>`;

  fs.writeFileSync(path.join(outputDir, 'index.html'), html);
}
