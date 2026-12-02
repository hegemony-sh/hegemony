// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

// The conventional-changelog preset the release notes are generated with.
//
// @semantic-release/release-notes-generator loads it through the `config`
// option in .releaserc.json. It is the default `angular` preset with two
// corrections to what reaches CHANGELOG.md and the GitHub Release:
//
// * Only `#123`-style references are kept. The generator parses issue
//   references with the prefixes `#` and `gh-` and links any word after
//   them, so a commit body that mentions a tool named `gh-aw` would ship as
//   "closes [#aw](.../issues/aw)". The parser here knows
//   `#` alone, and the writer drops any reference that is not a number.
// * Commit trailers stay out of breaking-change notes. A `BREAKING CHANGE:`
//   footer runs to the end of the commit message, trailers included, so the
//   notes would carry every `Co-Authored-By:` and `Claude-Session:` line
//   after each note. Trailing lines of the form `Some-Token: value` are cut
//   from a note's text; the note itself is untouched.
//
// Everything else (sections, sorting, templates) is the angular preset's.
//
// The angular preset is imported inside preset(), not at the top, so that
// tests can import stripTrailers without the release tooling installed.

// A git trailer token: capitalised words joined by hyphens (Co-Authored-By,
// Signed-off-by, Claude-Session, Docs-Not-Needed). One-word lines such as
// "Note:" or "Warning:" are prose, and stay.
const TRAILER_LINE = /^[A-Z][A-Za-z]*(?:-[A-Za-z]+)+:\s+\S/;
const ISSUE_NUMBER = /^\d+$/;

export function stripTrailers(text) {
  const lines = String(text).trimEnd().split("\n");
  while (lines.length > 0) {
    const last = lines[lines.length - 1];
    if (last.trim() === "" || TRAILER_LINE.test(last)) {
      lines.pop();
      continue;
    }
    break;
  }
  return lines.join("\n");
}

// The two corrections, applied to a commit the angular transform has already
// shaped. Exported on its own so a test can drive it without the release
// tooling installed; preset() below is the only other caller.
export function cleanCommit(commit) {
  commit.references = (commit.references ?? []).filter((reference) =>
    ISSUE_NUMBER.test(String(reference.issue))
  );
  for (const note of commit.notes ?? []) {
    note.text = stripTrailers(note.text);
  }
  return commit;
}

export default async function preset() {
  // From the release tooling .github/release-tools installs (release.yml),
  // through a module there, so the package resolves from that directory.
  const { default: angular } = await import(
    new URL("../../.github/release-tools/angular-preset.mjs", import.meta.url)
  );
  const base = await angular();
  const baseTransform = base.writer.transform;
  return {
    ...base,
    parser: { ...base.parser, issuePrefixes: ["#"] },
    writer: {
      ...base.writer,
      transform: (commit, context) => {
        const out = baseTransform(commit, context);
        return out ? cleanCommit(out) : out;
      },
    },
  };
}
