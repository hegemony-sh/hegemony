# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Move one plugin pin to a release tag and refresh everything derived from it.

A pin bump used to be a list of hand steps: edit ``.github/plugin-pins.json``,
move the sibling checkout, sync the version floors, refresh ``uv.lock``,
regenerate the step-handler fixture and the generated docs, then run the gates
CI runs. Each step already had a script; this module joins them::

    python3 scripts/release/bump-plugin-pin.py hegemony-step-plugins          # latest release
    python3 scripts/release/bump-plugin-pin.py hegemony-step-plugins v0.56.0  # a named release
    python3 scripts/release/bump-plugin-pin.py hegemony-step-plugins --dry-run

(``task release:pins:bump -- <repo> [<tag>]`` is the same command.)

In order, it:

1. resolves the tag to a commit with ``git ls-remote`` (the latest ``vX.Y.Z``
   tag when none is named) and checks every sibling checkout: the one to move
   must be clean, the others must sit at their pinned commits;
2. writes the pin;
3. moves ``../<repo>`` to the commit (cloning it first when it is missing);
4. moves the ``hegemony-*`` version floors in ``pyproject.toml``;
5. refreshes ``uv.lock`` to exactly the released versions on PyPI, refreshes
   the licence map ``THIRD-PARTY-LICENSES.json`` for them (it asks PyPI too),
   and installs the environment from the lock;
6. regenerates the step-handler fixture and the generated docs;
7. runs the ``--check`` gates CI runs on every pull request.

It stops at the first step that fails and says which one. It never commits or
pushes, and in a plugin repository it only clones, fetches and checks out.

What it cannot do, it lists at the end: a wheel the release added or removed
(its requirement lines are a decision), the tests that name handler ids by
hand, and a licence map it could not bring in line with the lock (PyPI out of
reach, or a reviewed licence pinned to the old version).

Like the other release-train scripts this one is stdlib-only, so it starts from
a bare clone; the steps that need the project environment run through ``uv``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from scripts.release.floors import (
    check_floors,
    load_siblings,
    lock_command,
    rewrite_floors,
)
from scripts.release.manifest import DEFAULT_OWNER, GitHubResolver, ResolverError
from scripts.release.pins import (
    PACKAGE_DIRS,
    PINS_RELATIVE_PATH,
    REPO_ROOT,
    SDK_DIR,
    TAG_RE,
    Pin,
    ReleaseTrainError,
    Sibling,
    git_head,
    hegemony_requirements,
    load_pins,
    parse_version,
    pinned_versions,
    read_sibling,
)

#: The fixture ``scripts/dump-step-handler-types.py`` writes (its ``OUTPUT``).
FIXTURE_RELATIVE_PATH = "apps/ui/e2e/fixtures/step-handler-types.json"
#: The images that install first-party wheels from the sibling checkouts, by the
#: ``pyproject.toml`` extra each one installs.
_PYTHON = sys.executable or "python3"
_UV_PYTHON = ("uv", "run", "--no-sync", "python")

INSTALL_COMMAND = ("uv", "sync", "--frozen", "--all-extras")
FIXTURE_COMMAND = (*_UV_PYTHON, "scripts/dump-step-handler-types.py")
DOCS_COMMAND = (*_UV_PYTHON, "scripts/generate-docs.py")
#: The licence map, keyed by ``name==version`` for every distribution
#: ``uv.lock`` pins, so every bump changes it. Stdlib-only; it asks PyPI.
LICENSES_COMMAND = (_PYTHON, "scripts/generate-python-licenses.py")
LICENSES_RELATIVE_PATH = "THIRD-PARTY-LICENSES.json"
#: Its offline gate (``licenses:python:verify``). A failure is listed under
#: "Needs a human" rather than stopping the bump: what is left (a reviewed
#: licence keyed to the old version, PyPI out of reach) is not the bump's to fix.
LICENSES_CHECK_COMMAND = (*LICENSES_COMMAND, "--check")
#: The gates, as the Taskfile and CI run them (``release:manifest:check``,
#: ``release:lock:check``, ``docs:verify-fixtures``, ``docs:verify-sync``,
#: ``licenses:python:verify``).
CHECK_COMMANDS: tuple[tuple[str, ...], ...] = (
    (_PYTHON, "scripts/release/build-release-manifest.py", "--check"),
    (_PYTHON, "scripts/release/sync-plugin-floors.py", "--check"),
    ("uv", "lock", "--check"),
    (*FIXTURE_COMMAND, "--check"),
    (*DOCS_COMMAND, "--check"),
    LICENSES_CHECK_COMMAND,
)


