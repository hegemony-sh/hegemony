#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Lint factual claims in Markdown docs against the platform's sources of truth.

Tier 1 (blocking):

- ``HEGEMONY_*`` tokens must name a real environment variable: a ``Settings``
  field or a variable used anywhere in tracked source/config files. Tokens
  ending in ``_`` are prefix claims (``HEGEMONY_SMTP_*``) and pass when any
  real variable starts with the prefix. ``$``-prefixed shell placeholders are
  exempt.
- ``task <name>`` mentions inside code spans/fences must exist in the
  Taskfiles. Only names containing ``:`` are treated as claims unless the bare
  word is a known task - plain English after the word "task" is not a claim.
- Step-handler ids that were renamed (``RETIRED_HANDLER_IDS``, old -> new) must
  not be cited anywhere in a page: there is no runtime alias, and the old
  namespace has left the truth set, so ``check_handler_ids`` cannot see them.
- Code spans naming a path under a top-level repo directory (``apps/``,
  ``packages/``, ``scripts/``, ``tests/``, ``deploy/``, ``.github/``) must exist
  in ``git ls-files``. Fenced blocks and paths with ``*`` or ``{`` are skipped.
- Prose outside code must survive rendering: no ``<word>`` placeholders (a
  Markdown renderer reads them as HTML tags and drops them) and no ``{{ }}``
  (the documentation site is Vue-based and interpolates them). This one check
  also runs over the generated pages, because their prose comes partly from
  plugin wheels this repo does not control.

Tier 2 (warnings, promoted once the false-positive rate is known):

- ``/api/...`` code spans must match a path in ``apps/api/openapi.json``.
- Dotted ids under known step-handler namespaces must exist in the e2e
  handler fixture.

Escapes, both auditable: ``docs/.claims-ignore.yaml`` entries
(``{file, token, reason}`` - reason required) and the inline marker
``<!-- claims-ignore: TOKEN reason -->``. Generated pages under
``docs/reference/`` and the generated ``CHANGELOG.md`` are skipped.

See ``docs/development/documentation-system.md`` (Pillar 3).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import yaml  # noqa: E402

ALLOWLIST_PATH = REPO_ROOT / "docs/.claims-ignore.yaml"
FIXTURE_PATH = REPO_ROOT / "apps/ui/e2e/fixtures/step-handler-types.json"
SKIP_FILES = ("CHANGELOG.md",)
SKIP_PREFIXES = (
    "docs/reference/",
    # Generated per-page help copies: derived from docs/ pages already
    # checked in place, and kept in sync by the emitter's meta-test.
    "apps/ui/src/generated/help/",
)

# Tracked suffixes that never define env vars and may not decode as UTF-8.
NON_TEXT_SUFFIXES = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".svg",
    ".woff",
    ".woff2",
    ".pdf",
    ".zip",
    ".gz",
    ".jar",
)

ENV_TOKEN_RE = re.compile(r"(?<![\w$])HEGEMONY_[A-Z0-9_]+")
TASK_MENTION_RE = re.compile(r"\btask\s+([a-z][\w:.-]*)")
API_PATH_RE = re.compile(r"^/api/[\w/{}.-]+$")
FILE_EXTENSION_RE = re.compile(r"\.(ya?ml|json|jsonc|md|py|ts|tsx|mjs|txt|sh|css|html|lock)$")

