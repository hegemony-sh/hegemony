# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What the deploy tree references, and what the allowlists say about it.

Two consumers read the deployment surface, and they must see exactly the same
thing:

* ``scripts/check-image-licenses.py`` -- the licence gate. Every image and OS
  package must be allow-listed, or the build fails.
* ``scripts/sbom/deployment.py`` -- the SBOM generator. Every image and OS
  package becomes a component in the bill of materials.

A second, independently written parser is the failure mode this module exists to
prevent. The two would drift the first time a Dockerfile used a form only one of
them understood, and the drift would be silent in the direction that matters: an
image the gate reviewed but the SBOM omitted, or the reverse. Both now derive
their view from the functions here, so a parsing gap is a gap in both at once
and shows up in both test suites.

Implementation lives in a module rather than in ``check-image-licenses.py``
because a hyphenated filename is not importable -- the same reason
:mod:`scripts.license_policy` exists next to ``scripts/first-party-packages.py``.
Loading the hyphenated script through :mod:`importlib` is not a substitute: the
module must also be registered in :data:`sys.modules` before it executes, or
``@dataclass`` raises while resolving its own annotations.

Deliberately stdlib-only. Both consumers run in the cheap static-checks CI job
and in pre-commit, where a dependency install is not available.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Capture the rest of the line, not the first whitespace-delimited token: a
# compose tag may legitimately contain a space, as in the shell-expansion form
# `image: repo:${TAG:?TAG must be set}`. Trailing comments are stripped below.
_IMAGE_RE = re.compile(r"^\s*image:\s*(.+?)\s*$", re.MULTILINE)
# Four ways a Dockerfile can spell the same instruction, all of which build
# identically and any of which would otherwise walk an unreviewed image past
# this gate:
#   - keywords are case-insensitive, so `from` == `FROM`;
#   - leading whitespace before an instruction is ignored by the parser;
#   - flags are position-independent, so `--chown` may precede `--from`;
#   - `FROM` takes flags too, such as `--platform=$BUILDPLATFORM`.
#
# The base and its optional `AS <alias>` come out of one match, so the two can
# never be paired up wrongly -- which is what happens when a separate scan for
# aliases is zipped against a scan for bases and some FROM has no alias.
_COPY_FROM_RE = re.compile(r"^\s*COPY\s+(?:--\S+\s+)*?--from=(\S+)", re.MULTILINE | re.IGNORECASE)
_FROM_STAGE_RE = re.compile(
    r"^\s*FROM\s+(?:--\S+\s+)*(?P<base>\S+)(?:\s+AS\s+(?P<alias>\S+))?",
    re.MULTILINE | re.IGNORECASE,
)
# One COPY instruction, captured whole. The operands are parsed rather than
# matched, because a fixed-arity pattern gets two valid forms wrong: `COPY
# --from=ctx a b /dest/` has two sources and matched nothing at all, and the JSON
# form `COPY --from=ctx ["a", "/dest"]` matched a fragment with its bracket and
# comma still attached. Docker's rule is simple enough to apply directly -- the
# last operand is the destination and every earlier one is a source.
_COPY_INSTRUCTION_RE = re.compile(r"^\s*COPY\s+(?P<rest>.+?)\s*$", re.MULTILINE | re.IGNORECASE)
_COPY_FLAG_RE = re.compile(r"\s*(--[^\s]+)")
_RUN_RE = re.compile(r"^\s*RUN\s", re.IGNORECASE)
# `<<EOF`, `<<-EOF`, `<<"EOF"`: the opening of a heredoc, whose body is shell
# input rather than Dockerfile instructions.
_HEREDOC_RE = re.compile(r"<<-?\s*(?P<delimiter>\"[^\"]+\"|'[^']+'|[A-Za-z_][A-Za-z0-9_]*)")
# A Debian/Alpine package name, with an optional `=version` or `@version` pin.
# Anchoring on this shape keeps shell noise (redirects, paths, globs) out of the
# package list without hand-listing every operator, and -- unlike the previous
# "skip any token containing =" guard -- it does not drop pinned packages.
_PACKAGE_RE = re.compile(r"^([a-zA-Z0-9][a-zA-Z0-9+._-]*)(?:[=@]([^\s]*))?$")
_EXPANSION_RE = re.compile(r"\$\{[^}]*\}")

# The manager is captured, not just matched, because it decides the package
# namespace: `apt-get install` names a Debian package and `apk add` an Alpine
# one, and the two ecosystems reuse names for different software. A single
# `os-package` notion would be wrong in an SBOM, where the package URL carries
# the distribution.
_INSTALL_RE = re.compile(r"\b(apt-get\s+install|apt\s+install|apk\s+add)\b(.*)")
_CONTINUATION_RE = re.compile(r"\\\s*\n\s*")
_SEPARATOR_RE = re.compile(r"&&|\|\||[;|]")

