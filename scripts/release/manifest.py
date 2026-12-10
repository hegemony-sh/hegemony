# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Build ``hegemony-release.json``, and gate a release on what it would say.

The manifest is the platform's statement of what it was built with: its own
version and images, the SDK version of every plugin repository, and for each of
those repositories the released tag, its commit, and every wheel that release
published with its checksum. The demo repository adopts a platform release by
reading this file, so its shape (``schema_version`` 1) is a contract and never
references anything but this repository and its plugin siblings.

``build`` is strict, because it runs inside ``scripts/bump-version.sh`` -- the
semantic-release ``prepareCmd`` -- before anything is tagged: every pinned ref
must be the tag ``v<release version>`` of its repository (the version every
package but the SDK carries; the step SDK has its own), that tag must point at the
pinned commit, the release under it must publish a wheel for every package, and
the host's version floors must admit every pinned version. Any of those failing
aborts the release with the reason, which beats a release whose manifest claims
a wheel nobody published.

``--check`` is what CI runs on every pull request. It needs no network: it
verifies the pins parse, the sibling checkouts sit at the pinned commits, the
versions are readable and the floors are satisfied, and it only *warns* about a
ref that is not a release tag -- ``main`` legitimately pins branches and
merge commits between releases.

Usage::

    python3 scripts/release/build-release-manifest.py build [--version X.Y.Z]
    python3 scripts/release/build-release-manifest.py --check
    python3 scripts/release/build-release-manifest.py build --output PATH --root DIR

The plugin repositories are public, so ``build`` needs no credential. A token in
``SIBLING_REPOS_TOKEN`` or ``GITHUB_TOKEN`` is used when set; it travels in a git
config environment variable and an ``Authorization`` header, never on a command
line or in a log line.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from scripts.release.pins import (
    PINS_RELATIVE_PATH,
    REPO_ROOT,
    TAG_RE,
    ReleaseTrainError,
    Sibling,
    floor_violations,
    git_head,
    load_pins,
    normalize_name,
    parse_version,
    pinned_versions,
    read_sibling,
)

SCHEMA_VERSION = 1
OUTPUT_NAME = "hegemony-release.json"
DEFAULT_OWNER = "hegemony-sh"
#: Every image the release pipeline publishes (docs/development/release-process.md,
#: "Docker Images"), as ``ghcr.io/<owner>/hegemony/<image>:<version>``.
IMAGES = ("api", "worker", "scheduler", "ui", "egress-nflog")
SUMS_ASSET = "SHA256SUMS"
_TIMEOUT = 30


class ResolverError(RuntimeError):
    """A tag or release-asset lookup failed; the message never carries the token."""


class ReleaseNotFoundError(ResolverError):
    """GitHub answered that there is no such release, or that it lacks the asset.

    Unlike other lookup failures (a refused token, a rate limit, the network),
    this is a definite answer, so a search over releases may move on.
    """


class Resolver(Protocol):
    """The two network questions ``build`` asks of a plugin repository."""

    def tag_commit(self, repo_url: str, tag: str) -> str | None:
        """The commit ``tag`` points at in the repository, or ``None`` if there is no such tag."""

    def sha256sums(self, owner: str, repo: str, tag: str) -> str:
        """The text of the ``SHA256SUMS`` asset of the release published under ``tag``."""


# --- the real resolver -----------------------------------------------------------


