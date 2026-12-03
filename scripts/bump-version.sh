#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# bump-version.sh — Update release metadata and generated API contracts
# Called by semantic-release via @semantic-release/exec
set -euo pipefail

VERSION="${1:-${NEXT_VERSION:-}}"
if [ -z "$VERSION" ]; then
  echo "Usage: bump-version.sh <version>" >&2
  exit 1
fi

# Validate semantic version format
if ! printf '%s' "$VERSION" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+(\-[a-zA-Z0-9.]+)?(\+[a-zA-Z0-9.]+)?$'; then
  echo "Error: '${VERSION}' is not a valid semantic version" >&2
  exit 1
fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# Release gate, first: every plugin pin must be a released tag whose commit is
# the pinned one, with a wheel published for every package, and the version
# floors must admit them. It writes hegemony-release.json (a release asset, see
# .releaserc.json) and fails the prepare step -- before anything is modified,
# committed or tagged -- when a pin is not release-ready.
echo "Building the release manifest for version ${VERSION}"
(cd "$REPO_ROOT" && python3 scripts/release/build-release-manifest.py build --version "$VERSION")

export_openapi() {
  # --all-extras: the OpenAPI export imports the API, whose notification/secret/
  # step SDKs live in the api/worker optional-dependency extras (not base/dev),
  # so a bare `uv run` would miss them (ModuleNotFoundError: hegemony_*_sdk).
  (cd "$REPO_ROOT" && uv run --all-extras python scripts/export-openapi.py) > "$REPO_ROOT/apps/api/openapi.json"
}

# Update pyproject.toml (portable sed -i for both Linux and macOS)
sed -i.bak "s/^version = \".*\"/version = \"${VERSION}\"/" "$REPO_ROOT/pyproject.toml" && rm -f "$REPO_ROOT/pyproject.toml.bak"

# Update framework-free runtime version metadata used by API/OpenAPI.
sed -i.bak "s/^__version__ = \".*\"/__version__ = \"${VERSION}\"/" "$REPO_ROOT/packages/core/version.py" && rm -f "$REPO_ROOT/packages/core/version.py.bak"

# Sync uv.lock so it reflects the new version
if command -v uv >/dev/null 2>&1; then
  (cd "$REPO_ROOT" && uv lock)
else
  echo "Error: uv is required to sync uv.lock during release" >&2
  exit 1
fi

# Update UI package.json (anchored to match only the top-level version field)
sed -i.bak 's/^  "version": ".*"/  "version": "'"${VERSION}"'"/' "$REPO_ROOT/apps/ui/package.json" && rm -f "$REPO_ROOT/apps/ui/package.json.bak"

# Update package-lock.json to keep lockfile version in sync. Only the root
# package's version changes, so the lockfile is edited in place rather than
# re-resolved: `npm install --package-lock-only` could move any other entry,
# and nothing else in the lockfile may change in a release commit.
if [ -f "$REPO_ROOT/apps/ui/package-lock.json" ]; then
    REPO_ROOT="$REPO_ROOT" VERSION="$VERSION" node - <<'JS'
const fs = require('fs');
const path = require('path');

const repoRoot = process.env.REPO_ROOT;
const version = process.env.VERSION;
const lockPath = path.join(repoRoot, 'apps/ui/package-lock.json');
const lock = JSON.parse(fs.readFileSync(lockPath, 'utf8'));

lock.version = version;
if (lock.packages && lock.packages['']) {
  lock.packages[''].version = version;
}

fs.writeFileSync(lockPath, `${JSON.stringify(lock, null, 2)}\n`);
JS
fi

# The bills of materials record the version of the platform they describe, read
# from pyproject.toml, which `uv lock` above has just rewritten. They are not
# committed: @semantic-release/github attaches sbom/ to the GitHub release, so
# each release carries the documents generated from its own sources. The
# released commit's date (in UTC) goes into metadata.timestamp, which BSI
# TR-03183-2 asks for; taking it from the commit rather than the clock keeps the
# documents reproducible from the tag.
echo "Generating the software bill of materials for version ${VERSION}"
SBOM_TIMESTAMP="$(cd "$REPO_ROOT" && TZ=UTC git show -s --format=%cd --date=format-local:%Y-%m-%dT%H:%M:%SZ HEAD)"
(cd "$REPO_ROOT" && python3 scripts/generate-sbom.py --timestamp "$SBOM_TIMESTAMP")

echo "Regenerating OpenAPI and UI API types for version ${VERSION}"
export_openapi
(cd "$REPO_ROOT" && npx --yes @stoplight/spectral-cli@6.15.0 lint apps/api/openapi.json --ruleset .spectral.yaml)
(cd "$REPO_ROOT/apps/ui" && npm ci)
(cd "$REPO_ROOT/apps/ui" && npm run generate:types)
(cd "$REPO_ROOT/apps/ui" && npm run check:contract-types)
(cd "$REPO_ROOT" && uv run --all-extras pytest tests/core/test_version_sync.py -q)

echo "Bumped version to ${VERSION} across package metadata, runtime metadata, OpenAPI, and generated UI types"