# Real routes served outside the OpenAPI schema (FastAPI docs UI, probes).
NON_SCHEMA_PATHS = frozenset(
    {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect", "/health", "/ready"}
)
PLACEHOLDER_RE = re.compile(r"\{[^}]*\}")
# Fences may be indented (CommonMark allows up to 3 spaces; list-nested
# fences sit deeper), so anchor on optional leading whitespace, not column 0.
FENCE_RE = re.compile(r"^[ \t]*```.*?$\n(.*?)^[ \t]*```[ \t]*$", re.DOTALL | re.MULTILINE)
SPAN_RE = re.compile(r"`([^`\n]+)`")
# CommonMark code span: a run of N backticks, content, a matching run of N.
# Handles doubled delimiters (``code with ` inside``) and spans that wrap
# across lines, both of which the single-line SPAN_RE above misses. Applied
# per paragraph (see prose_outside_code): a code span cannot contain a blank
# line, and scoping the match keeps one stray backtick from re-pairing every
# span after it - which silently inverts what counts as code.
SPAN_RUN_RE = re.compile(r"(`+)(.+?)\1(?!`)", re.DOTALL)
PARAGRAPH_SPLIT_RE = re.compile(r"(\n[ \t]*\n)")
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
# `<word>` and `</word>`: what CommonMark accepts as a raw HTML tag, which is
# also exactly what documentation authors write for a placeholder.
RAW_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*\s*/?>")
VUE_INTERPOLATION = "{{"
SOURCE_PATH_RE = re.compile(r"^(apps|packages|scripts|tests|deploy|\.github)/[\w./-]+$")
INLINE_IGNORE_RE = re.compile(r"<!--\s*claims-ignore:\s*(?P<token>\S+)\s+(?P<reason>.+?)\s*-->")


def tracked_files(*patterns: str) -> list[str]:
    """List tracked repo-relative paths, optionally narrowed by patterns."""
    out = subprocess.run(
        ["git", "ls-files", *patterns],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [line for line in out.splitlines() if line]


def markdown_files() -> list[str]:
    """Markdown files subject to claims linting."""
    return [
        path
        for path in tracked_files("*.md")
        if path not in SKIP_FILES and not path.startswith(SKIP_PREFIXES)
    ]


def known_env_vars() -> set[str]:
    """Real env vars: Settings fields plus tokens used in tracked sources."""
    from packages.core.settings import Settings

    allowlist_rel = str(ALLOWLIST_PATH.relative_to(REPO_ROOT))
    known = {f"HEGEMONY_{name.upper()}" for name in Settings.model_fields}
    for path in tracked_files():
        # The allowlist must never feed the truth set: a token listed there
        # would become globally "known", voiding the per-file scoping of the
        # allowlist and marking its own entries unused.
        if path.endswith(".md") or path == allowlist_rel:
            continue
        if path.lower().endswith(NON_TEXT_SUFFIXES):
            continue
        try:
            text = (REPO_ROOT / path).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError) as exc:
            # A silently skipped file silently shrinks the truth set, turning
            # valid claims into unexplained Tier-1 errors - say what happened.
            print(f"::warning::check-doc-claims: could not read {path}: {exc}")
            continue
        known.update(ENV_TOKEN_RE.findall(text))
    return known


def known_task_names() -> set[str]:
    """All task names from the root and compose Taskfiles."""
    names: set[str] = set()
    for taskfile, prefix in (
        ("Taskfile.yml", ""),
        ("deploy/compose/Taskfile.yml", "compose:"),
    ):
        data = yaml.safe_load((REPO_ROOT / taskfile).read_text(encoding="utf-8"))
        names.update(
            f"{prefix}{name}"
            for name, spec in (data.get("tasks") or {}).items()
            if isinstance(spec, dict)
        )
    return names


def known_api_paths() -> set[str]:
    """Normalized OpenAPI paths, with and without the UI proxy's /api prefix.

    Path placeholders are wildcarded (``{run_id}`` → ``{}``) so docs may use
    shorthand parameter names. Returns an empty set (with a warning) when the
    generated schema is unavailable - these feed Tier-2 warnings only, and an
    optional input must never abort the blocking Tier-1 checks.
    """
    schema_path = REPO_ROOT / "apps/api/openapi.json"
    try:
        spec = json.loads(schema_path.read_text(encoding="utf-8"))
        paths = {PLACEHOLDER_RE.sub("{}", path) for path in spec["paths"]}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(
            f"::warning::check-doc-claims: no usable OpenAPI schema ({exc}); skipping API-path checks"
        )
        return set()
    paths |= NON_SCHEMA_PATHS
    return paths | {f"/api{path}" for path in paths}


def known_handlers() -> tuple[set[str], set[str]]:
    """Handler ids from the e2e fixture, plus their top-level namespaces.

    Empty sets (with a warning) when the fixture is unavailable - Tier-2 only.
    """
    try:
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        items = fixture["items"]
        if not isinstance(items, list):
            raise TypeError("fixture 'items' must be a list")
        ids: set[str] = set()
        for item in items:
            handler_id = item.get("handler_id") if isinstance(item, dict) else None
            if not isinstance(handler_id, str) or not handler_id:
                raise TypeError("fixture items must carry string handler_id values")
            ids.add(handler_id)
        namespaces = {handler_id.split(".", 1)[0] for handler_id in ids}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(
            f"::warning::check-doc-claims: no usable handler fixture ({exc}); skipping handler checks"
        )
        return set(), set()
    return ids, namespaces


#: Step-handler ids that were retired, and the id each became, when the handlers moved to
#: per-namespace plugin wheels (``<namespace>.<name>``). There is no runtime alias, so a page
#: that still cites an old id is wrong. The rename was a database migration of the pre-1.0.0
#: chain (the one that rewrote stored flows and step runs); that chain ended at the 1.0.0
#: baseline, so the list lives here. Add a pair when a handler id is renamed again. The
#: undotted ``noop`` (now ``general.noop``) is left out: it is also plain English.
RETIRED_HANDLER_IDS: dict[str, str] = {
    "actions.sleep": "general.sleep",
    "checks.connectivity": "probe.connectivity",
    "checks.wait_reachable_stable": "probe.wait_reachable",
    "actions.execute_cli": "netcli.execute",
    "checks.collect_evidence": "netcli.collect_evidence",
    "checks.poll_until": "netcli.poll_until",
    "checks.assert": "evidence.assert",
    "checks.compare_evidence": "evidence.compare",
    "actions.run_container": "container.run",
    "actions.run_flow": "flow.run",
    "notifications.send": "flow.notify",
    "hegemony.git.sync_repo": "flow.git_sync",
    "upgrade.preflight": "cisco.iosxe.upgrade.preflight",
    "upgrade.stage": "cisco.iosxe.upgrade.stage",
    "upgrade.install": "cisco.iosxe.upgrade.install",
    "upgrade.verify": "cisco.iosxe.upgrade.verify",
    "upgrade.cleanup": "cisco.iosxe.upgrade.cleanup",
    "monitors.connectivity": "monitor.connectivity",
    "connectivity_monitor.start": "monitor.start",
    "connectivity_monitor.stop": "monitor.stop",
}

#: New ids in :data:`RETIRED_HANDLER_IDS` that the plugin wheels have since dropped
#: (``netcli.poll_until``, ``flow.git_sync``, ``monitor.start``, ``monitor.stop`` and the
#: ``cisco.iosxe.upgrade.*`` steps, removed with their wheel), so the rename is history:
#: the old id is still a wrong citation, but its target is no handler either and the
#: error must not point the author at it. ``tests/docs`` checks that every
#: other target is in the handler fixture and that nothing here has come back.
DROPPED_HANDLER_IDS: frozenset[str] = frozenset(
    {
        "netcli.poll_until",
        "flow.git_sync",
        "monitor.start",
        "monitor.stop",
        "cisco.iosxe.upgrade.preflight",
        "cisco.iosxe.upgrade.stage",
        "cisco.iosxe.upgrade.install",
        "cisco.iosxe.upgrade.verify",
        "cisco.iosxe.upgrade.cleanup",
    }
)


def retired_handler_ids() -> dict[str, str]:
    """Old -> new handler ids, from :data:`RETIRED_HANDLER_IDS`.

    A *renamed namespace* is invisible to :func:`check_handler_ids`, which only
    inspects dotted spans whose namespace is still registered: when
    ``connectivity_monitor.*`` became ``monitor.*`` the old namespace left the
    truth set, so every stale reference to it stopped being a claim at all. The
    list of what was renamed is therefore kept here. An empty list would make
    the check pass vacuously, so it is an error rather than a silent no-op.
    """
    if not RETIRED_HANDLER_IDS:
        raise RuntimeError(
            "RETIRED_HANDLER_IDS is empty: the retired-handler check would find nothing"
        )
    return dict(RETIRED_HANDLER_IDS)


def describe_retired_handler(old: str, new: str) -> str:
    """The error text for a cited retired id, without pointing at a dropped handler."""
    if new in DROPPED_HANDLER_IDS:
        return (
            f"retired handler id {old} - it was renamed to {new}, which has since been "
            "dropped; there is no replacement and no runtime alias"
        )
    return f"retired handler id {old} - renamed to {new}, with no runtime alias"


def known_source_paths() -> tuple[set[str], set[str]]:
    """Tracked files and every directory prefix, for citation checking."""
    files = set(tracked_files())
    dirs: set[str] = set()
    for path in files:
        parts = Path(path).parts[:-1]
        for i in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:i]))
    return files, dirs


