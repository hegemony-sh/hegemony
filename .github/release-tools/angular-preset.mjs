// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

// conventional-changelog-angular, as installed here by `npm ci` with the rest
// of the release tooling. scripts/release/changelog-preset.mjs imports it
// through this file: Node resolves a bare import from the importing file's
// directory upwards, and from scripts/release/ that never reaches
// .github/release-tools/node_modules.
export { default } from "conventional-changelog-angular";