# `ARG NAME=value` in a Dockerfile. Values are read so that a reference like
# `golang:${GO_VERSION}-bookworm@${GO_IMAGE_DIGEST}` can be resolved to the
# version it actually builds; the licence gate does not need this, but a bill of
# materials that recorded the literal `${GO_VERSION}` would be useless.
_ARG_RE = re.compile(r"^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)=(\S*)\s*$", re.MULTILINE)
_ARG_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}|\$([A-Za-z_][A-Za-z0-9_]*)")

# `go install <module>/<command>@v<version>`, or the same program fetched with
# `go get <module>/<command>@v<version>` into a throwaway module and compiled
# there with `go build ... <module>/<command>` -- the form a Dockerfile uses
# when it must raise one of the program's dependencies, which `go install
# ...@version` cannot. Programs built either way end up in the worker image,
# where nothing else can see them -- pip-licenses reads PyPI metadata,
# license-checker reads npm metadata, and the OS-package gate reads apt and apk.
# A `go get` argument is a program only when a `go build` in the same file
# compiles it; the others (golang.org/x/net@v0.60.0) are dependency versions.
_GO_INSTALL_RE = re.compile(r"\bgo\s+install\s+(\S+?)@(\S+)")
_GO_GET_RE = re.compile(r"\bgo\s+get\s+([^&|;]*)")
_GO_BUILD_RE = re.compile(r"\bgo\s+build\s+([^&|;]*)")
# `git clone ... --branch v<version> ... <url>` followed by a build, as docker/cli
# is built here. The commit is verified separately in the same RUN; both are
# recorded because a tag is mutable and the commit is what was actually built.
#
# Two separate searches within one command rather than one ordered pattern:
# `git clone <url> --branch v1` and `git clone -b v1 <url>` are both ordinary
# spellings, and a pattern requiring `--branch` before the URL matches neither --
# which would drop a whole shipped program from the inventory without a word.
_GIT_CLONE_RE = re.compile(r"\bgit\s+clone\b([^&|;]*)")
_CLONE_BRANCH_RE = re.compile(r"(?:--branch|(?<!\S)-b)[=\s]+\"?([^\s\"]+)\"?")
_CLONE_URL_RE = re.compile(r"(?<![\w=])((?:https?://|git@|ssh://)\S+?\.git)\b")


@dataclass(frozen=True)
class Entry:
    """One allowlist line: what it is, its licence, how it is used, and why."""

    repository: str
    license_id: str
    tier: str
    statement: str


@dataclass(frozen=True)
class Reference:
    """An image reference found in the deploy tree, and the file it came from.

    ``repository`` is the reference with tag and digest removed, which is what
    the allowlist is keyed on. ``raw`` keeps the reference exactly as written --
    tag, digest, shell expansion and all -- because that is the only place the
    version lives, and a bill of materials without versions is not one.

    ``role`` says what the reference does to the image that gets published:

    ``runtime-base``
        The final ``FROM``. Every byte of it is in the published image.
    ``copied-in``
        A ``COPY --from=<registry ref>`` inside the final stage. Only the copied
        paths ship, but they do ship.
    ``build-stage``
        A ``FROM`` (or a ``COPY --from``) in an earlier stage. None of its bytes
        reach the published image; only whatever the final stage copies out of
        it does. The Go toolchain image is the case that makes this distinction
        matter: it compiles two binaries into the worker image and is then
        discarded, so listing it as content of the worker image would be false.
    ``service``
        A compose ``image:``. The operator's Docker pulls it; Hegemony conveys
        none of its bytes.

    ``service`` and ``profiles`` are filled in for a compose ``image:`` only. A
    profile-gated service is not started by a plain ``up``, which ``scope`` cannot
    express: scope says whether the bytes are in the artefact, and this says
    whether a deployment runs them. Recording it separately keeps both true rather
    than overloading one field with two questions.
    """

    repository: str
    raw: str
    source: Path
    role: str = "service"
    service: str = ""
    profiles: tuple[str, ...] = ()


@dataclass(frozen=True)
class PackageInstall:
    """An OS package a first-party Dockerfile installs, and where.

    ``manager`` is ``apt`` or ``apk``; ``version`` is the ``=``/``@`` pin when
    the Dockerfile gives one, and empty otherwise. Almost every install here is
    unpinned, which is a fact about the deployment rather than a gap in the
    parser: the version is whatever the base image's package index resolved at
    build time, and no text in this repository knows it.
    """

    package: str
    manager: str
    version: str
    source: Path


@dataclass(frozen=True)
class SourceBuild:
    """A program a first-party Dockerfile compiles from upstream source.

    The worker image builds ``shoutrrr`` and the Docker CLI from source rather
    than taking upstream release assets, so that both link a patched Go stdlib.
    That decision moves two whole programs out of the reach of every other
    inventory in this repository: they are neither PyPI nor npm distributions,
    they are not installed by apt or apk, and they are not the base image. This
    dataclass is the only record that they ship.

    ``package_path`` and ``module`` are different things and both are kept.
    ``go install github.com/nicholas-fedor/shoutrrr/shoutrrr@v0.17.0`` names a
    *command package* inside a module whose path is
    ``github.com/nicholas-fedor/shoutrrr``, and it is the module that advisories
    and package URLs identify. A module path cannot be recovered from an install
    path in general -- ``golang.org/x/tools/cmd/stringer`` and a vanity domain give
    no clue where the module ends -- so ``module`` is filled in only for the hosts
    where the boundary is certain (see :func:`_module_root`) and left empty
    otherwise, rather than guessed at by counting segments.
    """

    ecosystem: str
    package_path: str
    module: str
    version: str
    revision: str
    source: Path