@dataclass(frozen=True)
class HandlerListTest:
    """A test that names step-handler ids by hand, so a bump may have to edit it."""

    path: str
    #: Whether the file names *every* handler id. When it does, an id the
    #: fixture has and the file lacks is reported by name.
    exhaustive: bool
    what: str


HANDLER_LIST_TESTS = (
    HandlerListTest(
        "tests/worker/handlers/test_config_models.py",
        exhaustive=True,
        what="EXAMPLE_CONFIGS needs an example config for every handler id",
    ),
    HandlerListTest(
        "tests/core/test_step_sdk_contract.py",
        exhaustive=False,
        what="imports each step wheel by name; a handler in a new namespace needs its wheel added",
    ),
)


class BumpError(Exception):
    """A step could not be completed; ``detail`` is extra output worth showing."""

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


class TagSource(Protocol):
    """The two questions the bump asks of a plugin repository's remote."""

    def tag_commit(self, repo_url: str, tag: str) -> str | None:
        """The commit ``tag`` points at, or ``None`` if there is no such tag."""

    def release_tags(self, repo_url: str) -> list[str]:
        """Every ``vX.Y.Z`` tag of the repository, oldest version first."""


@dataclass(frozen=True)
class CommandResult:
    """How a command the bump ran ended."""

    returncode: int
    output: str


Runner = Callable[[Sequence[str], Path], CommandResult]


def run_command(argv: Sequence[str], cwd: Path) -> CommandResult:
    """Run ``argv`` in ``cwd`` and return its exit status with its combined output."""
    try:
        result = subprocess.run(
            list(argv),
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
    except OSError as exc:
        return CommandResult(127, f"cannot run {argv[0]}: {exc}")
    return CommandResult(result.returncode, result.stdout)


def default_repo_url(owner: str, repo: str) -> str:
    """Where a plugin repository is cloned from: its public HTTPS URL."""
    return f"https://github.com/{owner}/{repo}.git"


@dataclass
class Tools:
    """Everything the bump reaches outside the two working trees; tests replace it."""

    tags: TagSource
    run: Runner = run_command
    repo_url: Callable[[str, str], str] = default_repo_url
    owner: str = DEFAULT_OWNER


# --- git in a sibling checkout ---------------------------------------------------


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, env=env, check=False
        )
    except OSError as exc:
        raise BumpError(f"cannot run git: {exc}") from exc


def _git_ok(root: Path, *args: str) -> str:
    result = _git(root, *args)
    if result.returncode != 0:
        raise BumpError(
            f"git {' '.join(args)} failed in {root}",
            result.stderr.strip() or f"exit status {result.returncode}",
        )
    return result.stdout


def is_dirty(root: Path) -> bool:
    """Whether the checkout has modified, staged or untracked (not ignored) files."""
    return bool(_git_ok(root, "status", "--porcelain").strip())


def has_commit(root: Path, commit: str) -> bool:
    """Whether the checkout already holds ``commit``, so no fetch is needed."""
    return _git(root, "cat-file", "-e", f"{commit}^{{commit}}").returncode == 0


def package_locations(root: Path, commit: str) -> set[str] | None:
    """The package directories the repository had at ``commit``.

    The same places :func:`scripts.release.pins.read_sibling` reads, taken from
    the commit's tree rather than the working tree. ``None`` when the checkout
    does not hold the commit, so nothing can be compared.
    """
    result = _git(root, "ls-tree", "-r", "--name-only", commit)
    if result.returncode != 0:
        return None
    pattern = re.compile(rf"^((?:{'|'.join((SDK_DIR, *PACKAGE_DIRS))})/[^/]+)/pyproject\.toml$")
    return {m.group(1) for line in result.stdout.splitlines() if (m := pattern.match(line))}


