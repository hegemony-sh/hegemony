// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import assert from 'node:assert/strict';
import test from 'node:test';

import {
  ALLOWED_ADVISORY_REASONS,
  BRACES_NESTED_PATTERN_ADVISORY,
  PICOMATCH_EXTGLOB_ADVISORY,
  evaluateAudit,
  isDevelopmentOnly,
  isExpectedAuditExitStatus,
  REACT_ROUTER_RSC_ADVISORY,
} from './audit-policy.mjs';

function routerReport() {
  return {
    vulnerabilities: {
      'react-router': {
        severity: 'high',
        via: [
          {
            source: 1124282,
            name: 'react-router',
            dependency: 'react-router',
            severity: 'high',
            title: 'React Router RSC CSRF bypass',
            url: REACT_ROUTER_RSC_ADVISORY,
          },
        ],
      },
      'react-router-dom': {
        severity: 'high',
        via: ['react-router'],
      },
    },
  };
}

test('allows the stale React Router advisory for vendor-patched 7.x releases', () => {
  const result = evaluateAudit(routerReport(), {
    'react-router': '7.18.2',
    'react-router-dom': '7.18.2',
  });

  assert.deepEqual(result.blocked, []);
  assert.deepEqual(result.allowed, ['react-router', 'react-router-dom']);
  assert.deepEqual(result.allowedAdvisories, [REACT_ROUTER_RSC_ADVISORY]);
});

test('blocks the React Router advisory below the vendor-patched version', () => {
  const result = evaluateAudit(routerReport(), {
    'react-router': '7.18.1',
    'react-router-dom': '7.18.1',
  });

  assert.deepEqual(result.blocked, ['react-router', 'react-router-dom']);
});

test('blocks any unrelated high-severity advisory', () => {
  const report = routerReport();
  report.vulnerabilities['other-package'] = {
    severity: 'high',
    via: [
      {
        source: 9999999,
        name: 'other-package',
        dependency: 'other-package',
        severity: 'high',
        title: 'Unrelated vulnerability',
        url: 'https://github.com/advisories/GHSA-xxxx-yyyy-zzzz',
      },
    ],
  };

  const result = evaluateAudit(report, {
    'react-router': '7.18.2',
    'react-router-dom': '7.18.2',
  });

  assert.deepEqual(result.blocked, ['other-package']);
});

test('blocks a high-severity meta-vulnerability backed by a moderate finding', () => {
  const report = {
    vulnerabilities: {
      parent: {
        severity: 'high',
        via: ['child'],
      },
      child: {
        severity: 'moderate',
        via: [
          {
            source: 9999999,
            name: 'child',
            dependency: 'child',
            severity: 'moderate',
            title: 'Unrelated vulnerability',
            url: 'https://github.com/advisories/GHSA-xxxx-yyyy-zzzz',
          },
        ],
      },
    },
  };

  assert.deepEqual(evaluateAudit(report, {}).blocked, ['parent']);
});

test('ignores findings below the configured high severity threshold', () => {
  const report = {
    vulnerabilities: {
      'moderate-package': {
        severity: 'moderate',
        via: [],
      },
    },
  };

  assert.deepEqual(evaluateAudit(report, {}).blocked, []);
});

test('accepts only normal npm audit exit statuses', () => {
  assert.equal(isExpectedAuditExitStatus(0), true);
  assert.equal(isExpectedAuditExitStatus(1), true);
  assert.equal(isExpectedAuditExitStatus(2), false);
  assert.equal(isExpectedAuditExitStatus(null), false);
});

// The braces chain as npm audit reports it: braces carries the advisory, and
// every package above it is vulnerable only through it.
function bracesReport() {
  return {
    vulnerabilities: {
      braces: {
        severity: 'high',
        nodes: ['node_modules/braces'],
        via: [
          {
            source: 1240992,
            name: 'braces',
            dependency: 'braces',
            severity: 'high',
            title: 'braces vulnerable to stack-exhaustion denial of service',
            url: BRACES_NESTED_PATTERN_ADVISORY,
            range: '<=3.0.3',
          },
        ],
      },
      micromatch: { severity: 'high', nodes: ['node_modules/micromatch'], via: ['braces'] },
      'fast-glob': { severity: 'high', nodes: ['node_modules/fast-glob'], via: ['micromatch'] },
      stylelint: {
        severity: 'high',
        nodes: ['node_modules/stylelint'],
        via: ['fast-glob', 'micromatch'],
      },
    },
  };
}

function devLockfile(overrides = {}) {
  return {
    'node_modules/braces': { version: '3.0.3', dev: true },
    'node_modules/micromatch': { version: '4.0.8', dev: true },
    'node_modules/fast-glob': { version: '3.3.3', dev: true },
    'node_modules/stylelint': { version: '17.1.0', dev: true },
    ...overrides,
  };
}