def is_local_only(relative: Path) -> bool:
    """Whether a path under ``deploy/`` is a working-tree file rather than a source.

    Two conventions in this repository's ``.gitignore`` mark a file as one
    developer's local business: a ``docker-compose.override.yml`` (\"Don't ignore
    docker-compose.yml, but ignore overrides\") and anything under a dot-prefixed
    directory such as ``deploy/compose/.local/`` (\"Local development credentials
    and data\").

    Skipping them is a determinism requirement, not tidiness. Every consumer here
    globs the tree, so an ignored compose overlay in a working directory would add
    components to a generated inventory that is meant to be a function of the
    committed files -- making ``sbom:verify`` fail for the one developer who has
    that file, with a message that says nothing about why. It is the same class of
    ambient state as a stray environment variable, which the generator refuses for
    the same reason.

    Filtering by convention rather than by asking git keeps the parser working in
    an exported tarball and out of a subprocess.
    """
    parts = relative.parts
    return any(part.startswith(".") for part in parts[:-1]) or parts[-1] in (
        "docker-compose.override.yml",
        "docker-compose.override.yaml",
    )


def _deploy_files(repo_root: Path) -> list[Path]:
    """Compose files and Dockerfiles under ``deploy/``, in a stable order.

    Sorted so that both consumers see references in the same order on every
    filesystem: :meth:`Path.rglob` yields in directory order, which differs
    between machines and would make generated output non-reproducible.
    """
    root = repo_root / "deploy"
    if not root.is_dir():
        return []
    return [
        path
        for path in sorted(root.rglob("*"))
        if path.is_file()
        and (path.name.endswith((".yml", ".yaml")) or path.name.startswith("Dockerfile"))
        and not is_local_only(path.relative_to(repo_root))
    ]


def _dockerfiles(repo_root: Path) -> list[Path]:
    """Dockerfiles under ``deploy/``, filtered and ordered like :func:`_deploy_files`."""
    return [path for path in _deploy_files(repo_root) if path.name.startswith("Dockerfile")]


def _read(path: Path) -> str:
    """Read a text file as UTF-8, whatever the machine's locale says.

    Not a stylistic preference. Without an explicit encoding,
    :meth:`Path.read_text` decodes with ``locale.getpreferredencoding()``, and
    ``deploy/.images-allowed.txt`` carries the maintainer's name in its SPDX
    header. Under ``LC_ALL=C`` that raises ``UnicodeDecodeError`` at byte 44, and
    under a cp1252 locale it silently mojibakes instead. Both are the same bug:
    the answer depending on the machine that asked.

    ``errors="replace"`` survives for the Dockerfile and compose scan, where a
    genuinely binary file could be globbed, but never for the allowlists, whose
    contents are conveyed into the bill of materials.
    """
    return path.read_text(encoding="utf-8", errors="replace")


def dockerfile_args(text: str) -> dict[str, str]:
    """The ``ARG NAME=value`` defaults a Dockerfile declares.

    Only defaults are available to a text-based reader; a ``--build-arg`` passed
    at build time overrides them and is invisible here. That is acceptable
    because this repository's publish workflow passes none -- see
    ``.github/workflows/docker-publish.yml`` -- so the defaults are what ships.
    """
    return dict(_ARG_RE.findall(text))