# --- the plan --------------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    """What a bump is going to do, decided before anything is changed."""

    repo: str
    old: Pin
    new: Pin
    sibling_root: Path
    #: ``clone``, ``checkout`` or ``none`` (the checkout is already there).
    sibling_action: str
    #: Other pinned repositories whose checkout is missing or elsewhere, with
    #: ``clone`` or ``checkout``. ``uv lock`` and the checks read every sibling,
    #: so each is put at its pinned commit (a Renovate branch moves several pins).
    others: tuple[tuple[Pin, str], ...] = ()
    #: The commit new or removed wheels are counted from, and where it came
    #: from; ``None`` when no earlier revision of the pin could be found.
    baseline: str | None = None
    baseline_from: str = ""

    @property
    def pin_changes(self) -> bool:
        """Whether the pins file is going to change."""
        return self.old != self.new


def _latest_tag(tools: Tools, repo: str, url: str) -> str:
    try:
        tags = tools.tags.release_tags(url)
    except ResolverError as exc:
        raise BumpError(f"cannot list the release tags of {repo}", str(exc)) from exc
    if not tags:
        raise BumpError(f"{repo} has no release tag (vX.Y.Z) at {url}")
    return tags[-1]


def make_plan(root: Path, repo: str, tag: str | None, tools: Tools) -> Plan:
    """Resolve the tag and check every sibling checkout; changes nothing."""
    try:
        pins = load_pins(root / PINS_RELATIVE_PATH)
    except ReleaseTrainError as exc:
        raise BumpError(str(exc)) from exc
    old = next((pin for pin in pins if pin.repo == repo), None)
    if old is None:
        known = ", ".join(pin.repo for pin in pins)
        raise BumpError(f"{repo!r} is not in {PINS_RELATIVE_PATH}; the pinned ones are: {known}")

    url = tools.repo_url(tools.owner, repo)
    if tag is None:
        tag = _latest_tag(tools, repo, url)
    if TAG_RE.match(tag) is None:
        raise BumpError(f"{tag!r} is not a release tag of the form vX.Y.Z")
    try:
        commit = tools.tags.tag_commit(url, tag)
    except ResolverError as exc:
        raise BumpError(f"cannot resolve {repo} {tag}", str(exc)) from exc
    if commit is None:
        raise BumpError(f"{repo} has no tag {tag} at {url}")
    new = Pin(repo=repo, ref=tag, commit=commit)

    sibling_root = root.parent / repo
    action = _checkout_action(sibling_root, new)
    baseline, baseline_from = find_baseline(root, old, new, git_head(sibling_root))
    others: list[tuple[Pin, str]] = []
    for pin in pins:
        if pin.repo != repo:
            other_action = _checkout_action(root.parent / pin.repo, pin)
            if other_action != "none":
                others.append((pin, other_action))
    return Plan(
        repo=repo,
        old=old,
        new=new,
        sibling_root=sibling_root,
        sibling_action=action,
        others=tuple(others),
        baseline=baseline,
        baseline_from=baseline_from,
    )


def _committed_pin(root: Path, revision: str, repo: str) -> str | None:
    """The commit ``repo`` is pinned at in the pins file as of ``revision``, if readable."""
    result = _git(root, "show", f"{revision}:{PINS_RELATIVE_PATH}")
    if result.returncode != 0:
        return None
    try:
        commit = json.loads(result.stdout)[repo]["commit"]
    except (ValueError, KeyError, TypeError):
        return None
    return commit if isinstance(commit, str) else None