test('allows the braces advisory while every copy of braces is a dev dependency', () => {
  const result = evaluateAudit(bracesReport(), {}, 'high', devLockfile());

  assert.deepEqual(result.blocked, []);
  assert.deepEqual(result.allowed, ['braces', 'micromatch', 'fast-glob', 'stylelint']);
  assert.deepEqual(result.allowedAdvisories, [BRACES_NESTED_PATTERN_ADVISORY]);
  assert.match(ALLOWED_ADVISORY_REASONS[BRACES_NESTED_PATTERN_ADVISORY], /development dependency/);
});

test('blocks the braces advisory once a production dependency reaches braces', () => {
  const lockfile = devLockfile({ 'node_modules/braces': { version: '3.0.3' } });

  const result = evaluateAudit(bracesReport(), {}, 'high', lockfile);

  assert.deepEqual(result.blocked, ['braces', 'micromatch', 'fast-glob', 'stylelint']);
  assert.deepEqual(result.allowedAdvisories, []);
});

test('blocks the braces advisory when any nested copy of braces is not dev-only', () => {
  const report = bracesReport();
  report.vulnerabilities.braces.nodes = [
    'node_modules/braces',
    'node_modules/some-runtime-package/node_modules/braces',
  ];

  const result = evaluateAudit(report, {}, 'high', devLockfile());

  assert.ok(result.blocked.includes('braces'));
});

test('blocks the braces advisory without lockfile information', () => {
  assert.ok(evaluateAudit(bracesReport(), {}).blocked.includes('braces'));
});

test('blocks another advisory against braces', () => {
  const report = bracesReport();
  report.vulnerabilities.braces.via[0] = {
    ...report.vulnerabilities.braces.via[0],
    source: 9999999,
    url: 'https://github.com/advisories/GHSA-xxxx-yyyy-zzzz',
  };

  const result = evaluateAudit(report, {}, 'high', devLockfile());

  assert.ok(result.blocked.includes('braces'));
});

test('blocks a dev-only package that is also vulnerable through its own advisory', () => {
  const report = bracesReport();
  report.vulnerabilities.stylelint.via.push({
    source: 9999999,
    name: 'stylelint',
    dependency: 'stylelint',
    severity: 'high',
    title: 'Unrelated vulnerability',
    url: 'https://github.com/advisories/GHSA-xxxx-yyyy-zzzz',
  });

  const result = evaluateAudit(report, {}, 'high', devLockfile());

  assert.deepEqual(result.blocked, ['stylelint']);
  assert.deepEqual(result.allowed, ['braces', 'micromatch', 'fast-glob']);
});

test('reads dev-only from every install path npm audit reports', () => {
  const lockfile = devLockfile();
  assert.equal(isDevelopmentOnly(['node_modules/braces'], lockfile), true);
  assert.equal(
    isDevelopmentOnly(['node_modules/braces', 'node_modules/x/node_modules/braces'], lockfile),
    false,
  );
  assert.equal(isDevelopmentOnly([], lockfile), false);
  assert.equal(isDevelopmentOnly(undefined, lockfile), false);
});

// The picomatch chain as npm audit reports it: one copy under micromatch, one at the top.
function picomatchReport() {
  return {
    vulnerabilities: {
      picomatch: {
        severity: 'high',
        nodes: ['node_modules/micromatch/node_modules/picomatch', 'node_modules/picomatch'],
        via: [
          {
            source: 1247710,
            name: 'picomatch',
            dependency: 'picomatch',
            severity: 'high',
            title: 'picomatch vulnerable to ReDoS through single-branch repeated extglobs',
            url: PICOMATCH_EXTGLOB_ADVISORY,
            range: '<=4.0.7',
          },
        ],
      },
      tinyglobby: { severity: 'high', nodes: ['node_modules/tinyglobby'], via: ['picomatch'] },
      vite: { severity: 'high', nodes: ['node_modules/vite'], via: ['picomatch', 'tinyglobby'] },
    },
  };
}

function picomatchLockfile(overrides = {}) {
  return {
    'node_modules/picomatch': { version: '4.0.7', dev: true },
    'node_modules/micromatch/node_modules/picomatch': { version: '2.3.2', dev: true },
    'node_modules/tinyglobby': { version: '0.2.17', dev: true },
    'node_modules/vite': { version: '8.1.6', dev: true },
    ...overrides,
  };
}

test('allows the picomatch advisory while every copy of picomatch is a dev dependency', () => {
  const result = evaluateAudit(picomatchReport(), {}, 'high', picomatchLockfile());

  assert.deepEqual(result.blocked, []);
  assert.deepEqual(result.allowed, ['picomatch', 'tinyglobby', 'vite']);
  assert.deepEqual(result.allowedAdvisories, [PICOMATCH_EXTGLOB_ADVISORY]);
  assert.match(ALLOWED_ADVISORY_REASONS[PICOMATCH_EXTGLOB_ADVISORY], /development dependency/);
});

test('blocks the picomatch advisory once a production dependency reaches any copy', () => {
  const lockfile = picomatchLockfile({ 'node_modules/picomatch': { version: '4.0.7' } });

  const result = evaluateAudit(picomatchReport(), {}, 'high', lockfile);

  assert.deepEqual(result.blocked, ['picomatch', 'tinyglobby', 'vite']);
  assert.deepEqual(result.allowedAdvisories, []);
});