def expand_args(value: str, args: dict[str, str]) -> str:
    """Substitute ``${NAME}`` / ``$NAME`` from ``args``, leaving unknowns intact.

    Unknown names are left as written rather than blanked. A reference that
    still contains ``${...}`` afterwards is a reference this repository cannot
    resolve without a build, and leaving it visible says so; substituting an
    empty string would silently invent a different image.
    """

    def replace(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        return args.get(name, match.group(0))

    return _ARG_REF_RE.sub(replace, value)


def repository_of(ref: str) -> str:
    """Reduce an image reference to its repository, dropping tag and digest.

    Shell expansions are collapsed first so that a tag like
    ``${HEGEMONY_IMAGE_TAG:?must be set}`` -- which contains its own colon --
    cannot be mistaken for part of the repository path.
    """
    ref = ref.strip().strip("\"'")
    if ref.startswith("#"):
        return ""
    ref = _EXPANSION_RE.sub("X", ref).split(" #", 1)[0].strip()
    ref = ref.split("@", 1)[0]
    colon = ref.rfind(":")
    if colon != -1 and "/" not in ref[colon + 1 :]:
        ref = ref[:colon]
    return ref.strip("\"'")


def split_reference(raw: str) -> tuple[str, str, str]:
    """Split an image reference into ``(repository, tag, digest)``.

    Either of the last two may be empty. Unlike :func:`repository_of` this keeps
    what it strips, because the tag and digest are the version information an
    SBOM component needs. A digest is preferred over a tag by every consumer of
    the result: a tag is mutable, so ``python:3.12-slim`` names different bytes
    over time, while a digest names exactly one image forever.
    """
    ref = raw.strip().strip("\"'").split(" #", 1)[0].strip()
    digest = ""
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    tag = ""
    # The mask hides a shell expansion's own colons and slashes from the tag
    # search, and it must preserve length: the colon's index is found in the mask
    # and then used to slice the *real* reference. Substituting a single "X" for
    # a multi-character `${...}` shifts every index after it, which silently
    # slices a correct-looking but wrong repository and tag out of any reference
    # with an expansion before its tag.
    masked = _EXPANSION_RE.sub(lambda match: "X" * len(match.group(0)), ref)
    colon = masked.rfind(":")
    if colon != -1 and "/" not in masked[colon + 1 :]:
        tag = ref[colon + 1 :]
        ref = ref[:colon]
    return ref.strip("\"'"), tag, digest


def parse_allowlist(path: Path) -> dict[str, Entry]:
    """Read a pipe-separated allowlist, rejecting any entry without a statement."""
    entries: dict[str, Entry] = {}
    # Strict decoding here, unlike _read: a mojibaked licence identifier or
    # tier would be carried into the bill of materials as if it were data.
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [field.strip() for field in line.split("|")]
        if len(parts) != 4:
            raise SystemExit(
                f"{path}:{lineno}: expected 4 pipe-separated fields "
                f"(repository | licence | tier | statement), got {len(parts)}"
            )
        repository, license_id, tier, statement = parts
        if not statement:
            raise SystemExit(f"{path}:{lineno}: '{repository}' needs a statement")
        if repository in entries:
            # Silently keeping the last line would let a second entry change the
            # recorded licence, tier and justification with no review trace.
            raise SystemExit(f"{path}:{lineno}: '{repository}' is listed twice")
        for identifier in sorted(license_identifiers(license_id)):
            if (current := _DEPRECATED_SPDX.get(identifier)) is not None:
                raise SystemExit(
                    f"{path}:{lineno}: '{repository}' uses the deprecated SPDX "
                    f"identifier '{identifier}', which does not say whether the "
                    f"'or any later version' clause applies. Write "
                    f"{' or '.join(current)} -- the copyleft gates in "
                    f"scripts/check-image-licenses.py are keyed on those spellings "
                    f"and do not see this one."
                )
        entries[repository] = Entry(repository, license_id, tier, statement)
    return entries


def license_identifiers(expression: str) -> set[str]:
    """The SPDX identifiers inside a licence field, compound or not.

    A base image's row names several licences at once ("MIT AND GPL-2.0-only"),
    because an unmodified distribution userland carries more than one. Matching the
    whole field against a set of identifiers would miss every one of them: the
    string "MIT AND GPL-2.0-only" is not equal to "GPL-2.0-only", so a copyleft arm
    inside an expression would pass a membership test unnoticed.

    An exception ("GPL-2.0-only WITH Classpath-exception-2.0") is reduced to its
    base identifier, which is the conservative reading here -- the exception can
    only widen what is permitted, so judging the base alone can make a licence
    look less compatible than it is, never more.
    """
    cleaned = expression.replace("(", " ").replace(")", " ")
    for operator in (" AND ", " OR "):
        cleaned = cleaned.replace(operator, "|")
    return {part.split(" WITH ", 1)[0].strip() for part in cleaned.split("|") if part.strip()}


# SPDX deprecated these spellings because each is ambiguous about the "or any later
# version" clause -- `GPL-2.0` may mean -only or -or-later, and which one it is
# decides whether a GPL-3.0 obligation reaches the work. They are still members of
# the vendored enumeration, so one would serialise as a valid `license.id` and pass
# the allowlist's shape check, while missing every copyleft set in
# `scripts/check-image-licenses.py` -- which is written in the current spellings.
# A deprecated spelling therefore silently defeats both gates.
#
# Rejected rather than rewritten: the ambiguity is exactly what a reviewer has to
# resolve, and guessing -only would understate the obligation on a package that
# meant -or-later. The error names the two choices and makes them say which.
_DEPRECATED_SPDX = {
    "AGPL-1.0": ("AGPL-1.0-only", "AGPL-1.0-or-later"),
    "AGPL-3.0": ("AGPL-3.0-only", "AGPL-3.0-or-later"),
    "GFDL-1.1": ("GFDL-1.1-only", "GFDL-1.1-or-later"),
    "GFDL-1.2": ("GFDL-1.2-only", "GFDL-1.2-or-later"),
    "GFDL-1.3": ("GFDL-1.3-only", "GFDL-1.3-or-later"),
    "GPL-1.0": ("GPL-1.0-only", "GPL-1.0-or-later"),
    "GPL-1.0+": ("GPL-1.0-or-later",),
    "GPL-2.0": ("GPL-2.0-only", "GPL-2.0-or-later"),
    "GPL-2.0+": ("GPL-2.0-or-later",),
    "GPL-3.0": ("GPL-3.0-only", "GPL-3.0-or-later"),
    "GPL-3.0+": ("GPL-3.0-or-later",),
    "LGPL-2.0": ("LGPL-2.0-only", "LGPL-2.0-or-later"),
    "LGPL-2.0+": ("LGPL-2.0-or-later",),
    "LGPL-2.1": ("LGPL-2.1-only", "LGPL-2.1-or-later"),
    "LGPL-2.1+": ("LGPL-2.1-or-later",),
    "LGPL-3.0": ("LGPL-3.0-only", "LGPL-3.0-or-later"),
    "LGPL-3.0+": ("LGPL-3.0-or-later",),
}


def allowlist_keys(reference: Reference) -> tuple[str, ...]:
    """The allowlist keys that may govern one reference, most specific first.

    A repository is not always one licence. ``python:3.12-slim`` is a Debian
    userland and ``python:3.13-alpine`` is an Alpine one: different libc, different
    package manager, different copyleft. Keyed on the bare repository they collapse
    into one row, and whichever distribution the row was written for is asserted of
    both -- naming GPL-3.0-or-later and LGPL-2.1-or-later components Alpine does not
    carry while omitting the GPL-2.0-only busybox and apk-tools it does.

    So a row may be written ``repository:tag`` to govern exactly that tag, and the
    bare repository stays the fallback for every other tag. Both directions of the
    reconciliation in ``scripts/check-image-licenses.py`` use this same function, so
    a tag-specific row cannot be matched by one direction and reported unused by the
    other.
    """
    repository, tag, _ = split_reference(reference.raw)
    keys = (repository,) if repository else (reference.repository,)
    if tag:
        return (f"{keys[0]}:{tag}", *keys)
    return keys


def entry_for(entries: Mapping[str, Entry], reference: Reference) -> Entry | None:
    """The allowlist row governing ``reference``, or ``None`` if it has none."""
    for key in allowlist_keys(reference):
        if (entry := entries.get(key)) is not None:
            return entry
    return None


def strip_heredocs(text: str) -> str:
    """Blank out heredoc bodies, keeping line numbering and offsets intact.

    ``RUN <<EOF`` … ``EOF`` is shell input, not Dockerfile instructions, and a
    line inside it that begins with ``FROM`` is a string the shell will see --
    not a build stage. Left in place it is parsed as an instruction, and because
    the runtime base is decided by which ``FROM`` comes last, a heredoc near the
    end of the file takes that decision over: the document then names something
    that is not the base image as the base image.

    Bodies are replaced space for space rather than deleted, because callers use
    match offsets to order instructions against each other.
    """
    out = list(text)
    for match in _HEREDOC_RE.finditer(text):
        delimiter = match.group("delimiter").strip("\"'")
        body_start = text.find("\n", match.end())
        if body_start == -1:
            continue
        end = re.compile(rf"^\s*{re.escape(delimiter)}\s*$", re.MULTILINE).search(text, body_start)
        stop = end.start() if end else len(text)
        for index in range(body_start + 1, stop):
            if out[index] != "\n":
                out[index] = " "
    return "".join(out)


def flatten_heredocs(text: str) -> str:
    """Fold each ``RUN <<EOF`` … ``EOF`` block into one ``RUN`` line of shell.

    The mirror image of :func:`strip_heredocs`, for the caller with the opposite
    need. The reference scanner must NOT read a heredoc body, because a ``FROM``
    inside one is a string the shell sees rather than a build stage. The package
    scanner must, because an ``apt-get install`` inside one installs a package into
    the published image exactly as an ordinary ``RUN`` does -- and it was invisible:
    :func:`collect_os_packages` keeps only lines that themselves begin with ``RUN``,
    so every line of a heredoc body was skipped. A package added that way would
    have needed no allowlist row, appeared in no bill of materials, and carried no
    source offer, with no gate noticing. ``RUN <<EOF`` is the idiomatic form under
    the ``# syntax=docker/dockerfile:1.7`` directive these Dockerfiles declare, so
    it is a matter of time rather than of hypotheses.

    Body lines are joined with ``;`` because that is what the shell does with them,
    and it is what ``_SEPARATOR_RE`` already splits on -- so a body ends up reading
    exactly like the ``&&``-chained form the scanner was written for. Line numbering
    is not preserved: no caller of this function uses offsets.
    """
    lines = text.splitlines()
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = _HEREDOC_RE.search(line) if _RUN_RE.match(line) else None
        if match is None:
            out.append(line)
            index += 1
            continue
        delimiter = match.group("delimiter").strip("\"'")
        head = line[: match.start()].rstrip()
        body: list[str] = []
        index += 1
        while index < len(lines) and lines[index].strip() != delimiter:
            if stripped := lines[index].strip():
                body.append(stripped)
            index += 1
        index += 1  # the delimiter line itself
        out.append(f"{head} " + " ; ".join(body) if body else head)
    return "\n".join(out)


def _dockerfile_references(text: str) -> list[tuple[str, str]]:
    """``(raw reference, role)`` pairs for one Dockerfile, in file order.

    Roles come from position, which is the only thing a text reader can use:
    Docker builds the *last* ``FROM`` into the published image and throws every
    earlier stage away once the final stage has copied what it wants out of it.

    The last ``FROM`` may itself name an earlier stage -- ``FROM base`` is a legal
    and common way to share a layer -- so it is followed through the stage map to
    the reference that actually forms the published image. Without that, the real
    base OS is labelled ``build-stage`` and marked as not shipping, and the
    document contains no runtime base at all.
    """
    text = strip_heredocs(text)
    args = dockerfile_args(text)

    # One pass over the FROM instructions, each with its own optional `AS <name>`.
    # Pairing bases and aliases from two separate scans misaligns them the moment
    # one FROM has no alias, which every multi-stage Dockerfile here has.
    #
    # ARGs are resolved before anything is classified. The `:`-or-`/` guard below
    # rejects bare identifiers as internal labels, and an unexpanded `${IMAGE}`
    # carries neither -- so a `COPY --from=${IMAGE}` was read as a stage name and
    # dropped from both the licence gate and the inventory.
    bases: list[tuple[int, str]] = []
    stage_of: dict[str, str] = {}
    for match in _FROM_STAGE_RE.finditer(text):
        base = expand_args(match.group("base"), args)
        bases.append((match.start(), base))
        if alias := match.group("alias"):
            stage_of[alias.lower()] = base
    # Named build stages and named build contexts (the `build-contexts:` inputs in
    # docker-publish.yml) are internal labels, not registry pulls.
    stages = set(stage_of)

    # Two different offsets, because they answer two different questions. The
    # runtime base is whichever FROM's bytes end up in the image, which a
    # `FROM <stage>` pushes earlier in the file. A `COPY --from` ships only if it
    # is inside the final stage, and the final stage always begins at the last
    # FROM. Using one offset for both mislabels every intermediate COPY --from as
    # shipping whenever the last FROM is an alias.
    runtime_offset = _runtime_base_offset(bases, stage_of)
    final_stage_offset = bases[-1][0] if bases else None

    found: list[tuple[str, str]] = []
    for offset, raw in bases:
        if raw.lower() in stages:
            continue
        found.append((raw, "runtime-base" if offset == runtime_offset else "build-stage"))
    for match in _COPY_FROM_RE.finditer(text):
        raw = expand_args(match.group(1), args)
        if match.group(1).lower() in stages or not (":" in raw or "/" in raw):
            continue
        in_final_stage = final_stage_offset is not None and match.start() > final_stage_offset
        found.append((raw, "copied-in" if in_final_stage else "build-stage"))
    return found


def _runtime_base_offset(bases: list[tuple[int, str]], stage_of: dict[str, str]) -> int | None:
    """Offset of the ``FROM`` whose bytes form the published image.

    The last ``FROM`` usually is it, but ``FROM base`` -- a legal and common way
    to share a layer between stages -- names an earlier stage instead, so the
    reference is followed through the stage map until it lands on a real image.
    Without that, the base OS of the published image is labelled ``build-stage``
    and marked as not shipping, and the document names no runtime base at all.
    A malformed Dockerfile could describe a cycle, hence the visited set.
    """
    if not bases:
        return None
    offset, raw = bases[-1]
    seen: set[str] = set()
    while raw.lower() in stage_of and raw.lower() not in seen:
        seen.add(raw.lower())
        target = stage_of[raw.lower()]
        match = next((pair for pair in bases if pair[1] == target), None)
        if match is None:
            break
        offset, raw = match
    return offset


def compose_services(text: str) -> list[tuple[str, str, tuple[str, ...]]]:
    """``(service, image, profiles)`` for every service block declaring an image.

    A hand-rolled block scan rather than a YAML parse, because this module is
    stdlib-only by design -- both its consumers run in the cheap static-checks job
    and in pre-commit, where no dependency install is available.

    It reads only what it needs: the service names at one indent under
    ``services:``, and within each block the ``image:`` and any ``profiles:`` list.
    ``profiles`` is the fact ``scope`` cannot carry -- a profile-gated service is
    present in the compose file but not started by a plain ``up``, so a document
    that reports it the same way as an always-started one contradicts the
    allowlist's own statement about it.
    """
    services: list[tuple[str, str, tuple[str, ...]]] = []
    service = ""
    image = ""
    profiles: list[str] = []
    in_profiles = False
    indent = 0

    def flush() -> None:
        if service and image:
            services.append((service, image, tuple(profiles)))

    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        current = len(line) - len(line.lstrip())
        stripped = line.strip()
        if current == 0:
            flush()
            service, image, profiles, in_profiles = "", "", [], False
            continue
        if service and current <= indent and not stripped.startswith("- "):
            # A new key at the service's own indent ends any list being read.
            in_profiles = False
        if current <= 2 and stripped.endswith(":") and ":" not in stripped[:-1]:
            flush()
            service, image, profiles, in_profiles = stripped[:-1], "", [], False
            indent = current + 2
            continue
        if in_profiles and stripped.startswith("- "):
            profiles.append(stripped[2:].strip().strip("\"'"))
            continue
        if stripped.startswith("profiles:"):
            inline = stripped[len("profiles:") :].strip()
            if inline.startswith("["):
                profiles.extend(
                    part.strip().strip("\"'")
                    for part in inline.strip("[]").split(",")
                    if part.strip()
                )
            else:
                in_profiles = True
            continue
        if match := _IMAGE_RE.match(line):
            image = match.group(1)
    flush()
    return services


def collect_references(repo_root: Path) -> list[Reference]:
    """Every third-party image the deploy tree pulls or builds on."""
    refs: list[Reference] = []
    for path in _deploy_files(repo_root):
        text = _read(path)
        if path.name.startswith("Dockerfile"):
            for raw, role in _dockerfile_references(text):
                repository = repository_of(raw)
                if not repository or repository.startswith("$"):
                    continue
                refs.append(Reference(repository, raw, path.relative_to(repo_root), role))
            continue

        for service, raw, profiles in compose_services(text):
            repository = repository_of(raw)
            # A compose service that builds locally names no registry image.
            if not repository or repository.startswith("$"):
                continue
            refs.append(
                Reference(
                    repository, raw, path.relative_to(repo_root), "service", service, profiles
                )
            )
    return refs


def _copy_operands(rest: str) -> tuple[str, list[str]]:
    """``(named build context, source operands)`` for one COPY instruction body.

    Flags come first and are position-independent, so ``--from`` is found wherever
    it sits. What remains is the operand list in either of the two forms Docker
    accepts: whitespace-separated, or a JSON array. The final operand is the
    destination in both, and everything before it is a source.

    A context that is empty, a registry reference or an earlier build stage is
    returned as given; the caller decides, because only it knows the stage names.
    """
    context = ""
    remainder = rest
    while (flag := _COPY_FLAG_RE.match(remainder)) is not None:
        if flag.group(1).lower().startswith("--from="):
            context = flag.group(1).split("=", 1)[1]
        remainder = remainder[flag.end() :]

    remainder = remainder.strip()
    if remainder.startswith("["):
        try:
            operands = json.loads(remainder)
        except ValueError:
            return context, []
        if not isinstance(operands, list) or not all(isinstance(o, str) for o in operands):
            return context, []
    else:
        operands = remainder.split()
    return context, operands[:-1]


def collect_copied_trees(repo_root: Path) -> dict[str, set[str]]:
    """Candidate distribution names a Dockerfile copies in, by Dockerfile.

    ``COPY --from=step_plugins plugins/steps_shell/ /hegemony-step-plugins/...``
    puts a first-party source tree inside a published image without installing it.
    Nothing else sees that: it is not in the ``uv sync`` closure, so the Python
    inventory scoped those distributions ``excluded`` -- which this repository
    defines as "not in the deployed artefact at all", and the bytes are in the
    artefact. ``optional`` is the honest scope, the same one ``gcc`` carries for
    the same reason: present, and not needed by the thing that ships.

    Named build contexts only. A ``--from`` naming a registry reference or an
    earlier stage is a different question, already answered by
    :func:`_dockerfile_references`.

    These are CANDIDATES, not conclusions. A copy may name a file rather than a
    tree, and nothing here can tell the two apart: this module is stdlib-only and
    the build context is not on disk to stat. So the derived name is offered and
    the caller intersects it with the distributions it actually knows about --
    :mod:`scripts.sbom.artifacts` has that list from ``[tool.uv.sources]``. Trying
    to decide it here by path shape instead admitted ``THIRD-PARTY-NOTICES.md`` as
    a copied source tree, and the trailing-slash rule that excluded it also
    excluded every directory written without one.
    """
    trees: dict[str, set[str]] = {}
    for path in _dockerfiles(repo_root):
        text = _CONTINUATION_RE.sub(" ", _read(path))
        stages = {
            match.group("alias").lower()
            for match in _FROM_STAGE_RE.finditer(text)
            if match.group("alias")
        }
        found: set[str] = set()
        for match in _COPY_INSTRUCTION_RE.finditer(text):
            context, sources = _copy_operands(match.group("rest"))
            if not context or "/" in context or ":" in context or context.lower() in stages:
                continue
            for source in sources:
                # `plugins/steps_shell/` -> `hegemony-steps-shell`, the
                # distribution name uv.lock and the documents use.
                directory = source.strip("/").rsplit("/", 1)[-1]
                if directory:
                    found.add(f"hegemony-{directory.replace('_', '-')}")
        if found:
            trees[path.relative_to(repo_root).as_posix()] = found
    return trees


def collect_os_packages(repo_root: Path) -> list[PackageInstall]:
    """Packages Hegemony's own Dockerfiles install on top of a base image.

    These are the ones that matter most: unlike inherited base-OS content, they
    are a deliberate choice made in this repository, and they are invisible to
    every other gate. ``ulogd2`` (GPL-2.0-only) and ``git`` (GPL-2.0-only) both
    entered this way.
    """
    installs: list[PackageInstall] = []
    for path in _dockerfiles(repo_root):
        # Fold `\`-continued lines so a multi-line package list reads as one, and
        # fold each heredoc body into its RUN line so an install inside one is seen.
        text = _CONTINUATION_RE.sub(" ", flatten_heredocs(_read(path)))
        for line in text.splitlines():
            if not _RUN_RE.match(line):
                continue
            # Shell separators end the package list: `apt-get install x &&
            # apt-get upgrade` must not absorb the second command's words as
            # package names, and `apt-get install ulogd2; ...` must yield
            # `ulogd2` rather than the unmatchable token `ulogd2;`.
            for segment in _SEPARATOR_RE.split(line):
                match = _INSTALL_RE.search(segment)
                if not match:
                    continue
                manager = "apk" if match.group(1).startswith("apk") else "apt"
                for token in match.group(2).split():
                    if token.startswith("-"):
                        continue  # flags
                    matched = _PACKAGE_RE.match(token)
                    if not matched:
                        continue  # redirects, paths, globs, shell operators
                    installs.append(
                        PackageInstall(
                            matched.group(1),
                            manager,
                            matched.group(2) or "",
                            path.relative_to(repo_root),
                        )
                    )
    return installs


def _commit_pin_for(branch: str, args: dict[str, str]) -> str:
    """The ``ARG *_COMMIT`` that pins the tag ``branch`` resolves to, if any.

    A git tag is mutable, so the tag alone does not identify what was compiled;
    the Dockerfile that clones a tag also verifies the checkout against a commit
    and fails the build on a mismatch. That commit is the honest version.

    Pairing is by ARG name -- ``--branch "v${DOCKER_CLI_VERSION}"`` pairs with
    ``DOCKER_CLI_COMMIT`` -- rather than by taking whichever ``*_COMMIT`` exists.
    Taking the first one happens to be right while a Dockerfile builds exactly
    one thing from a tag, and becomes silently wrong the day it builds two,
    attributing one program's source revision to another.
    """
    for name in sorted(_ARG_REF_RE.findall(branch)):
        referenced = name[0] or name[1]
        pin = args.get(f"{referenced.removesuffix('_VERSION')}_COMMIT")
        if pin:
            return pin
    return ""


def collect_source_builds(repo_root: Path) -> list[SourceBuild]:
    """Programs a first-party Dockerfile compiles from upstream source.

    Nothing else in this repository records these. They are not in ``uv.lock``,
    not in ``package-lock.json``, not installed by a package manager, and not
    part of the base image -- yet ``shoutrrr`` and the Docker CLI both ship
    inside the published worker image, and the second one drives the privileged
    sandbox daemon. Omitting them would make the bill of materials wrong
    about the most privileged binary in the deployment.
    """
    builds: list[SourceBuild] = []
    for path in _dockerfiles(repo_root):
        raw = _read(path)
        args = dockerfile_args(raw)
        text = _CONTINUATION_RE.sub(" ", raw)

        built = {
            word.strip("\"'") for command in _GO_BUILD_RE.findall(text) for word in command.split()
        }
        fetched: list[tuple[str, str]] = []
        for command in _GO_GET_RE.findall(text):
            for word in command.split():
                package, at, version = word.strip("\"'").partition("@")
                if at and package in built:
                    fetched.append((package, version))

        for package, version in _GO_INSTALL_RE.findall(text) + fetched:
            package_path = expand_args(package, args)
            builds.append(
                SourceBuild(
                    "golang",
                    package_path,
                    _module_root(package_path),
                    expand_args(version, args),
                    "",
                    path.relative_to(repo_root),
                )
            )

        for command in _GIT_CLONE_RE.findall(text):
            url = _CLONE_URL_RE.search(command)
            branch = _CLONE_BRANCH_RE.search(command)
            if not url:
                continue
            # A clone URL names the repository, so here the module root is not a
            # guess: it is what was cloned.
            module = (
                url.group(1)
                .removeprefix("https://")
                .removeprefix("http://")
                .removeprefix("ssh://")
                .removeprefix("git@")
                .replace(":", "/", 1)
                .removesuffix(".git")
            )
            tag = expand_args(branch.group(1), args) if branch else ""
            builds.append(
                SourceBuild(
                    "golang",
                    module,
                    module,
                    tag,
                    _commit_pin_for(branch.group(1) if branch else "", args),
                    path.relative_to(repo_root),
                )
            )
    return builds


def _module_root(package_path: str) -> str:
    """The Go module a command package belongs to, where that is knowable.

    On the forges whose layout is fixed -- ``github.com/owner/repo``,
    ``gitlab.com/owner/repo``, ``bitbucket.org/owner/repo`` -- the module is the
    first three segments and anything after them is a package inside it. Nowhere
    else: ``golang.org/x/tools/cmd/stringer`` is one module (``golang.org/x/tools``)
    and ``k8s.io/apimachinery`` is another shape again, and a vanity import path
    can put the boundary anywhere. Returning nothing for those is what stops the
    inventory from emitting a package URL for a module that does not exist.
    """
    segments = package_path.split("/")
    if len(segments) > 3 and segments[0] in ("github.com", "gitlab.com", "bitbucket.org"):
        return "/".join(segments[:3])
    return package_path if len(segments) == 3 else ""
