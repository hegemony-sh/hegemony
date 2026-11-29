// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

const SEVERITY_RANK = {
  info: 0,
  low: 1,
  moderate: 2,
  high: 3,
  critical: 4,
};

export const REACT_ROUTER_RSC_ADVISORY = 'https://github.com/advisories/GHSA-qwww-vcr4-c8h2';
export const REACT_ROUTER_MAINTAINER_ADVISORY =
  'https://github.com/remix-run/react-router/security/advisories/GHSA-qwww-vcr4-c8h2';
export const BRACES_NESTED_PATTERN_ADVISORY = 'https://github.com/advisories/GHSA-vfj7-8cjw-p6xm';
export const PICOMATCH_EXTGLOB_ADVISORY = 'https://github.com/advisories/GHSA-fc5q-39xc-vjpf';

/**
 * Advisories in a development-only package that no release fixes yet: each is
 * allowed only while every locked copy of its package is a development
 * dependency, so nothing in the UI bundle runs it.
 */
const DEVELOPMENT_ONLY_ADVISORIES = [
  { packageName: 'braces', source: 1240992, url: BRACES_NESTED_PATTERN_ADVISORY },
  { packageName: 'picomatch', source: 1247710, url: PICOMATCH_EXTGLOB_ADVISORY },
];

/**
 * Why each advisory the policy allows is allowed; audit-ci.mjs prints the
 * reason whenever the advisory shows up.
 */
export const ALLOWED_ADVISORY_REASONS = {
  [REACT_ROUTER_RSC_ADVISORY]:
    'allowed only because the locked React Router packages are vendor-patched 7.18.2+ releases ' +
    `(maintainer advisory: ${REACT_ROUTER_MAINTAINER_ADVISORY}).`,
  [BRACES_NESTED_PATTERN_ADVISORY]:
    'allowed since 2026-10-05 only while every locked copy of braces is a development dependency ' +
    '(stylelint and the Tailwind lint plugins reach it through micromatch and fast-glob), so nothing ' +
    'in the UI bundle runs it. No braces release fixes it yet; remove this exception once one does.',
  [PICOMATCH_EXTGLOB_ADVISORY]:
    'allowed since 2026-11-17 only while every locked copy of picomatch is a development dependency ' +
    '(vite, stylelint and the lint plugins reach it through tinyglobby, fdir and micromatch), so ' +
    'nothing in the UI bundle runs it. No picomatch release fixes it yet (4.0.7 is the newest and ' +
    'is affected); remove this exception once one does.',
};

/**
 * Whether every locked copy of a package is a development dependency.
 *
 * `nodes` are the install paths npm audit reports for the package
 * (`node_modules/braces`, and any nested copy); `lockfilePackages` is the
 * lockfile's `packages` map, where npm marks a package `dev: true` when only
 * development dependencies reach it.
 */
export function isDevelopmentOnly(nodes, lockfilePackages) {
  return (
    Array.isArray(nodes) &&
    nodes.length > 0 &&
    nodes.every((node) => lockfilePackages?.[node]?.dev === true)
  );
}

/**
 * React Router's maintainers list 7.18.2 as patched for this advisory, while
 * the npm advisory currently marks every 7.x release as vulnerable.
 */
export function isPatchedReactRouterVersion(version) {
  const match = /^(\d+)\.(\d+)\.(\d+)$/.exec(version ?? '');
  if (!match) {
    return false;
  }

  const [, major, minor, patch] = match.map(Number);
  return major === 7 && (minor > 18 || (minor === 18 && patch >= 2));
}

export function isExpectedAuditExitStatus(status) {
  return status === 0 || status === 1;
}

function isAllowedAdvisory(
  packageName,
  vulnerability,
  advisory,
  installedVersions,
  lockfilePackages,
) {
  if (packageName === 'react-router') {
    return (
      advisory.source === 1124282 &&
      advisory.name === 'react-router' &&
      advisory.dependency === 'react-router' &&
      advisory.url === REACT_ROUTER_RSC_ADVISORY &&
      isPatchedReactRouterVersion(installedVersions['react-router']) &&
      isPatchedReactRouterVersion(installedVersions['react-router-dom'])
    );
  }
  return DEVELOPMENT_ONLY_ADVISORIES.some(
    (allowed) =>
      packageName === allowed.packageName &&
      advisory.source === allowed.source &&
      advisory.name === allowed.packageName &&
      advisory.dependency === allowed.packageName &&
      advisory.url === allowed.url &&
      isDevelopmentOnly(vulnerability.nodes, lockfilePackages),
  );
}

/**
 * Split npm audit's findings at or above `minimumSeverity` into allowed and blocked.
 *
 * `installedVersions` maps a package to its locked version and
 * `lockfilePackages` is the lockfile's `packages` map; the allowances read
 * them. A package is allowed only when everything it is vulnerable through
 * is an allowed advisory or another allowed package. `allowedAdvisories`
 * lists the advisories that let the allowed packages through.
 */
export function evaluateAudit(
  report,
  installedVersions,
  minimumSeverity = 'high',
  lockfilePackages = {},
) {
  const vulnerabilities = report.vulnerabilities ?? {};
  const threshold = SEVERITY_RANK[minimumSeverity];
  if (threshold === undefined) {
    throw new Error(`Unknown minimum audit severity: ${minimumSeverity}`);
  }

  const resolutionCache = new Map();

  function isAllowedPackage(packageName, ancestors = new Set()) {
    if (resolutionCache.has(packageName)) {
      return resolutionCache.get(packageName);
    }

    const vulnerability = vulnerabilities[packageName];
    if (!vulnerability || ancestors.has(packageName)) {
      return false;
    }

    const nextAncestors = new Set(ancestors).add(packageName);
    const allowed =
      Array.isArray(vulnerability.via) &&
      vulnerability.via.length > 0 &&
      vulnerability.via.every((via) =>
        typeof via === 'string'
          ? isAllowedPackage(via, nextAncestors)
          : isAllowedAdvisory(packageName, vulnerability, via, installedVersions, lockfilePackages),
      );

    resolutionCache.set(packageName, allowed);
    return allowed;
  }

  const relevantPackages = Object.keys(vulnerabilities).filter(
    (packageName) =>
      (SEVERITY_RANK[vulnerabilities[packageName].severity] ?? Number.POSITIVE_INFINITY) >=
      threshold,
  );

  const allowed = relevantPackages.filter((packageName) => isAllowedPackage(packageName));
  const allowedAdvisories = [
    ...new Set(
      allowed.flatMap((packageName) =>
        (vulnerabilities[packageName].via ?? [])
          .filter((via) => typeof via !== 'string')
          .map((via) => via.url),
      ),
    ),
  ];
  return {
    allowed,
    blocked: relevantPackages.filter((packageName) => !isAllowedPackage(packageName)),
    allowedAdvisories,
  };
}