def check_retired_handlers(text: str, retired: dict[str, str]) -> set[str]:
    """Return retired handler ids still cited anywhere in the page (Tier 1)."""
    return {old for old in retired if re.search(rf"(?<![\w.-]){re.escape(old)}(?![\w-])", text)}


def check_source_paths(text: str, files: set[str], dirs: set[str]) -> set[str]:
    """Return code-span repo paths under a real top-level dir that do not exist.

    Deliberately code spans only, and only under the repo's own top-level
    directories: fenced blocks legitimately name runtime paths, and prose in
    sibling-repo sections names paths relative to *that* repo.
    """
    unknown: set[str] = set()
    for span in SPAN_RE.findall(text):
        token = span.strip()
        if not SOURCE_PATH_RE.match(token) or "*" in token or "{" in token:
            continue
        candidate = token.rstrip("/")
        if candidate not in files and candidate not in dirs:
            unknown.add(token)
    return unknown


def load_allowlist() -> tuple[dict[tuple[str, str], str], list[str]]:
    """Load docs/.claims-ignore.yaml; every entry needs file, token, reason."""
    if not ALLOWLIST_PATH.is_file():
        return {}, []
    problems: list[str] = []
    entries: dict[tuple[str, str], str] = {}
    data = yaml.safe_load(ALLOWLIST_PATH.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return {}, [f".claims-ignore.yaml: top level must be a mapping, got {type(data).__name__}"]
    raw_entries = data.get("ignore") or []
    if not isinstance(raw_entries, list):
        return {}, [
            f".claims-ignore.yaml: 'ignore' must be a list, got {type(raw_entries).__name__}"
        ]
    for raw in raw_entries:
        if not isinstance(raw, dict):
            problems.append(
                f".claims-ignore.yaml: entry must be a mapping with file, token and reason: {raw!r}"
            )
            continue
        file, token = str(raw.get("file", "")), str(raw.get("token", ""))
        reason = str(raw.get("reason") or "").strip()
        if not (file and token and reason):
            problems.append(f".claims-ignore.yaml: entry needs file, token and reason: {raw}")
            continue
        if not (REPO_ROOT / file).is_file():
            problems.append(f".claims-ignore.yaml: file does not exist: {file}")
        entries[(file, token)] = reason
    return entries, problems


def code_chunks(text: str) -> list[str]:
    """Fenced-block bodies and inline code spans (fences removed first)."""
    chunks = [match.group(1) for match in FENCE_RE.finditer(text)]
    prose = FENCE_RE.sub("", text)
    chunks.extend(match.group(1) for match in SPAN_RE.finditer(prose))
    return chunks


def prose_outside_code(text: str) -> str:
    """Return the page's prose with comments, fences, and code spans removed.

    Newlines are preserved so callers can report line numbers.
    """

    def blank(match: re.Match[str]) -> str:
        return "\n" * match.group(0).count("\n")

    without_comments = HTML_COMMENT_RE.sub(blank, text)
    without_fences = FENCE_RE.sub(blank, without_comments)
    return "".join(
        part if PARAGRAPH_SPLIT_RE.fullmatch(part) else SPAN_RUN_RE.sub(blank, part)
        for part in PARAGRAPH_SPLIT_RE.split(without_fences)
    )


def check_unrenderable_markup(text: str) -> set[str]:
    """Return prose fragments that a Markdown renderer would eat or misread.

    ``<script>`` in prose is a raw HTML tag, not the word: the reader sees the
    sentence truncated, and a site that passes HTML through emits a live tag.
    ``{{ x }}`` is interpolation to the Vue-based documentation site. Both are
    fixed the same way - wrap the fragment in backticks, or escape it with
    character references as the generators do.
    """
    prose = prose_outside_code(text)
    found = set(RAW_TAG_RE.findall(prose))
    if VUE_INTERPOLATION in prose:
        found.add(VUE_INTERPOLATION)
    return found


def check_env_tokens(text: str, known: set[str]) -> set[str]:
    """Return unknown env-var tokens claimed in the text."""
    unknown: set[str] = set()
    for token in set(ENV_TOKEN_RE.findall(text)):
        if token.endswith("_"):
            if not any(var.startswith(token) for var in known):
                unknown.add(token)
        elif token not in known:
            unknown.add(token)
    return unknown


def check_task_mentions(text: str, known: set[str]) -> set[str]:
    """Return unknown task names claimed in code spans/fences.

    A name that is a namespace prefix of real tasks (``task compose:demo:*``)
    is a valid reference, not a claim about a single task.
    """
    unknown: set[str] = set()
    for chunk in code_chunks(text):
        for name in TASK_MENTION_RE.findall(chunk):
            candidate = name.rstrip(":")
            if candidate in known:
                continue
            if any(task.startswith(f"{candidate}:") for task in known):
                continue
            if ":" in candidate:
                unknown.add(candidate)
    return unknown


def check_api_paths(text: str, known: set[str]) -> set[str]:
    """Return /api/... spans that match no OpenAPI path (Tier 2)."""
    unknown: set[str] = set()
    for chunk in code_chunks(text):
        stripped = chunk.strip()
        if "..." in stripped or not API_PATH_RE.match(stripped):
            continue
        if PLACEHOLDER_RE.sub("{}", stripped) not in known:
            unknown.add(stripped)
    return unknown


def check_handler_ids(text: str, ids: set[str], namespaces: set[str]) -> set[str]:
    """Return dotted handler-namespace spans not present in the fixture (Tier 2)."""
    unknown: set[str] = set()
    for chunk in code_chunks(text):
        stripped = chunk.strip()
        if not re.fullmatch(r"[a-z][\w.-]*(\.[\w-]+)+", stripped):
            continue
        if FILE_EXTENSION_RE.search(stripped):
            continue
        if stripped.split(".", 1)[0] in namespaces and stripped not in ids:
            unknown.add(stripped)
    return unknown


def main() -> int:
    """Run all claim checks; Tier 1 failures exit non-zero."""
    env_truth = known_env_vars()
    task_truth = known_task_names()
    api_truth = known_api_paths()
    handler_ids, handler_namespaces = known_handlers()
    retired = retired_handler_ids()
    source_files, source_dirs = known_source_paths()
    allowlist, allowlist_problems = load_allowlist()

    errors: list[str] = list(allowlist_problems)
    warnings: list[str] = []
    used_allowlist: set[tuple[str, str]] = set()

    for path in markdown_files():
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        inline_ignores = {match.group("token") for match in INLINE_IGNORE_RE.finditer(text)}

        def ignored(token: str, path: str = path, inline: set[str] = inline_ignores) -> bool:
            if token in inline:
                return True
            if (path, token) in allowlist:
                used_allowlist.add((path, token))
                return True
            return False

        for token in sorted(check_env_tokens(text, env_truth)):
            if not ignored(token):
                errors.append(f"{path}: unknown environment variable: {token}")
        for name in sorted(check_task_mentions(text, task_truth)):
            if not ignored(name):
                errors.append(f"{path}: unknown task name: task {name}")
        for old in sorted(check_retired_handlers(text, retired)):
            if not ignored(old):
                errors.append(f"{path}: {describe_retired_handler(old, retired[old])}")
        for cited in sorted(check_source_paths(text, source_files, source_dirs)):
            if not ignored(cited):
                errors.append(f"{path}: cited repo path does not exist: {cited}")
        for markup in sorted(check_unrenderable_markup(text)):
            if not ignored(markup):
                errors.append(
                    f"{path}: {markup} in prose is consumed by the Markdown "
                    "renderer - wrap it in backticks"
                )
        if api_truth:
            for api_path in sorted(check_api_paths(text, api_truth)):
                if not ignored(api_path):
                    warnings.append(f"{path}: API path not in openapi.json: {api_path}")
        if handler_ids:
            for handler in sorted(check_handler_ids(text, handler_ids, handler_namespaces)):
                if not ignored(handler):
                    warnings.append(f"{path}: handler id not in fixture: {handler}")

    # Generated pages are exempt from claim checks (they are the truth) but
    # not from renderability: their prose carries step-handler titles and
    # field descriptions read from installed plugin wheels.
    for path in tracked_files("docs/*.md"):
        if not (path in SKIP_FILES or path.startswith(SKIP_PREFIXES)):
            continue
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        for markup in sorted(check_unrenderable_markup(text)):
            errors.append(
                f"{path}: {markup} in generated prose is consumed by the "
                "Markdown renderer - escape it in the emitter "
                "(scripts/docs_gen/common.py::escape_markup)"
            )

    for (file, token), reason in sorted(allowlist.items()):
        if (file, token) not in used_allowlist:
            warnings.append(
                f".claims-ignore.yaml: unused entry {file} / {token} ({reason}) - remove it"
            )

    for warning in warnings:
        print(f"::warning::{warning}")
    if errors:
        print("Documentation claims that do not match reality:", file=sys.stderr)
        for error in sorted(errors):
            print(f"  {error}", file=sys.stderr)
        print(
            "\nFix the doc, fix the source of truth, or add an auditable escape:\n"
            "  docs/.claims-ignore.yaml ({file, token, reason}) or an inline\n"
            "  '<!-- claims-ignore: TOKEN reason -->' comment.\n"
            "See docs/development/documentation-system.md.",
            file=sys.stderr,
        )
        return 1
    print(f"✓ doc claims verified ({len(warnings)} warning(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