class _StripAuthOnExternalRedirect(urllib.request.HTTPRedirectHandler):
    """Drop the Authorization header when a redirect leaves api.github.com.

    The asset endpoint answers with a 302 to a pre-signed CDN URL that rejects a
    request carrying both its signature and an Authorization header -- and the
    token has no business leaving api.github.com anyway. (The same handler the
    demo repository's wheel pinning uses.)
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        redirect = super().redirect_request(req, fp, code, msg, headers, newurl)
        target = urllib.parse.urlsplit(newurl)
        on_api = (target.scheme, target.hostname) == (
            "https",
            "api.github.com",
        ) and target.port in (
            None,
            443,
        )
        if redirect is not None and not on_api:
            redirect.remove_header("Authorization")
        return redirect


class GitHubResolver:
    """Resolve tags with ``git ls-remote`` and read release assets through the API.

    The API asset endpoint, asked for an ``application/octet-stream``, serves an
    asset of a public or a private repository alike; the browser download URL
    ignores tokens on private repositories, which is why it is not used.
    """

    def __init__(self, token: str = "") -> None:
        self._token = token
        self._opener = urllib.request.build_opener(_StripAuthOnExternalRedirect())
        # The token as sent to git (basic auth) and to the API (bearer): both are
        # scrubbed from anything this class reports.
        self._basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        self._secrets = [token, self._basic] if token else []

    def _scrub(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text

    def _ls_remote_tags(self, repo_url: str, *patterns: str) -> str:
        """The output of ``git ls-remote --tags`` for the repository, token kept out of sight."""
        env = dict(os.environ)
        if self._token:
            env.update(
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {self._basic}",
            )
        env.setdefault("GIT_TERMINAL_PROMPT", "0")
        try:
            result = subprocess.run(
                ["git", "ls-remote", "--tags", repo_url, *patterns],
                capture_output=True,
                text=True,
                env=env,
                check=False,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ResolverError(
                f"git ls-remote {repo_url} failed: {self._scrub(str(exc))}"
            ) from exc
        if result.returncode != 0:
            detail = self._scrub(result.stderr.strip()) or f"exit status {result.returncode}"
            raise ResolverError(f"git ls-remote {repo_url} failed: {detail}")
        return result.stdout

    def tag_commit(self, repo_url: str, tag: str) -> str | None:  # noqa: D102
        output = self._ls_remote_tags(repo_url, f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
        return _parse_ls_remote(output, tag)

    def release_tags(self, repo_url: str) -> list[str]:
        """Every release tag (``vX.Y.Z``) of the repository, oldest version first."""
        return _parse_release_tags(self._ls_remote_tags(repo_url, "refs/tags/v*"))

    def _request(self, url: str, accept: str) -> urllib.request.Request:
        request = urllib.request.Request(url)
        request.add_header("Accept", accept)
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        if self._token:
            request.add_header("Authorization", f"Bearer {self._token}")
        return request

    def sha256sums(self, owner: str, repo: str, tag: str) -> str:  # noqa: D102
        release_url = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}"
        try:
            with self._opener.open(
                self._request(release_url, "application/vnd.github+json"), timeout=_TIMEOUT
            ) as response:
                release = json.load(response)
        except urllib.error.HTTPError as exc:
            hint = " (or the token cannot read the repository)" if exc.code == 404 else ""
            error = ReleaseNotFoundError if exc.code == 404 else ResolverError
            raise error(
                f"{owner}/{repo}: no release published under {tag}{hint}: HTTP {exc.code}"
            ) from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise ResolverError(
                f"{owner}/{repo}: cannot read the release under {tag}: {self._scrub(str(exc))}"
            ) from exc
        asset = next((a for a in release.get("assets", []) if a.get("name") == SUMS_ASSET), None)
        if asset is None:
            raise ReleaseNotFoundError(
                f"{owner}/{repo}: release {tag} publishes no {SUMS_ASSET} asset"
            )
        try:
            with self._opener.open(
                self._request(asset["url"], "application/octet-stream"), timeout=_TIMEOUT
            ) as response:
                return response.read().decode("utf-8")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise ResolverError(
                f"{owner}/{repo}: cannot download {SUMS_ASSET} of {tag}: {self._scrub(str(exc))}"
            ) from exc

    def release_asset(self, owner: str, repo: str, tag: str, name: str) -> bytes:
        """The bytes of the asset called ``name`` of the release published under ``tag``."""
        release_url = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}"
        try:
            with self._opener.open(
                self._request(release_url, "application/vnd.github+json"), timeout=_TIMEOUT
            ) as response:
                release = json.load(response)
            asset = next((a for a in release.get("assets", []) if a.get("name") == name), None)
            if asset is None:
                raise ResolverError(f"{owner}/{repo}: release {tag} publishes no asset {name}")
            with self._opener.open(
                self._request(asset["url"], "application/octet-stream"), timeout=_TIMEOUT
            ) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise ResolverError(
                f"{owner}/{repo}: cannot read {name} of {tag}: HTTP {exc.code}"
            ) from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise ResolverError(
                f"{owner}/{repo}: cannot read {name} of {tag}: {self._scrub(str(exc))}"
            ) from exc


def _parse_ls_remote(output: str, tag: str) -> str | None:
    """The commit for ``tag`` from ``git ls-remote`` output.

    An annotated tag lists twice -- the tag object and, under ``^{}``, the commit
    it peels to; a lightweight tag lists once, already as the commit.
    """
    plain: str | None = None
    peeled: str | None = None
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        sha, ref = parts
        if ref == f"refs/tags/{tag}^{{}}":
            peeled = sha
        elif ref == f"refs/tags/{tag}":
            plain = sha
    return peeled or plain


def _parse_release_tags(output: str) -> list[str]:
    """The ``vX.Y.Z`` tags in ``git ls-remote --tags`` output, sorted by version.

    Anything that is not a plain release tag (a prerelease, a peeled ``^{}``
    line) is left out, the same set Renovate's *plugin pins* rule admits.
    """
    tags: set[str] = set()
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) != 2 or not parts[1].startswith("refs/tags/"):
            continue
        tag = parts[1].removeprefix("refs/tags/")
        if TAG_RE.match(tag):
            tags.add(tag)
    return sorted(tags, key=lambda tag: parse_version(tag.removeprefix("v")))


def parse_sha256sums(text: str) -> dict[str, str]:
    """``{wheel file name: sha256}`` from ``sha256sum dist/*.whl`` output."""
    sums: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        digest, path = parts
        name = path.rpartition("/")[2]
        if name.endswith(".whl"):
            sums[name] = digest
    return sums


def wheel_for(package_name: str, version: str, sums: dict[str, str]) -> tuple[str, str] | None:
    """The ``(file name, sha256)`` of the wheel for a package version, if the release has one.

    Wheel file names carry the distribution name with runs of ``-``/``_``/``.``
    collapsed to ``_`` (PEP 427), so the match normalises both sides.
    """
    wanted = normalize_name(package_name)
    for name, digest in sums.items():
        parts = name[: -len(".whl")].split("-")
        if len(parts) >= 2 and normalize_name(parts[0]) == wanted and parts[1] == version:
            return name, digest
    return None


# --- inspection ----------------------------------------------------------------


@dataclass
class Report:
    """What an inspection found: the manifest it would publish and why it must not."""

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    manifest: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        """Whether nothing blocks the release (warnings do not)."""
        return not self.errors


#: The platform's own version: ``X.Y.Z``, or a release candidate ``X.Y.Z-rc.N``
#: as semantic-release writes it on ``next``. Plugin versions stay plain
#: ``X.Y.Z`` (``parse_version``): their one-minor windows only mean something
#: for those.
PLATFORM_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:-rc\.\d+)?$")


def platform_version(root: Path) -> str:
    """The version ``pyproject.toml`` declares for the platform."""
    pyproject = root / "pyproject.toml"
    try:
        version = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    except (FileNotFoundError, KeyError, tomllib.TOMLDecodeError) as exc:
        raise ReleaseTrainError(f"{pyproject}: cannot read [project] version ({exc})") from exc
    if not PLATFORM_VERSION_RE.match(str(version)):
        raise ReleaseTrainError(
            f"{pyproject}: {str(version)!r} is not a platform version (X.Y.Z or X.Y.Z-rc.N)"
        )
    return str(version)


def _sibling_root(root: Path, repo: str) -> Path:
    # The same layout CI's checkout-siblings action produces: ../<repo> beside the
    # repository root (symlinked there, in CI, from _<repo> inside the workspace).
    return root.parent / repo


def _packages_entry(
    sibling: Sibling,
    owner: str,
    sums_of: Callable[[str], dict[str, str] | None] | None,
    report: Report,
) -> list[dict[str, Any]]:
    """The manifest's package list, each wheel taken from the release that published it.

    A plugin repository releases only the packages that changed, so a package
    at an older version than the tag's is in the release named after its own
    version. ``sums_of`` answers a tag's parsed ``SHA256SUMS``, or ``None`` when
    the lookup failed (already reported); ``None`` itself skips the wheel check.
    """
    entries: list[dict[str, Any]] = []
    for package in sibling.packages:
        entry: dict[str, Any] = {"name": package.name, "version": package.version}
        if sums_of is not None:
            tag = f"v{package.version}"
            sums = sums_of(tag)
            if sums is None:
                continue
            found = wheel_for(package.name, package.version, sums)
            if found is None:
                report.errors.append(
                    f"{sibling.pin.repo}: release {tag} publishes no wheel for "
                    f"{package.name} {package.version} ({package.location}); {SUMS_ASSET} lists "
                    f"{', '.join(sorted(sums)) or 'nothing'}"
                )
                continue
            wheel_name, digest = found
            entry["wheel"] = (
                f"https://github.com/{owner}/{sibling.pin.repo}/releases/download/"
                f"{tag}/{wheel_name}"
            )
            entry["sha256"] = digest
        entries.append(entry)
    return entries


def _release_sums(
    resolver: Resolver, owner: str, repo: str, report: Report
) -> Callable[[str], dict[str, str] | None]:
    """A lookup of each release's ``SHA256SUMS``, fetched once per tag.

    A failed lookup is reported once and answers ``None`` from then on.
    """
    cache: dict[str, dict[str, str] | None] = {}

    def sums_of(tag: str) -> dict[str, str] | None:
        if tag not in cache:
            try:
                cache[tag] = parse_sha256sums(resolver.sha256sums(owner, repo, tag))
            except ResolverError as exc:
                report.errors.append(f"{repo}: {exc}")
                cache[tag] = None
        return cache[tag]

    return sums_of


def inspect(
    root: Path,
    *,
    build: bool,
    resolver: Resolver | None = None,
    owner: str = DEFAULT_OWNER,
    version: str | None = None,
    head_of: Callable[[Path], str | None] = git_head,
) -> Report:
    """Inspect the pins, the siblings and the floors; in ``build`` mode also the releases.

    Args:
        root: The platform repository root; siblings are read from ``root.parent``.
        build: Strict release mode. ``False`` is ``--check``: offline, tag refs optional.
        resolver: Answers the network questions in build mode; unused otherwise.
        owner: The GitHub owner the repositories and images live under.
        version: The platform version to record; defaults to ``pyproject.toml``'s.
        head_of: How to read a checkout's commit (injectable for tests).
    """
    report = Report()
    pins_path = root / PINS_RELATIVE_PATH
    try:
        pins = load_pins(pins_path)
        version = version or platform_version(root)
    except ReleaseTrainError as exc:
        report.errors.append(str(exc))
        return report
    if build and resolver is None:
        raise ValueError("build mode needs a resolver")

    siblings: list[Sibling] = []
    plugins: list[dict[str, Any]] = []
    for pin in pins:
        sibling_root = _sibling_root(root, pin.repo)
        try:
            sibling = read_sibling(pin, sibling_root)
        except ReleaseTrainError as exc:
            report.errors.append(str(exc))
            continue
        siblings.append(sibling)

        head = head_of(sibling_root)
        if head is None:
            report.errors.append(f"{pin.repo}: {sibling_root} is not a git checkout")
        elif head != pin.commit:
            report.errors.append(
                f"{pin.repo}: the checkout at {sibling_root} is at {head[:12]} but "
                f"{PINS_RELATIVE_PATH} pins {pin.short_commit}; the versions it reports "
                "would not be the pinned ones"
            )

        tag = sibling.expected_tag
        repo_url = f"https://github.com/{owner}/{pin.repo}"
        ref_is_release_tag = pin.ref == tag
        if not ref_is_release_tag:
            message = (
                f"{pin.repo}: ref {pin.ref!r} is not the release tag {tag} "
                f"(the highest version its packages carry, {sibling.release_version}; "
                f"{sibling.sdk.name} is {sibling.sdk.version})"
            )
            if build:
                report.errors.append(message + "; a release needs the pin at that tag")
            elif pin.is_tag:
                report.errors.append(
                    message + "; a tag ref must be the tag of the checked-out version"
                )
            else:
                report.warnings.append(
                    message + "; fine between releases, a release will need the tag"
                )

        sums_of: Callable[[str], dict[str, str] | None] | None = None
        if build:
            assert resolver is not None
            try:
                remote = resolver.tag_commit(repo_url, tag)
            except ResolverError as exc:
                report.errors.append(f"{pin.repo}: {exc}")
                remote = None
            else:
                if remote is None:
                    report.errors.append(
                        f"{pin.repo}: tag {tag} does not exist in {repo_url} (pinned ref "
                        f"{pin.ref!r}, commit {pin.short_commit}); release the plugin repository "
                        "first, then pin its tag"
                    )
                elif remote != pin.commit:
                    report.errors.append(
                        f"{pin.repo}: tag {tag} in {repo_url} points at {remote[:12]} but "
                        f"{PINS_RELATIVE_PATH} pins {pin.short_commit}; the pin must be exactly "
                        "the released commit"
                    )
            if remote is not None and remote == pin.commit:
                sums_of = _release_sums(resolver, owner, pin.repo, report)
                # The pinned release must publish its SHA256SUMS even when no
                # package's wheel is looked up in it (a repository that ships
                # only its SDK); the lookup is cached for the packages below.
                sums_of(tag)

        plugins.append(
            {
                "repo": pin.repo,
                "tag": tag,
                "commit": pin.commit,
                "packages": _packages_entry(sibling, owner, sums_of, report),
            }
        )
        report.notes.append(
            f"{pin.repo} @ {pin.ref} ({pin.short_commit}): {sibling.sdk.name} {sibling.sdk.version}, "
            f"{len(sibling.packages)} package(s)"
        )

    try:
        report.errors.extend(floor_violations(root / "pyproject.toml", pinned_versions(siblings)))
    except ReleaseTrainError as exc:
        report.errors.append(str(exc))

    report.manifest = {
        "schema_version": SCHEMA_VERSION,
        "platform": {
            "version": version,
            "images": {image: f"ghcr.io/{owner}/hegemony/{image}:{version}" for image in IMAGES},
        },
        "sdks": {sibling.sdk.name: sibling.sdk.version for sibling in siblings},
        "plugins": plugins,
    }
    return report


# --- CLI -----------------------------------------------------------------------


def _emit(kind: str, message: str) -> None:
    # Workflow commands annotate the run; the plain form reads better in a shell.
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::{kind}::{message}", file=sys.stderr)
    else:
        print(f"{kind}: {message}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """Run ``build`` or ``--check``; return the process exit code."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "mode", nargs="?", choices=["build"], help="build the manifest (strict; needs network)"
    )
    parser.add_argument(
        "--check", action="store_true", help="verify the pins, siblings and floors offline"
    )
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="platform repository root")
    parser.add_argument("--version", help="platform version to record (default: pyproject.toml)")
    parser.add_argument(
        "--owner",
        default=os.environ.get("GITHUB_REPOSITORY_OWNER") or DEFAULT_OWNER,
        help="GitHub owner of the repositories and images (default: %(default)s)",
    )
    parser.add_argument(
        "--output", type=Path, help=f"where to write the manifest (default: <root>/{OUTPUT_NAME})"
    )
    args = parser.parse_args(argv)
    if bool(args.mode) == args.check:
        parser.error("choose exactly one of: build, --check")

    root = args.root.resolve()
    build = args.mode == "build"
    resolver: Resolver | None = None
    if build:
        token = os.environ.get("SIBLING_REPOS_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        resolver = GitHubResolver(token)
    report = inspect(root, build=build, resolver=resolver, owner=args.owner, version=args.version)

    for note in report.notes:
        print(note)
    for warning in report.warnings:
        _emit("warning", warning)
    for error in report.errors:
        _emit("error", error)
    if not report.ok:
        what = "release manifest" if build else "release train check"
        print(
            f"{what}: {len(report.errors)} problem(s); see docs/development/release-process.md",
            file=sys.stderr,
        )
        return 1
    if build:
        assert report.manifest is not None
        output = args.output or root / OUTPUT_NAME
        output.write_text(json.dumps(report.manifest, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {output}")
    else:
        suffix = f" ({len(report.warnings)} warning(s))" if report.warnings else ""
        print(f"✓ pins, sibling checkouts and version floors are consistent{suffix}")
    return 0