def find_baseline(
    root: Path, old: Pin, new: Pin, sibling_head: str | None
) -> tuple[str | None, str]:
    """The revision of the pin before this bump, for counting new and removed wheels.

    The pin in the working tree is not enough: on a Renovate branch it already
    names the new commit, and so does it on a re-run after a failed step. The
    candidates, in order, are the pin in the working tree, the pin in the
    committed ``HEAD``, the commit the sibling checkout sits at before it moves,
    and the pin where this branch left the default branch. The first that
    differs from the target wins. When every one of them equals the target, the
    default branch already has this pin, so nothing is new and the target is
    returned. ``None`` means no candidate could be read at all.
    """
    candidates: list[tuple[str | None, str]] = [
        (old.commit, f"the pin in {PINS_RELATIVE_PATH}"),
        (_committed_pin(root, "HEAD", new.repo), f"the pin in {PINS_RELATIVE_PATH} at HEAD"),
        (sibling_head, f"the commit ../{new.repo} was at"),
    ]
    for upstream in ("origin/HEAD", "origin/main"):
        base = _git(root, "merge-base", "HEAD", upstream)
        if base.returncode == 0 and base.stdout.strip():
            candidates.append(
                (
                    _committed_pin(root, base.stdout.strip(), new.repo),
                    f"the pin where this branch left {upstream}",
                )
            )
            break
    for commit, source in candidates:
        if commit is not None and commit != new.commit:
            return commit, source
    # Every readable revision already has the target; the working-tree pin is
    # always readable, so this is the target unless nothing else could be read.
    on_default_branch = len(candidates) == 4 and candidates[3][0] == new.commit
    return (new.commit, "the default branch") if on_default_branch else (None, "")


def _checkout_action(sibling_root: Path, pin: Pin) -> str:
    """``clone``, ``checkout`` or ``none``: what puts the checkout at ``pin``.

    Refuses a checkout with local changes that would have to move, and a
    directory that is not a git checkout at all.
    """
    if not sibling_root.exists():
        return "clone"
    head = git_head(sibling_root)
    if head is None:
        raise BumpError(f"{sibling_root} exists but is not a git checkout; move it away")
    if head == pin.commit:
        return "none"
    if is_dirty(sibling_root):
        raise BumpError(
            f"{sibling_root} has uncommitted changes and would have to move from "
            f"{head[:12]} to {pin.short_commit} ({pin.repo} {pin.ref}); commit, stash or "
            "remove them first",
            _git_ok(sibling_root, "status", "--short").rstrip(),
        )
    return "checkout"


# --- the steps -------------------------------------------------------------------


@dataclass
class Summary:
    """What the bump did, filled in step by step so a failure can still report it."""

    plan: Plan
    floors: list[str] = field(default_factory=list)
    handlers_added: list[str] = field(default_factory=list)
    handlers_removed: list[str] = field(default_factory=list)
    manual: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)


def write_pin(root: Path, new: Pin) -> None:
    """Replace one entry of the pins file, keeping the order and layout of the rest."""
    path = root / PINS_RELATIVE_PATH
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw[new.repo] = {"ref": new.ref, "commit": new.commit}
    path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")


