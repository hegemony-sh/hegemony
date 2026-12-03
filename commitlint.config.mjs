// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

// Conventional Commits — commitlint configuration
// Docs: https://commitlint.js.org/reference/configuration.html
//
// JavaScript rather than YAML because `ignores` only accepts predicate
// functions, which YAML cannot express. See the ignores entry below.
//
// .mjs specifically: wagoid/commitlint-github-action rejects a .js configFile
// outright ("`.js` extension is not allowed for the `configFile`, please use
// .mjs instead"), so this is ESM rather than CommonJS.

// The official SemVer 2.0.0 grammar from semver.org, with its capture groups
// made non-capturing. Spelled out in full rather than approximated: `\d+`
// would admit leading zeros (01.2.3, 1.2.3-01), which are not valid versions
// and which semantic-release therefore never emits.
//
// .releaserc.json releases from main and N.x maintenance branches, none of them
// a prerelease branch, so nextRelease.version is always a plain x.y.z today and
// the prerelease/build branches are unreachable. They
// are here so that adding a prerelease branch later cannot silently stop the
// pattern matching and re-expose the release commit to the body-max-line-length
// failure this config exists to prevent.
const SEMVER =
  /(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*)?(?:\+[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?/
    .source;

// The @semantic-release/git message template from .releaserc.json, exactly.
// Release commits up to 1.0.0-rc.25 also ended in ` [skip ci]`; the template
// dropped it so that release commits, and the promotion pull requests that end
// on one, run CI. Those older commits stay in history, so both forms match.
const RELEASE_COMMIT = new RegExp(`^chore\\(release\\): ${SEMVER}(?: \\[skip ci\\])?$`);

// Dependabot writes its own commit message and cannot be told to wrap it. Its
// first body line links the package by name, so a long package name runs past
// body-max-line-length (postcss-selector-parser reaches 104 characters).
//
// Skip a commit only when the whole message has Dependabot's shape: its subject
// (`Bump ...`, or `<type>(deps): Bump ...` once it copies the repository's
// Conventional Commits style), its `updated-dependencies:` block, and its
// sign-off as the last line and the only one. Text quoted from a Dependabot
// commit into a person's commit does not end that commit alone: the DCO puts
// the person's own sign-off after it, so their commit is still linted.
const DEPENDABOT_SUBJECT = /^(?:[a-z]+\(deps(?:-dev)?\): )?[Bb]ump \S/;
const DEPENDABOT_SIGNOFF = "Signed-off-by: dependabot[bot] <support@github.com>";
// Git reads a trailer's name in any case, so count `signed-off-by:` too.
const SIGNOFF_TRAILER = /^signed-off-by\s*:/i;
const DEPENDENCY_ENTRY = /^- dependency-name: \S/;

function isDependabotCommit(message) {
  const lines = message.trimEnd().split(/\r?\n/);
  const signOffs = lines.filter((line) => SIGNOFF_TRAILER.test(line));
  // The block lists at least one dependency; a bare heading is not Dependabot's.
  const metadata = lines.indexOf("updated-dependencies:");
  return (
    DEPENDABOT_SUBJECT.test(lines[0]) &&
    metadata !== -1 &&
    DEPENDENCY_ENTRY.test(lines[metadata + 1] ?? "") &&
    signOffs.length === 1 &&
    lines.at(-1) === DEPENDABOT_SIGNOFF
  );
}

// Scopes are free-form, so nobody has to look up a list: one or more
// comma-separated names (api, tf-state, api,ui), each lower-case letters,
// digits and single dashes, at most SCOPE_MAX_LENGTH characters. A fixed list
// kept rejecting new areas (openbao, tf-state, sbom) and sending authors to
// reword and force-push; CONTRIBUTING.md lists the common ones as guidance.
const SCOPE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const SCOPE_MAX_LENGTH = 20;

function scopeFormat({ scope }) {
  if (!scope) {
    return [true];
  }
  const bad = scope
    .split(",")
    .filter((name) => !SCOPE.test(name) || name.length > SCOPE_MAX_LENGTH);
  return [
    bad.length === 0,
    `scope names must be lower-case letters, digits and single dashes, at most ` +
      `${SCOPE_MAX_LENGTH} characters, comma-separated without spaces ` +
      `(e.g. api, tf-state, api,ui); not: ${bad.map((name) => JSON.stringify(name)).join(", ")}`,
  ];
}

export default {
  extends: ["@commitlint/config-conventional"],

  plugins: [{ rules: { "scope-format": scopeFormat } }],

  // semantic-release commits the generated CHANGELOG as the body of its own
  // release commit, whose lines can run far past body-max-line-length. That
  // commit lands already tagged and released, so it cannot be reworded — yet a
  // PR that carries it (a backport from an LTS line, say) has CI lint it, and
  // fail. Every such PR would fail the same way.
  //
  // Why it isn't already handled: commitlint's built-in defaultIgnores skip a
  // bare version-bump subject, so `chore(release): 3.0.0` is ignored out of
  // the box. The ` [skip ci]` suffix from .releaserc.json's
  // @semantic-release/git template defeats that built-in pattern, which is
  // exactly what leaves this commit exposed. Verified: with defaults alone,
  // `chore(release): 3.0.0` is ignored while `chore(release): 3.0.0 [skip
  // ci]` is linted and fails.
  //
  // So match that template exactly, marker included. Anchoring on the marker
  // keeps this an exemption for semantic-release rather than for the
  // `chore(release)` scope: `chore(release): prepare for launch` stays fully
  // linted, length rules and all.
  //
  // The version is RELEASE_COMMIT's canonical SemVer grammar rather than a
  // loose \S* or a hand-rolled approximation, so a malformed version is
  // linted rather than exempted: 3.0.0foo, 3.0.0.4, 01.2.3 and 1.2.3-01 all
  // stay subject to every rule.
  ignores: [
    (message) => RELEASE_COMMIT.test(message.split("\n")[0]),
    (message) => isDependabotCommit(message),
  ],

  rules: {
    // Any scope, in one shape: see SCOPE above.
    "scope-format": [2, "always"],
    // Subjects legitimately begin with technical identifiers that carry their
    // own capitalization — class names (OrgScopedMixin), HTTP header names
    // (X-Org-Id), and acronyms (UI, PAT, RBAC, SSE, BFF). The inherited
    // config-conventional subject-case rule false-flags these, so disable it.
    "subject-case": [0],
  },
};
