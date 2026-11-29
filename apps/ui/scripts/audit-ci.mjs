#!/usr/bin/env node

// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  ALLOWED_ADVISORY_REASONS,
  evaluateAudit,
  isExpectedAuditExitStatus,
} from './audit-policy.mjs';

const uiDirectory = join(dirname(fileURLToPath(import.meta.url)), '..');
const lockfile = JSON.parse(readFileSync(join(uiDirectory, 'package-lock.json'), 'utf8'));
const installedVersions = {
  'react-router': lockfile.packages?.['node_modules/react-router']?.version,
  'react-router-dom': lockfile.packages?.['node_modules/react-router-dom']?.version,
};

const npmCommand = process.platform === 'win32' ? 'npm.cmd' : 'npm';
const audit = spawnSync(npmCommand, ['audit', '--json', '--audit-level=high'], {
  cwd: uiDirectory,
  encoding: 'utf8',
});

if (audit.error) {
  console.error(`Unable to run npm audit: ${audit.error.message}`);
  process.exit(1);
}

if (!isExpectedAuditExitStatus(audit.status)) {
  const termination = audit.signal ? `signal ${audit.signal}` : `status ${audit.status}`;
  console.error(`npm audit terminated unexpectedly with ${termination}.`);
  if (audit.stderr) {
    console.error(audit.stderr.trim());
  }
  process.exit(1);
}

let report;
try {
  report = JSON.parse(audit.stdout);
} catch {
  console.error('npm audit did not return a valid JSON report.');
  if (audit.stderr) {
    console.error(audit.stderr.trim());
  }
  process.exit(1);
}

if (report.error || report.auditReportVersion !== 2 || !report.vulnerabilities) {
  console.error('npm audit could not produce a supported vulnerability report.');
  console.error(JSON.stringify(report.error ?? report, null, 2));
  process.exit(1);
}

const result = evaluateAudit(report, installedVersions, 'high', lockfile.packages ?? {});

if (result.blocked.length > 0) {
  console.error(`npm audit found high/critical vulnerabilities in: ${result.blocked.join(', ')}`);

  for (const packageName of result.blocked) {
    const vulnerability = report.vulnerabilities[packageName];
    for (const via of vulnerability.via ?? []) {
      if (typeof via !== 'string') {
        console.error(`- [${via.severity}] ${packageName}: ${via.title} (${via.url})`);
      }
    }
  }

  process.exit(1);
}

if (result.allowed.length > 0) {
  console.warn(`npm audit reported ${result.allowed.join(', ')} through allowed advisories:`);
  for (const url of result.allowedAdvisories) {
    console.warn(`- ${url}: ${ALLOWED_ADVISORY_REASONS[url]}`);
  }
  console.warn('All other high/critical findings still fail CI.');
} else {
  console.log('npm audit found no high or critical vulnerabilities.');
}