def _clone(url: str, target: Path) -> None:
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    try:
        result = subprocess.run(
            ["git", "clone", "--quiet", url, str(target)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
    except OSError as exc:
        raise BumpError(f"cannot run git: {exc}") from exc
    if result.returncode != 0:
        raise BumpError(f"git clone {url} failed", result.stderr.strip())


def place_checkout(sibling_root: Path, pin: Pin, url: str) -> None:
    """Put the checkout at ``sibling_root`` on the pinned commit, detached.

    Clones when there is no checkout, fetches the tag when the commit is not
    there yet. Nothing else is done to a plugin repository: no branch is moved,
    nothing is committed and nothing is pushed.
    """
    if not sibling_root.exists():
        _clone(url, sibling_root)
    if git_head(sibling_root) == pin.commit:
        return
    if not has_commit(sibling_root, pin.commit):
        refspec = f"refs/tags/{pin.ref}:refs/tags/{pin.ref}" if pin.is_tag else pin.commit
        # From the URL the tag was resolved against, not the checkout's own
        # remote: an `origin` that is a fork may lack the release.
        _git_ok(sibling_root, "fetch", "--quiet", url, refspec)
        if not has_commit(sibling_root, pin.commit):
            raise BumpError(
                f"{pin.repo}: fetched {pin.ref} but commit {pin.short_commit} is still missing "
                f"in {sibling_root}"
            )
    _git_ok(sibling_root, "checkout", "--quiet", "--detach", pin.commit)
    if git_head(sibling_root) != pin.commit:
        raise BumpError(f"{sibling_root} did not end up at {pin.short_commit}")


def _check_release_version(sibling: Sibling) -> None:
    if sibling.expected_tag != sibling.pin.ref:
        raise BumpError(
            f"{sibling.pin.repo}: at tag {sibling.pin.ref} the highest package version is "
            f"{sibling.release_version}, so the release gate would expect {sibling.expected_tag}; "
            "this tag is not a usable release"
        )


def sync_floors(root: Path) -> list[str]:
    """Move the version floors to the pinned versions; return one line per change."""
    pyproject = root / "pyproject.toml"
    try:
        siblings, problems = load_siblings(root)
        if problems:
            raise BumpError("the sibling checkouts do not match the pins", "\n".join(problems))
        pinned = pinned_versions(siblings)
        rewritten, changes = rewrite_floors(pyproject.read_text(encoding="utf-8"), pinned)
        if changes:
            pyproject.write_text(rewritten, encoding="utf-8")
        leftovers = check_floors(pyproject, pinned)
    except ReleaseTrainError as exc:
        raise BumpError(str(exc)) from exc
    if leftovers:
        raise BumpError(
            "pyproject.toml has hegemony-* requirements the floor sync cannot fix by itself",
            "\n".join(leftovers),
        )
    return changes


def _run(tools: Tools, root: Path, argv: Sequence[str]) -> None:
    result = tools.run(argv, root)
    if result.returncode != 0:
        raise BumpError(
            f"`{' '.join(argv)}` failed (exit status {result.returncode})", _tail(result.output)
        )


def _tail(output: str, lines: int = 40) -> str:
    return "\n".join(output.rstrip().splitlines()[-lines:])


def refresh_licenses(tools: Tools, root: Path) -> list[str]:
    """Rewrite the licence map for the new lock; return the notes for a human.

    Never raises: the map does not feed any later step, so a failure here is
    reported at the end instead of hiding the steps after it.
    """
    result = tools.run(LICENSES_COMMAND, root)
    if result.returncode != 0:
        return [
            f"`{' '.join(LICENSES_COMMAND)}` failed (exit status {result.returncode}), so "
            f"{LICENSES_RELATIVE_PATH} was not refreshed; run `task licenses:python` and commit "
            f"it. Its output ended:\n{_tail(result.output, 10)}"
        ]
    # The generator records a package PyPI did not answer for as "unknown"
    # and goes on; the gate then passes on a map with a hole in it.
    unread = [
        line.removeprefix("warning: ").split(":", 1)[0]
        for line in result.output.splitlines()
        if line.startswith("warning: ")
    ]
    if unread:
        return [
            f"PyPI could not be read for {', '.join(unread)}, so {LICENSES_RELATIVE_PATH} "
            "records no licence for them; run `task licenses:python` again when PyPI answers"
        ]
    return []


def _ids_in(text: str) -> set[str]:
    try:
        return {str(item["handler_id"]) for item in json.loads(text)["items"]}
    except (ValueError, KeyError, TypeError):
        return set()


def handler_ids(root: Path) -> set[str]:
    """The handler ids in the step-handler fixture in the working tree (empty if unreadable)."""
    try:
        return _ids_in((root / FIXTURE_RELATIVE_PATH).read_text(encoding="utf-8"))
    except OSError:
        return set()


def baseline_handler_ids(root: Path) -> set[str]:
    """The handler ids before this bump: the fixture as committed at ``HEAD``.

    A re-run after a failed step finds the fixture in the working tree already
    regenerated, so its delta would be empty; the committed fixture is what the
    bump started from. Outside git, or with no committed fixture, the working
    tree is the best there is.
    """
    committed = _git(root, "show", f"HEAD:{FIXTURE_RELATIVE_PATH}")
    if committed.returncode == 0:
        return _ids_in(committed.stdout)
    return handler_ids(root)


# --- what is left for a human ------------------------------------------------------


def wheel_notes(
    root: Path, sibling: Sibling, before: set[str] | None
) -> tuple[list[str], list[str]]:
    """Packages the release added or removed, with the wiring each one still lacks.

    A new wheel is a decision (do the images install it?), so nothing is edited:
    each note says that its requirement lines are missing. Declaring it is all
    the wiring there is: uv then installs it from PyPI, and the declaration is
    what makes it first-party (:func:`scripts.license_policy.pinned_plugin_packages`).
    ``before`` is the package set before the bump (see :func:`find_baseline`).

    Returns the notes that need a human and the ones that are only information.
    """
    if before is None:
        return [
            f"{sibling.pin.repo}: no earlier revision of the pin was found in the checkout, "
            "so new or removed wheels could not be detected; compare the package directories "
            "by hand"
        ], []
    pyproject = root / "pyproject.toml"
    required = {requirement.key for _, requirement in hegemony_requirements(pyproject)}

    notes: list[str] = []
    info: list[str] = []
    now = {package.location for package in sibling.all_packages}
    for package in sibling.all_packages:
        if package.location in before:
            continue
        if package.key in required:
            info.append(
                f"new wheel {package.name} {package.version} is already declared in pyproject.toml"
            )
            continue
        notes.append(
            f"new wheel {package.name} {package.version} ({sibling.pin.repo}/{package.location}). "
            "Decide whether the images install it. If they do, add its requirement to "
            "pyproject.toml (api / worker extras, or the dev group), run this command again, "
            "then `task licenses:python` to add it to the licence map"
        )
    for location in sorted(before - now):
        notes.append(
            f"{sibling.pin.repo}/{location} is gone in {sibling.pin.ref}: remove its requirement "
            "lines"
        )
    return notes, info


def handler_test_notes(root: Path, added: set[str], removed: set[str]) -> list[str]:
    """The hand-written handler lists a changed catalog leaves out of date."""
    current = handler_ids(root)
    notes: list[str] = []
    for test in HANDLER_LIST_TESTS:
        path = root / test.path
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")

        def named(handler_id: str, text: str = text) -> bool:
            return f'"{handler_id}"' in text or f"'{handler_id}'" in text

        problems: list[str] = []
        if test.exhaustive:
            missing = sorted(handler_id for handler_id in current if not named(handler_id))
            if missing:
                problems.append(f"add {', '.join(missing)}")
        elif added:
            problems.append(f"check it against the new {', '.join(sorted(added))}")
        stale = sorted(handler_id for handler_id in removed if named(handler_id))
        if stale:
            problems.append(f"remove {', '.join(stale)}")
        elif removed and not test.exhaustive:
            problems.append(f"check it against the removed {', '.join(sorted(removed))}")
        if problems:
            notes.append(f"{test.path} ({test.what}): {'; '.join(problems)}")
    return notes


def changed_files(root: Path) -> list[str] | None:
    """``git status --short`` of the platform checkout, or ``None`` outside git."""
    result = _git(root, "status", "--short")
    if result.returncode != 0:
        return None
    return [line for line in result.stdout.splitlines() if line.strip()]


# --- the command -------------------------------------------------------------------


def _say(message: str) -> None:
    print(message, flush=True)


def describe_plan(plan: Plan) -> list[str]:
    """The plan in plain lines, for ``--dry-run`` and the head of a real run."""
    if plan.pin_changes:
        lines = [
            f"{plan.repo}: {plan.old.ref} ({plan.old.short_commit}) -> "
            f"{plan.new.ref} ({plan.new.short_commit})"
        ]
    else:
        lines = [
            f"{plan.repo}: already pinned at {plan.new.ref} ({plan.new.short_commit}); "
            "refreshing what is derived from it"
        ]
    action = {
        "clone": f"clone it to {plan.sibling_root} and check out {plan.new.short_commit}",
        "checkout": f"move {plan.sibling_root} to {plan.new.short_commit} (detached)",
        "none": f"{plan.sibling_root} is already at {plan.new.short_commit}",
    }[plan.sibling_action]
    lines.append(f"sibling checkout: {action}")
    if plan.baseline is None:
        lines.append("new or removed wheels: no earlier revision of the pin found to compare with")
    elif plan.baseline != plan.new.commit:
        lines.append(
            f"new or removed wheels: compared with {plan.baseline[:12]} ({plan.baseline_from})"
        )
    for pin, other in plan.others:
        verb = "clone the missing" if other == "clone" else "move"
        lines.append(
            f"sibling checkout: {verb} {pin.repo} to its pinned {pin.ref} ({pin.short_commit})"
        )
    return lines


def execute(root: Path, plan: Plan, tools: Tools, summary: Summary) -> None:
    """Carry the plan out; raises :class:`BumpError` at the first step that fails."""
    steps = 7
    _say(f"[2/{steps}] write {PINS_RELATIVE_PATH}")
    if plan.pin_changes:
        write_pin(root, plan.new)

    _say(f"[3/{steps}] place the sibling checkout(s)")
    place_checkout(plan.sibling_root, plan.new, tools.repo_url(tools.owner, plan.repo))
    for pin, _action in plan.others:
        place_checkout(root.parent / pin.repo, pin, tools.repo_url(tools.owner, pin.repo))
    try:
        sibling = read_sibling(plan.new, plan.sibling_root)
    except ReleaseTrainError as exc:
        raise BumpError(str(exc)) from exc
    _check_release_version(sibling)
    before = (
        package_locations(plan.sibling_root, plan.baseline) if plan.baseline is not None else None
    )
    # Before the lock: a wheel that is not wired in is the likeliest reason for
    # `uv lock` to fail, and the note has to be on screen when it does.
    manual, info = wheel_notes(root, sibling, before)
    summary.manual.extend(manual)
    summary.info.extend(info)

    _say(f"[4/{steps}] sync the version floors in pyproject.toml")
    summary.floors = sync_floors(root)

    _say(
        f"[5/{steps}] refresh uv.lock to the released versions, refresh "
        f"{LICENSES_RELATIVE_PATH}, and install from the lock"
    )
    try:
        siblings, _ = load_siblings(root)  # sync_floors has just checked them
    except ReleaseTrainError as exc:
        raise BumpError(str(exc)) from exc
    _run(tools, root, lock_command(siblings))
    summary.manual.extend(refresh_licenses(tools, root))
    _run(tools, root, INSTALL_COMMAND)

    _say(f"[6/{steps}] regenerate the step-handler fixture and the generated docs")
    ids_before = baseline_handler_ids(root)
    _run(tools, root, FIXTURE_COMMAND)
    _run(tools, root, DOCS_COMMAND)
    ids_after = handler_ids(root)
    summary.handlers_added = sorted(ids_after - ids_before)
    summary.handlers_removed = sorted(ids_before - ids_after)
    summary.manual.extend(
        handler_test_notes(root, set(summary.handlers_added), set(summary.handlers_removed))
    )

    _say(f"[7/{steps}] run the checks CI runs")
    for command in CHECK_COMMANDS:
        if command == LICENSES_CHECK_COMMAND:
            result = tools.run(command, root)
            if result.returncode != 0:
                summary.manual.append(
                    f"`{' '.join(command)}` (licenses:python:verify) failed; fix what it names, "
                    f"run `task licenses:python` and commit {LICENSES_RELATIVE_PATH}. "
                    f"Its output ended:\n{_tail(result.output, 10)}"
                )
            continue
        _run(tools, root, command)


def print_summary(root: Path, summary: Summary, *, failed: bool) -> None:
    """What changed and what is left for a human."""
    plan = summary.plan
    _say("")
    _say("Summary" if not failed else "What was done before the failure")
    for line in describe_plan(plan)[:1]:
        _say(f"  {line}")
    if summary.floors:
        _say(f"  version floors: {len(summary.floors)} moved, for example {summary.floors[0]}")
    elif not failed:
        _say("  version floors: already matched")
    if summary.handlers_added:
        _say(f"  handlers added: {', '.join(summary.handlers_added)}")
    if summary.handlers_removed:
        _say(f"  handlers removed: {', '.join(summary.handlers_removed)}")
    for line in summary.info:
        _say(f"  {line}")
    files = changed_files(root)
    if files is not None:
        _say(f"  files changed in this checkout: {len(files) or 'none'}")
        for line in files:
            _say(f"    {line}")
    _say("")
    if summary.manual:
        _say("Needs a human:")
        for index, note in enumerate(summary.manual, start=1):
            _say(f"  {index}. " + note.replace("\n", "\n       "))
    elif not failed:
        _say("Needs a human: nothing was detected.")
    if not failed:
        tests = " ".join(test.path for test in HANDLER_LIST_TESTS)
        version = plan.new.ref.removeprefix("v")
        short = plan.repo.removeprefix("hegemony-").replace("-", " ")
        _say("")
        _say("Next:")
        _say(f"  - run the tests: uv run pytest {tests} tests/docs tests/release -q")
        _say(f'  - review the diff and commit, e.g. "build(deps): pin {short} {version}"')
        _say('    (use "fix(deps): ..." when the bump brings a security fix, or it ships nothing)')
        if files is not None and any(line.endswith(LICENSES_RELATIVE_PATH) for line in files):
            _say(
                f"  - {LICENSES_RELATIVE_PATH} changed, which the docs freshness check maps to "
                "software-bill-of-materials (docs/development/sbom.md); when only versions "
                "moved, add a trailer such as\n"
                '    "Docs-Not-Needed: the bump only moves pinned versions in the lockfile '
                'and licence map"'
            )
        _say("Nothing was committed or pushed.")


def main(argv: list[str] | None = None) -> int:
    """Run the bump; return the process exit code."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("repo", help="plugin repository to bump, e.g. hegemony-step-plugins")
    parser.add_argument("tag", nargs="?", help="release tag vX.Y.Z (default: the latest one)")
    parser.add_argument(
        "--dry-run", action="store_true", help="resolve and check, then stop; change nothing"
    )
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="platform repository root")
    parser.add_argument(
        "--owner",
        default=os.environ.get("GITHUB_REPOSITORY_OWNER") or DEFAULT_OWNER,
        help="GitHub owner of the plugin repositories (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    if args.tag is not None:
        try:
            parse_version(args.tag.removeprefix("v"))
        except ReleaseTrainError:
            parser.error(f"{args.tag!r} is not a release tag of the form vX.Y.Z")
        if not args.tag.startswith("v"):
            args.tag = f"v{args.tag}"

    token = os.environ.get("SIBLING_REPOS_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    tools = Tools(tags=GitHubResolver(token), owner=args.owner)
    return bump(args.root.resolve(), args.repo, args.tag, tools, dry_run=args.dry_run)


def bump(root: Path, repo: str, tag: str | None, tools: Tools, *, dry_run: bool = False) -> int:
    """Plan, then execute unless ``dry_run``; print the outcome and return an exit code."""
    _say("[1/7] resolve the tag and check the sibling checkouts")
    try:
        plan = make_plan(root, repo, tag, tools)
    except BumpError as exc:
        _fail("step 1 (nothing was changed)", exc)
        return 1
    for line in describe_plan(plan):
        _say(f"  {line}")
    if dry_run:
        _say("dry run: nothing was changed")
        return 0

    summary = Summary(plan=plan)
    try:
        execute(root, plan, tools, summary)
    except BumpError as exc:
        _fail("the step above", exc)
        print_summary(root, summary, failed=True)
        _say("")
        _say("Fix the cause and run the same command again; it picks up where the files are.")
        return 1
    print_summary(root, summary, failed=False)
    return 0


def _fail(where: str, exc: BumpError) -> None:
    print(f"error: {where} failed: {exc}", file=sys.stderr)
    if exc.detail:
        for line in exc.detail.splitlines():
            print(f"    {line}", file=sys.stderr)
