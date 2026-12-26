// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

// The conventional-changelog preset that decides the version and writes the
// release notes.
//
// @semantic-release/commit-analyzer and @semantic-release/release-notes-generator
// both load it through the `config` option in .releaserc.json, so the version
// and the notes read a commit the same way. It is the default `angular` preset
// with four corrections:
//
// * `!` before the colon marks a breaking change (`feat(api)!: ...`), as
//   Conventional Commits says. The angular preset does not know the `!`: it
//   reads no type from such a header, so the commit released nothing and was
//   missing from the notes. Without a `BREAKING CHANGE:` footer the subject
//   becomes the note.
// * A breaking-change footer counts only as Conventional Commits writes it: in
//   capitals and with a colon. The parser's own pattern ignores case and takes
//   a space for the colon, so a sentence in a commit body that wrapped just
//   before "breaking change" made 2.0.0-rc.1 out of a minor release.
// * Only `#123`-style references are kept. The generator parses issue
//   references with the prefixes `#` and `gh-` and links any word after
//   them, so a commit body that mentions a tool named `gh-aw` would ship as
//   "closes [#aw](.../issues/aw)". The parser here knows
//   `#` alone, and the writer drops any reference that is not a number.
// * Commit trailers stay out of breaking-change notes. A `BREAKING CHANGE:`
//   footer runs to the end of the commit message, trailers included, so the
//   notes would carry every `Co-Authored-By:` and `Claude-Session:` line
//   after each note. Trailing lines of the form `Some-Token: value` are cut
//   from a note's text; the note itself is untouched, and so is its first
//   line, which can look like a trailer (`X-Frame-Options: now required`).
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

// The angular header pattern with an optional `!`, and the same header with
// the `!` required, which is how conventional-commits-parser recognises a
// breaking change that has no footer. The scope stops at its closing
// parenthesis, so a `!:` quoted in the subject marks nothing.
export const HEADER = /^(\w*)(?:\(([^)]*)\))?!?: (.*)$/;
export const BREAKING_HEADER = /^(\w*)(?:\(([^)]*)\))?!: (.*)$/;

// The footer pattern, built from the keywords the parser hands over
// ("BREAKING CHANGE|BREAKING-CHANGE"). It is the parser's own pattern without
// its `i` flag and with the colon required.
export function notesPattern(keywords) {
  return new RegExp(`^[\\s|*]*(${keywords}):\\s*(.*)`);
}

export function stripTrailers(text) {
  const lines = String(text).trimEnd().split("\n");
  while (lines.length > 1) {
    const last = lines[lines.length - 1];
    if (last.trim() === "" || TRAILER_LINE.test(last)) {
      lines.pop();
      continue;
    }
    break;
  }
  return lines.join("\n");
}

// The last two corrections, applied to a commit the angular transform has already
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
    parser: {
      ...base.parser,
      headerPattern: HEADER,
      breakingHeaderPattern: BREAKING_HEADER,
      notesPattern,
      issuePrefixes: ["#"],
    },
    writer: {
      ...base.writer,
      transform: (commit, context) => {
        const out = baseTransform(commit, context);
        return out ? cleanCommit(out) : out;
      },
    },
  };
}
