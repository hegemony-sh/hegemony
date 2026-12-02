#!/usr/bin/env bash

# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

# sign-assets.sh — Sign every file the GitHub release will carry
#
# Runs in semantic-release's prepare step, right after bump-version.sh has
# written hegemony-release.json and the bills of materials, and before the
# release commit, the tag or the release exist. For each asset it writes a
# Sigstore bundle beside it (<file>.sigstore.json): a keyless signature whose
# certificate names release.yml and the branch it ran for, recorded in the
# public Rekor log. .releaserc.json uploads each bundle next to its file.
#
# A failure stops the release before anything is committed, tagged or
# published, so no release carries a file without its signature.
#
# Needs cosign on PATH and a GitHub Actions OIDC token (`id-token: write`).
# Verify a downloaded asset with:
#   cosign verify-blob --bundle FILE.sigstore.json \
#     --certificate-identity-regexp '^https://github\.com/hegemony-sh/hegemony/\.github/workflows/release\.yml@refs/heads/(main|next|[0-9]+\.x)$' \
#     --certificate-oidc-issuer https://token.actions.githubusercontent.com FILE

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"

command -v cosign >/dev/null || { echo "sign-assets.sh: cosign is not installed" >&2; exit 1; }

shopt -s nullglob
assets=(hegemony-release.json sbom/*.cdx.json sbom/*.cbom.json sbom/README.md)
shopt -u nullglob

# Every asset .releaserc.json uploads must exist: an asset missing here would
# be missing from the release too, and so would its signature.
for required in hegemony-release.json sbom/README.md; do
  [ -f "$required" ] || { echo "sign-assets.sh: $required is missing" >&2; exit 1; }
done
if ! compgen -G "sbom/*.cdx.json" >/dev/null; then
  echo "sign-assets.sh: no sbom/*.cdx.json to sign" >&2
  exit 1
fi

for asset in "${assets[@]}"; do
  echo "Signing ${asset}"
  cosign sign-blob --yes --bundle "${asset}.sigstore.json" "${asset}" >/dev/null
done
echo "Signed ${#assets[@]} release assets"
