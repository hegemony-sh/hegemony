# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the generated software bill of materials.

A bill of materials is a document people act on -- a scanner ingests it, an
auditor reads it, a procurement questionnaire quotes it. That makes two kinds of
bug expensive, and neither is visible by inspection:

* **A missing component.** Something ships and the document does not say so. The
  closure walk is where this happens: an extra of a dependency that nobody
  followed drops four packages the api image installs, and drops them without a
  trace. Several tests here exist only to pin that behaviour.
* **A document that is not reproducible.** If regenerating produces different
  bytes, the ``--check`` gate fires on unrelated pull requests, gets marked
  ``continue-on-error``, and the inventory silently rots. Determinism is
  therefore tested directly, including under hash randomization and against a
  shuffled view of the inputs.

The catalogue in :mod:`scripts.sbom.artifacts` is hand-written, so two tests hold
it against the independent sources that also know which images exist -- the
publish workflow and the image allowlist. A sixth published image fails those
tests instead of being quietly absent from the inventory.

Failure paths are exercised as well as passing ones. A gate nobody has watched
fail is not a gate.
"""

from __future__ import annotations

import collections
import fnmatch
import importlib.resources
import json
import locale
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from scripts import image_inventory  # noqa: E402
from scripts.sbom import (  # noqa: E402
    artifacts,
    cryptography,
    cyclonedx,
    deployment,
    npm_lock,
    python_lock,
    spdx_licenses,
    summary,
)
from scripts.sbom.model import Component, license_kind  # noqa: E402

SCRIPT = REPO_ROOT / "scripts" / "generate-sbom.py"
# A Python that actions/setup-python installs finds libpython through the
# LD_LIBRARY_PATH it sets; a runner without a system copy of the library
# cannot start the test interpreter in an environment that drops it.
_LIBRARY_PATH = {name: os.environ[name] for name in ("LD_LIBRARY_PATH",) if name in os.environ}
PUBLISH_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "docker-publish.yml"

# Every licence string in the two deploy allowlists must be SPDX-shaped, or the
# serializer emits free text where an identifier belongs -- which validates, and
# is invisible to every scanner that reads the document.
SPDX_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+-]*$")


def run(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the committed script, so the tests exercise what CI runs."""
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _locale_available(name: str) -> bool:
    """Whether the host has generated ``name``, so setting it actually does something.

    ``locale.setlocale`` is the only reliable probe: exporting ``LC_ALL`` to an
    ungenerated locale silently leaves the interpreter in ``C``, which is how a
    test leg becomes inert without failing.
    """
    previous = locale.setlocale(locale.LC_ALL)
    try:
        locale.setlocale(locale.LC_ALL, name)
        return True
    except locale.Error:
        return False
    finally:
        locale.setlocale(locale.LC_ALL, previous)


@pytest.fixture(scope="module")
def generated(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The generator's output for the real repository, written once per module.

    The documents are not committed (releases attach them), so the tests read
    what the committed script writes, exactly as the release does.
    """
    target = tmp_path_factory.mktemp("sbom")
    result = run("--output-dir", str(target))
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    return target


@pytest.fixture(scope="module")
def documents() -> tuple[artifacts.Document, ...]:
    """Every document built from the real repository, built once."""
    return artifacts.documents(REPO_ROOT)


@pytest.fixture(scope="module")
def rendered(documents: tuple[artifacts.Document, ...], generated: Path) -> dict[str, dict]:
    """The generated documents, parsed, keyed by file name."""
    return {
        artifacts.output_name(document): json.loads(
            (generated / artifacts.output_name(document)).read_text(encoding="utf-8")
        )
        for document in documents
    }


# --------------------------------------------------------------------------
# The gate itself
# --------------------------------------------------------------------------


def test_generated_documents_pass_their_own_check(generated: Path) -> None:
    """A fresh generation is up to date by --check, so the gate agrees with itself."""
    result = run("--check", "--output-dir", str(generated))
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


def test_check_reports_a_stale_document(tmp_path: Path) -> None:
    """An edited document fails --check, and the failure names the file.

    The whole value of committing a generated inventory is that drift is caught.
    Asserting only on the exit code would pass just as well if the script failed
    for an unrelated reason, so the file name has to appear too.
    """
    result = run("--output-dir", str(tmp_path))
    assert result.returncode == 0, result.stderr

    victim = tmp_path / "hegemony-egress-nflog.cdx.json"
    document = json.loads(victim.read_text(encoding="utf-8"))
    document["components"] = []
    victim.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")

    stale = run("--check", "--output-dir", str(tmp_path))
    assert stale.returncode == 1
    assert "hegemony-egress-nflog.cdx.json" in stale.stderr
    assert "out of date" in stale.stderr


def test_check_reports_a_missing_document(tmp_path: Path) -> None:
    """A deleted document fails --check rather than being treated as up to date."""
    assert run("--output-dir", str(tmp_path)).returncode == 0
    (tmp_path / "hegemony-api.cdx.json").unlink()

    result = run("--check", "--output-dir", str(tmp_path))
    assert result.returncode == 1
    assert "hegemony-api.cdx.json: missing" in result.stderr


def test_check_reports_a_leftover_document(tmp_path: Path) -> None:
    """A document for an artefact no longer published fails --check.

    This is the failure mode a plain "regenerate and diff" misses entirely: the
    generator writes the six files it knows about and never looks at the seventh,
    so a dropped image would leave its inventory behind forever, describing
    something that no longer exists.
    """
    assert run("--output-dir", str(tmp_path)).returncode == 0
    (tmp_path / "hegemony-removed.cdx.json").write_text("{}\n", encoding="utf-8")

    result = run("--check", "--output-dir", str(tmp_path))
    assert result.returncode == 1
    assert "hegemony-removed.cdx.json: no longer generated" in result.stderr


def test_rejects_a_malformed_timestamp() -> None:
    """--timestamp is validated here, not left to a schema validator later."""
    result = run("--timestamp", "yesterday")
    assert result.returncode != 0
    assert "RFC 3339" in result.stderr


# --------------------------------------------------------------------------
# Determinism
# --------------------------------------------------------------------------


def test_repeated_generation_is_byte_identical(tmp_path: Path) -> None:
    """Two runs produce the same bytes, file for file."""
    first, second = tmp_path / "first", tmp_path / "second"
    assert run("--output-dir", str(first)).returncode == 0
    assert run("--output-dir", str(second)).returncode == 0

    names = sorted(path.name for path in first.iterdir())
    assert names, "generated nothing"
    for name in names:
        assert (first / name).read_bytes() == (second / name).read_bytes(), name


def test_generation_survives_hash_randomization(tmp_path: Path) -> None:
    """Output does not depend on PYTHONHASHSEED.

    Sets and frozensets are used throughout the closure walk, and their iteration
    order changes with the hash seed. Every one of them is sorted before it
    reaches the output; this is the test that says so, and it is the one that
    would have caught a forgotten ``sorted()`` -- which on a single machine looks
    stable and in CI does not.
    """
    first, second = tmp_path / "seed1", tmp_path / "seed2"
    for seed, target in (("1", first), ("524287", second)):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--output-dir", str(target)],
            capture_output=True,
            text=True,
            check=False,
            env={"PYTHONHASHSEED": seed, "PATH": "/usr/bin:/bin", **_LIBRARY_PATH},
        )
        assert result.returncode == 0, result.stderr

    for path in sorted(first.iterdir()):
        assert path.read_bytes() == (second / path.name).read_bytes(), path.name


def test_generation_survives_a_hostile_locale(tmp_path: Path, generated: Path) -> None:
    """Output does not depend on the locale, and the generator does not crash in one.

    Two separate failures, both verified against this repository rather than
    imagined. ``deploy/.images-allowed.txt`` carries the maintainer's name in its
    SPDX header, so a ``read_text()`` without an explicit encoding raises
    ``UnicodeDecodeError`` at byte 44 under ``LC_ALL=C`` and mojibakes silently
    under cp1252. And a check mark in a success message raises
    ``UnicodeEncodeError`` the moment stdout is ASCII.

    A Turkish locale would be the case-folding trap -- ``str.lower`` on a dotted
    capital I -- but setting ``LC_ALL`` to a locale the host has not generated does
    not raise: the interpreter keeps ``LC_CTYPE=C`` and the leg becomes a second
    default-locale run that proves nothing about case folding. Rather than claim a
    guarantee that is not being checked, the leg is included only when the locale
    actually exists, and the number of legs that ran is asserted so a silent
    reduction to one is visible.
    """
    hostile = {"ascii": {"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}}
    if _locale_available("tr_TR.UTF-8"):
        hostile["turkish"] = {"LC_ALL": "tr_TR.UTF-8", "PYTHONHASHSEED": "7"}

    outputs = {}
    for label, environment in hostile.items():
        target = tmp_path / label
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--output-dir", str(target)],
            capture_output=True,
            text=True,
            check=False,
            env={"PATH": "/usr/bin:/bin", **_LIBRARY_PATH, **environment},
        )
        assert result.returncode == 0, f"{label}: {result.stderr}"
        outputs[label] = {path.name: path.read_bytes() for path in sorted(target.iterdir())}

    assert len(outputs) == len(hostile)
    assert all(rendered == outputs["ascii"] for rendered in outputs.values())
    assert outputs["ascii"] == {
        path.name: path.read_bytes() for path in sorted(generated.iterdir()) if path.is_file()
    }


def test_no_windows_path_separator_reaches_the_output(generated: Path) -> None:
    """Paths are emitted POSIX-style, so a Windows checkout writes the same bytes.

    ``str(Path)`` yields backslashes on Windows, and several properties carry the
    file a fact came from. A backslash in the output would be a machine-specific
    separator baked into a document that is supposed to be reproducible.
    """
    for path in sorted(generated.glob("*.cdx.json")):
        assert "\\" not in path.read_text(encoding="utf-8"), path.name


def test_no_float_reaches_the_output(rendered: dict[str, dict]) -> None:
    """The documents hold only strings, ints, lists and dicts.

    ``json.dumps`` renders a float with ``repr``, whose shortest-round-trip form is
    a CPython implementation detail, and ``NaN``/``Infinity`` come out as bare
    tokens that are not valid JSON at all.
    """

    def walk(node: object, where: str) -> None:
        if isinstance(node, float):
            raise AssertionError(f"{where}: float {node!r} in the output")
        if isinstance(node, dict):
            for key, value in node.items():
                walk(value, f"{where}/{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{where}[{index}]")

    for name, document in rendered.items():
        walk(document, name)


def test_the_sbom_package_never_walks_the_filesystem_itself() -> None:
    """Directory traversal happens only in the shared parser, never in scripts/sbom.

    ``scripts/image_inventory.py`` sorts its ``rglob`` results precisely because
    directory order differs between machines. A generator that re-globbed the
    deploy tree would reintroduce that bug, and would also be the second parser
    the shared module exists to prevent. This is a gate on the reuse requirement
    itself.
    """
    # Call syntax, not the words: "the walk is a fixed point" is prose about the
    # dependency graph, and a check that cannot tell the two apart is a check that
    # gets deleted the first time it fires on a docstring.
    traversal = re.compile(
        r"\.(?:rglob|glob|iterdir|walk)\(|\b(?:os\.walk|os\.listdir|os\.scandir)\("
    )
    offenders = {
        path.name: sorted(set(found))
        for path in sorted((REPO_ROOT / "scripts" / "sbom").glob("*.py"))
        if (found := traversal.findall(path.read_text(encoding="utf-8")))
    }
    assert not offenders, f"filesystem traversal in scripts/sbom: {offenders}"


def test_the_generator_never_draws_a_random_identifier() -> None:
    """No ``uuid4``, ``uuid1`` or ``random`` anywhere in the generator.

    Grepping the source rather than only testing the output: a random serial number
    would still produce a valid-looking document, and the test that catches it by
    behaviour is the byte-identity one, which someone under time pressure could
    mark flaky. This one names the cause.
    """
    # Every module the generator actually imports, not only scripts/sbom/. Both of
    # these run on every generation, and neither was scanned.
    sources = [
        SCRIPT,
        *sorted((REPO_ROOT / "scripts" / "sbom").glob("*.py")),
        REPO_ROOT / "scripts" / "image_inventory.py",
        REPO_ROOT / "scripts" / "license_policy.py",
    ]
    # Call and import syntax rather than substrings: "import random" does not match
    # `from random import choice`, and a bare "random." matches the word in a
    # docstring -- scripts/sbom/__init__.py says "drawn at random." in prose, which
    # is what a naive pattern trips over.
    forbidden = re.compile(
        r"\buuid[14]\(|\b(?:import|from)\s+(?:random|secrets)\b|\b(?:random|secrets)\.\w"
        r"|\bdatetime\.now\(|\btime\.time\("
    )
    offenders = {
        path.name: sorted(set(found))
        for path in sources
        if (found := forbidden.findall(path.read_text(encoding="utf-8")))
    }
    assert not offenders, f"non-deterministic call in the generator: {offenders}"


def test_no_timestamp_unless_asked(documents: tuple[artifacts.Document, ...]) -> None:
    """The committed documents carry no timestamp, and --timestamp adds one.

    Omitting it is what makes ``--check`` a pure function of the inputs. It is
    also why the flag exists rather than reading ``SOURCE_DATE_EPOCH``: an ambient
    variable in one developer's shell would fail the gate for them alone.
    """
    document = documents[0]
    assert "timestamp" not in json.loads(cyclonedx.render(document))["metadata"]

    stamped = json.loads(cyclonedx.render(document, "2026-09-09T00:00:00Z"))
    assert stamped["metadata"]["timestamp"] == "2026-09-09T00:00:00Z"


def test_serial_number_is_derived_from_content(
    documents: tuple[artifacts.Document, ...],
) -> None:
    """The serial number is a content hash, not a random UUID.

    Two properties, both required. It is stable, so regenerating an unchanged
    inventory does not rewrite the file; and it changes when the inventory does,
    so two documents with the same serial number really are the same document.
    """
    document = documents[0]
    first = json.loads(cyclonedx.render(document))["serialNumber"]
    assert first == json.loads(cyclonedx.render(document))["serialNumber"]
    assert re.fullmatch(r"urn:uuid:[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", first)

    changed = replace(document, components=document.components[1:])
    assert json.loads(cyclonedx.render(changed))["serialNumber"] != first


def test_serial_numbers_differ_between_artefacts(
    rendered: dict[str, dict],
) -> None:
    """Each document has its own serial number, even where inventories overlap."""
    serials = [document["serialNumber"] for document in rendered.values()]
    assert len(set(serials)) == len(serials)


def test_every_list_in_the_output_is_sorted(rendered: dict[str, dict]) -> None:
    """Components, dependencies and compositions are in a total order.

    Sorting is the determinism mechanism, so it is asserted on the committed
    output rather than only on the code that produces it.
    """
    for name, document in rendered.items():
        refs = [component["bom-ref"] for component in document["components"]]
        assert refs == sorted(refs), f"{name}: components out of order"
        assert len(refs) == len(set(refs)), f"{name}: duplicate bom-ref"

        edge_refs = [edge["ref"] for edge in document["dependencies"]]
        assert edge_refs == sorted(edge_refs), f"{name}: dependencies out of order"
        for edge in document["dependencies"]:
            assert edge["dependsOn"] == sorted(edge["dependsOn"]), name

        for component in document["components"]:
            properties = [(p["name"], p["value"]) for p in component.get("properties", [])]
            assert properties == sorted(properties), f"{name}: {component['bom-ref']}"


def test_output_ends_with_exactly_one_newline(generated: Path) -> None:
    """A single trailing newline and no CRLF, so the bytes are the same on every host."""
    for path in sorted(generated.glob("*.cdx.json")):
        raw = path.read_bytes()
        assert raw.endswith(b"\n"), path.name
        assert not raw.endswith(b"\n\n"), path.name
        assert b"\r" not in raw, f"{path.name}: CRLF line ending"


# --------------------------------------------------------------------------
# The catalogue cannot drift
# --------------------------------------------------------------------------


def test_catalogue_matches_publish_matrix() -> None:
    """Every image the publish workflow builds has a catalogue entry, and vice versa.

    The catalogue is hand-written; this is what keeps it honest. Without it, a
    sixth published image would simply have no bill of materials, and nothing
    anywhere would say so.
    """
    workflow = yaml.safe_load(PUBLISH_WORKFLOW.read_text(encoding="utf-8"))
    matrix = workflow["jobs"]["build-and-push"]["strategy"]["matrix"]["include"]
    published = {entry["image"]: entry["dockerfile"] for entry in matrix}

    catalogued = {artifact.slug: artifact.dockerfile for artifact in artifacts.CATALOGUE}
    assert catalogued == published


def test_catalogue_matches_what_each_dockerfile_installs() -> None:
    """``python``, ``python_extras`` and ``npm`` agree with the Dockerfile.

    The third independent source, and the one that was missing. The other two
    catalogue tests hold ``slug`` and ``dockerfile`` against the publish matrix and
    the image allowlist; nothing held the fields that decide *what the document
    reports the image contains*. ``python_extras`` alone selects the Python closure,
    so adding ``--extra api`` to Dockerfile.worker would have left the worker
    document reporting the ``worker`` closure while asserting
    ``compositions.aggregate: complete`` over it -- and ``--check`` stays green,
    because the generator and the committed bytes agree with each other.

    This repository has had exactly this bug once already, in a different file:
    ci-heavy.yml enumerated ``api`` and ``worker`` and left the scheduler extra
    unscanned. That was fixed by switching to ``--all-extras``, which the catalogue
    cannot do -- per-image slicing is the whole point of it.
    """
    sync = re.compile(r"^\s*RUN\s+.*\buv\s+sync\b(.*)$", re.MULTILINE)
    for artifact in artifacts.CATALOGUE:
        text = (REPO_ROOT / artifact.dockerfile).read_text(encoding="utf-8")
        folded = re.sub(r"\\\s*\n\s*", " ", text)
        commands = sync.findall(folded)
        assert bool(commands) == artifact.python, (
            f"{artifact.dockerfile}: {'has' if commands else 'has no'} `uv sync`, "
            f"but the catalogue says python={artifact.python}"
        )
        assert ("npm ci" in folded) == artifact.npm, (
            f"{artifact.dockerfile}: npm presence disagrees with the catalogue"
        )
        if not commands:
            continue
        extras = tuple(sorted(set(re.findall(r"--extra[= ]+(\S+)", " ".join(commands)))))
        assert extras == tuple(sorted(artifact.python_extras)), (
            f"{artifact.dockerfile}: installs extras {extras}, catalogue says "
            f"{tuple(sorted(artifact.python_extras))}"
        )
        assert "--no-dev" in " ".join(commands), (
            f"{artifact.dockerfile}: `uv sync` without --no-dev installs the "
            f"development tree into a published image, which the document does not report"
        )


def test_every_catalogued_extra_exists_in_pyproject() -> None:
    """An extra named in the catalogue is one ``pyproject.toml`` actually defines.

    ``python_lock.closure`` seeds extras with ``optional.get(extra, [])``, so a
    misspelled extra raises nothing and silently yields the base closure: the worker
    document would drop from 80 components to 32 with no error anywhere.
    """
    with (REPO_ROOT / "pyproject.toml").open("rb") as handle:
        defined = set(tomllib.load(handle)["project"].get("optional-dependencies", {}))
    named = {extra for artifact in artifacts.CATALOGUE for extra in artifact.python_extras}
    assert named <= defined, (
        f"catalogue names extras pyproject.toml does not define: {named - defined}"
    )


def test_catalogue_matches_image_allowlist() -> None:
    """The catalogue names exactly the images the allowlist marks first-party.

    A second independent source. The publish workflow says what is built; the
    allowlist says what is Hegemony's own to license. Both have to agree with the
    catalogue, so a drift in any one of the three is caught.
    """
    assert deployment.first_party_images(REPO_ROOT) == tuple(
        sorted(artifact.image for artifact in artifacts.CATALOGUE)
    )


def test_every_catalogued_dockerfile_exists() -> None:
    """A renamed Dockerfile fails here rather than producing an empty inventory."""
    for artifact in artifacts.CATALOGUE:
        assert (REPO_ROOT / artifact.dockerfile).is_file(), artifact.dockerfile


def test_document_per_artefact_plus_the_platform(
    documents: tuple[artifacts.Document, ...],
) -> None:
    """One document per published image, and one for the platform."""
    slugs = {document.slug for document in documents}
    assert slugs == {artifact.slug for artifact in artifacts.CATALOGUE} | {artifacts.PLATFORM_SLUG}


def test_generator_writes_exactly_the_expected_files(
    documents: tuple[artifacts.Document, ...],
    generated: Path,
) -> None:
    """One run writes every document, the licence summary and the cryptography bill.

    That set is what the release attaches, so a file missing here is a file a
    release would silently ship without.
    """
    expected = {artifacts.output_name(document) for document in documents}
    expected.add(summary.OUTPUT_NAME)
    expected.add(cryptography.OUTPUT_NAME)
    assert {path.name for path in generated.iterdir() if path.is_file()} == expected


def test_generated_documents_are_not_committed() -> None:
    """sbom/ is ignored and nothing in it is tracked.

    Committed copies would describe whichever version last regenerated them
    (between releases, "0.0.0") and drift from the release that actually
    shipped. The release attaches documents generated from its own sources.
    """
    tracked = subprocess.run(
        ["git", "ls-files", "sbom"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert tracked == [], f"generated SBOM files are tracked: {tracked}"
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/sbom/" in gitignore


def test_release_attaches_the_documents_it_generates() -> None:
    """The release generates the documents and attaches them; it does not commit them.

    The subject of every document carries the platform version, read from
    ``pyproject.toml``, and ``scripts/bump-version.sh`` rewrites that on every
    release, so the bump must generate them (with the release time as
    ``metadata.timestamp``). ``@semantic-release/github`` must then attach every
    file the generator writes, or a release ships without part of its bill of
    materials; ``@semantic-release/git`` must not commit them, or the tree
    carries a copy that drifts from the release.
    """
    bump = (REPO_ROOT / "scripts" / "bump-version.sh").read_text(encoding="utf-8")
    assert "scripts/generate-sbom.py --timestamp" in bump, (
        "the version bump must generate sbom/ with the release time"
    )

    releaserc = json.loads((REPO_ROOT / ".releaserc.json").read_text(encoding="utf-8"))
    assert not any(pattern.startswith("sbom/") for pattern in _git_plugin_assets(releaserc)), (
        "the release commit must not carry generated SBOM files"
    )
    attached = _github_plugin_asset_paths(releaserc)

    written = {artifacts.output_name(document) for document in artifacts.documents(REPO_ROOT)}
    written.add(summary.OUTPUT_NAME)
    written.add(cryptography.OUTPUT_NAME)
    uncovered = sorted(
        name
        for name in written
        if not any(fnmatch.fnmatch(f"sbom/{name}", pattern) for pattern in attached)
    )
    assert not uncovered, (
        f"the GitHub release would not carry {uncovered}: add it to the "
        f"@semantic-release/github assets in .releaserc.json"
    )


def test_closure_follows_an_extra_of_a_dependency() -> None:
    """``uvicorn[standard]`` pulls in the packages only that extra provides.

    The regression this file exists for. ``uvloop``, ``httptools``, ``watchfiles``
    and ``websockets`` are reachable from the api extra *only* through
    ``{ name = "uvicorn", extra = ["standard"] }``. A walk that reads
    ``dependencies`` and ignores ``extra`` omits all four from the inventory of an
    image that installs them, and nothing else in the repository would notice.
    """
    lock = python_lock.load(REPO_ROOT / "uv.lock")
    names = {component.name for component in python_lock.components(lock, "hegemony", ("api",), ())}
    assert {"uvloop", "httptools", "watchfiles", "websockets"} <= names
    # greenlet arrives the same way, through sqlalchemy[asyncio].
    assert "greenlet" in names


def test_closure_is_independent_of_selection_order() -> None:
    """The same extras in a different order give the same closure.

    ``sqlalchemy`` is reached plainly by one extra and as ``sqlalchemy[asyncio]``
    by another, so a single-pass walk gets a different answer depending on which
    it saw first. The fixed-point loop is what removes that dependence, and this
    is the test that holds it.
    """
    lock = python_lock.load(REPO_ROOT / "uv.lock")
    forward = python_lock.components(lock, "hegemony", ("api", "worker", "scheduler"), ())
    reverse = python_lock.components(lock, "hegemony", ("scheduler", "worker", "api"), ())
    assert forward == reverse


def test_closure_is_narrower_than_the_lockfile() -> None:
    """A per-image closure is a subset of everything the lockfile resolves.

    The point of reading extras at all. If the api image's document listed every
    package in ``uv.lock``, it would be describing a development checkout rather
    than the image, and would report vulnerabilities in packages that are not
    there.
    """
    lock = python_lock.load(REPO_ROOT / "uv.lock")
    everything = len(lock["package"]) - 1  # the virtual root is not a component
    api = python_lock.components(lock, "hegemony", ("api",), ())
    assert 0 < len(api) < everything
    assert "pytest" not in {component.name for component in api}


def test_markers_are_recorded_not_evaluated() -> None:
    """A conditional requirement is listed, with its marker as a property.

    Evaluating the marker would make the output depend on the machine. Listing it
    over-reports on purpose: a package present in the document but absent from a
    platform is a false positive a reader can dismiss, and the opposite mistake is
    the one an SBOM exists to prevent.
    """
    lock = python_lock.load(REPO_ROOT / "uv.lock")
    by_name = {
        component.name: component
        for component in python_lock.components(lock, "hegemony", ("api",), ())
    }
    colorama = by_name.get("colorama")
    assert colorama is not None, "a Windows-only requirement must still be listed"
    markers = [value for name, value in colorama.properties if name == "hegemony:pypi:marker"]
    assert markers and all("sys_platform" in marker for marker in markers)


def test_an_unconditional_requirement_cancels_a_marker() -> None:
    """A package required unconditionally anywhere carries no marker.

    ``greenlet`` is required by ``sqlalchemy`` under a ``platform_machine`` marker
    and by ``sqlalchemy[asyncio]`` under none, and all three Python images install
    the extra -- so it is installed on every platform. Unioning the markers of every
    reaching edge recorded the machine list anyway, and ``python:3.12-slim`` is
    published for s390x, i686 and armv7l, none of which appear in it. A reader
    evaluating that marker concluded greenlet was absent from an image that
    contains it: the under-report direction, which is the one this generator exists
    to prevent.

    ``typing-extensions`` is the same shape and is asserted alongside, because a
    fix that special-cased greenlet would pass on greenlet alone.
    """
    lock = python_lock.load(REPO_ROOT / "uv.lock")
    by_name = {
        component.name: component
        for component in python_lock.components(lock, "hegemony", ("api",), ())
    }
    for name in ("greenlet", "typing-extensions"):
        component = by_name[name]
        markers = [value for key, value in component.properties if key == "hegemony:pypi:marker"]
        assert markers == [], f"{name} is required unconditionally and must carry no marker"


def test_first_party_distributions_are_flagged_and_unlicensed() -> None:
    """First-party packages are marked and assert no licence.

    The flag is derivable from ``pyproject.toml``: the local path sources and
    the pinned plugin packages. The licence of another repository is not
    restated, so none is claimed -- see the honesty contract in
    ``docs/development/sbom.md``.
    """
    lock = python_lock.load(REPO_ROOT / "uv.lock")
    first_party = artifacts._first_party(REPO_ROOT)
    assert first_party, "expected first-party packages in pyproject.toml"

    flagged = [
        component
        for component in python_lock.components(lock, "hegemony", ("api",), (), first_party)
        if ("hegemony:first-party", "true") in component.properties
    ]
    assert flagged
    for component in flagged:
        assert component.licenses == ()
        local = ("hegemony:pypi:source", "registry") not in component.properties
        if local:
            assert component.purl == "", "a local checkout has no registry package URL"
        else:
            assert component.purl.startswith("pkg:pypi/hegemony-"), component.purl


def test_no_component_carries_two_contradictory_hashes() -> None:
    """A component has at most one digest per algorithm, and it is the installed one.

    CycloneDX's ``hash`` object holds only an algorithm and a value, so two
    ``SHA-256`` entries on one component are two contradictory claims about the
    same bytes with no way to tell which file each describes. Emitting the sdist
    digest alongside the wheel's did exactly that for 70 of the 105 components in
    the api document.

    What survives in ``hashes`` is the wheel, and only where a single
    ``py3-none-any`` wheel is installed everywhere. The sdist digest is still
    recorded, under a property that names it.
    """
    lock = python_lock.load(REPO_ROOT / "uv.lock")
    components = python_lock.components(lock, "hegemony", ("api",), ())
    assert components

    for component in components:
        algorithms = [algorithm for algorithm, _ in component.hashes]
        assert len(algorithms) == len(set(algorithms)), f"{component.name}: {component.hashes}"

    by_name = {component.name: component for component in components}

    # 45 wheels: no single hash is true of the component, so none is emitted.
    cryptography = by_name["cryptography"]
    properties = dict(cryptography.properties)
    assert int(properties["hegemony:pypi:wheels"]) > 1
    assert cryptography.hashes == ()
    assert properties["hegemony:pypi:sdist-sha256"], "the sdist fact is kept, and named"

    # One pure-Python wheel: that file is what every image installs.
    single = by_name["typing-extensions"]
    assert len(single.hashes) == 1
    assert single.hashes[0][0] == "SHA-256"
    assert single.hashes[0][1] != dict(single.properties)["hegemony:pypi:sdist-sha256"], (
        "the recorded hash must be the wheel's, not the sdist's"
    )


def test_a_requirement_with_no_package_entry_fails_loudly() -> None:
    """An inconsistent lockfile stops the generator instead of leaving a hole."""
    lock = {
        "package": [
            {
                "name": "hegemony",
                "version": "0.0.0",
                "source": {"virtual": "."},
                "dependencies": [{"name": "ghost"}],
            }
        ]
    }
    with pytest.raises(SystemExit, match="ghost"):
        python_lock.components(lock, "hegemony")


def test_an_unknown_source_shape_fails_loudly() -> None:
    """A Git or URL source stops the generator rather than getting a PyPI purl.

    ``uv`` can resolve a package from a Git revision. Every "not local, therefore
    registry" default would then emit ``pkg:pypi/<name>@<version>`` for code that
    came from a branch, and a scanner would look up the advisories of a completely
    different artefact. Failing is the only safe response to a shape nobody has
    decided how to describe.
    """
    lock = {
        "package": [
            {
                "name": "hegemony",
                "version": "0.0.0",
                "source": {"virtual": "."},
                "dependencies": [{"name": "from-git"}],
            },
            {
                "name": "from-git",
                "version": "1.0.0",
                "source": {"git": "https://example.invalid/x.git?rev=abc"},
            },
        ]
    }
    with pytest.raises(SystemExit, match="unsupported source"):
        python_lock.components(lock, "hegemony")


def test_an_unknown_lockfile_format_fails_loudly() -> None:
    """A future uv.lock format version stops the walk instead of being guessed at.

    Only the format ``version`` is checked, not ``revision``: uv bumps the revision
    for additive changes, and failing on those would fire the gate on routine
    upgrades. A gate that fires on unrelated upgrades is a gate that gets removed.
    """
    lock = {
        "version": 2,
        "package": [{"name": "hegemony", "version": "0.0.0", "source": {"virtual": "."}}],
    }
    with pytest.raises(SystemExit, match="format version 2"):
        python_lock.components(lock, "hegemony")


# --------------------------------------------------------------------------
# The npm closure
# --------------------------------------------------------------------------


def test_scoped_and_nested_names_resolve_correctly() -> None:
    """Lockfile paths map to package names, scopes and nesting included."""
    assert npm_lock.package_name("node_modules/@babel/code-frame") == "@babel/code-frame"
    assert npm_lock.package_name("node_modules/vite/node_modules/esbuild") == "esbuild"
    assert npm_lock.package_name("node_modules/react") == "react"


def test_scoped_package_url_keeps_the_scope() -> None:
    """A scoped name percent-encodes its ``@`` and keeps the scope segment.

    Dropping the scope would merge distinct packages that share a bare name, and
    a scanner would then look up the wrong advisories.
    """
    lock = npm_lock.load(REPO_ROOT / "apps" / "ui" / "package-lock.json")
    scoped = [
        component for component in npm_lock.components(lock) if component.name.startswith("@")
    ]
    assert scoped
    for component in scoped:
        assert component.purl.startswith("pkg:npm/%40")


def test_dependency_edges_resolve_by_node_lookup() -> None:
    """Requirements become edges, resolved the way Node resolves them.

    A flat list of 700 packages with no edges would make every one of them look
    like a direct dependency of the application.
    """
    lock = npm_lock.load(REPO_ROOT / "apps" / "ui" / "package-lock.json")
    components = npm_lock.components(lock)
    keys = {component.key for component in components}
    edges = sum(len(component.depends_on) for component in components)
    assert edges > len(components), "expected a real graph, not a list"
    for component in components:
        for target in component.depends_on:
            assert target in keys, f"{component.key} -> {target} is dangling"


def test_nested_resolution_prefers_the_closest_node_modules() -> None:
    """A nested copy wins over the top-level one, as Node would resolve it."""
    paths = {
        "node_modules/a",
        "node_modules/a/node_modules/shared",
        "node_modules/shared",
    }
    assert (
        npm_lock._resolve("node_modules/a", "shared", paths) == "node_modules/a/node_modules/shared"
    )
    assert npm_lock._resolve("", "shared", paths) == "node_modules/shared"
    assert npm_lock._resolve("node_modules/a", "absent", paths) is None


def test_build_only_packages_are_listed_but_excluded() -> None:
    """The development tree is present at scope ``excluded``, not dropped.

    The runtime image contains no npm package at all -- only nginx and a built
    bundle -- so neither "list everything as required" nor "drop the dev tree"
    describes it. Both trees are listed and labelled.
    """
    lock = npm_lock.load(REPO_ROOT / "apps" / "ui" / "package-lock.json")
    components = npm_lock.components(lock)
    scopes = {component.scope for component in components}
    assert scopes == {"required", "excluded"}

    for component in components:
        tree = dict(component.properties)["hegemony:npm:tree"]
        assert tree == ("development" if component.scope == "excluded" else "production")


def test_integrity_is_converted_to_hex() -> None:
    """A base64 Subresource Integrity value is recorded as a hex digest."""
    entry = {
        "version": "1.0.0",
        "integrity": "sha512-MGQsmw10ZyI+EJo45CdSER4zEb+p31LpDAFp2Z3gkSd1yqVZGi0Ebx++YTEMonJy4oChEMLsxZ64j8FH6sSqtQ==",
    }
    hashes = npm_lock._hashes(entry)
    assert hashes == (
        (
            "SHA-512",
            "30642c9b0d7467223e109a38e42752111e3311bfa9df52e90c0169d99de09127"
            "75caa5591a2d046f1fbe61310ca27272e280a110c2ecc59eb88fc147eac4aab5",
        ),
    )


def test_a_missing_integrity_is_recorded_rather_than_ignored() -> None:
    """An entry with no integrity says so, so an empty hash list is not ambiguous."""
    component = npm_lock._component("node_modules/x", {"version": "1.0.0"})
    assert component.hashes == ()
    assert ("hegemony:npm:integrity", "absent") in component.properties


def test_bundled_dependencies_are_also_components_in_their_own_right() -> None:
    """A package bundled inside another tarball is still listed separately.

    ``@tailwindcss/oxide-wasm32-wasi`` ships six packages inside its own tarball.
    If any of them had no separate lockfile entry it would be code that ships and
    appears nowhere in the inventory, so the coverage is asserted rather than
    assumed -- and the bundling itself is recorded, because the bytes exist in two
    places and a reader chasing a vulnerability to its file needs to know.
    """
    lock = npm_lock.load(REPO_ROOT / "apps" / "ui" / "package-lock.json")
    listed = {component.name for component in npm_lock.components(lock)}

    bundlers = 0
    for path, entry in lock["packages"].items():
        bundled = entry.get("bundleDependencies") or []
        if not bundled:
            continue
        bundlers += 1
        assert set(bundled) <= listed, f"{path}: {sorted(set(bundled) - listed)}"
        component = next(
            c for c in npm_lock.components(lock) if c.name == npm_lock.package_name(path)
        )
        assert ("hegemony:npm:bundles", " ".join(sorted(bundled))) in component.properties
    assert bundlers, "expected at least one package with bundleDependencies"


# --------------------------------------------------------------------------
# The deployment surface
# --------------------------------------------------------------------------


def test_build_stage_images_are_not_claimed_to_ship() -> None:
    """The Go toolchain is in the worker document at scope ``excluded``.

    ``Dockerfile.worker`` compiles two binaries in ``golang:...`` stages and then
    starts again from ``python:3.12-slim``. None of the toolchain's bytes reach the
    published image, so listing it as content of that image would be false --
    and omitting it would hide what compiled the binaries that do ship.
    """
    document = artifacts.build(REPO_ROOT, _artifact("worker"))
    by_name = {component.name: component for component in document.components}
    assert by_name["golang"].scope == "excluded"
    assert by_name["python"].scope == "required"


def test_programs_built_from_source_are_listed() -> None:
    """shoutrrr, the Docker CLI and its buildx plugin appear, with the commit compiled.

    No other inventory in this repository can see them: they are not PyPI or npm
    distributions, not installed by apt or apk, and not part of the base image.
    One of them runs against a mounted host Docker socket, which makes it the most
    privileged binary in the deployment and the worst one to leave unlisted.
    """
    document = artifacts.build(REPO_ROOT, _artifact("worker"))
    go = {
        component.name: component
        for component in document.components
        if component.purl.startswith("pkg:golang/")
    }
    assert "github.com/docker/cli" in go
    assert any("shoutrrr" in name for name in go)

    for module in ("github.com/docker/cli", "github.com/docker/buildx"):
        assert module in go, module
        revision = dict(go[module].properties)["hegemony:source-build:revision"]
        assert re.fullmatch(r"[0-9a-f]{40}", revision), (
            f"{module}: a tag is mutable; pin the commit"
        )


def test_os_packages_are_attributed_to_the_image_that_installs_them() -> None:
    """``ulogd2`` is in egress-nflog and in no other image document."""
    egress = artifacts.build(REPO_ROOT, _artifact("egress-nflog"))
    assert "ulogd2" in {component.name for component in egress.components}

    for slug in ("api", "worker", "scheduler", "ui"):
        other = artifacts.build(REPO_ROOT, _artifact(slug))
        assert "ulogd2" not in {component.name for component in other.components}, slug


def test_the_same_repository_at_two_references_stays_two_components(
    rendered: dict[str, dict],
) -> None:
    """``python:3.12-slim`` pinned and unpinned are distinct, and so are the docker tags.

    The silent-merge failure, and it is live in this tree today: the worker image
    pins ``python`` by digest while api and scheduler take the floating tag, and the
    dind overlay names both ``docker:29-cli`` and ``docker:29-dind``. Keying a
    component on the repository alone -- which the licence gate legitimately does,
    because a licence is a property of the repository -- would collapse each pair
    and lose the fact that one of them is pinned.

    The expected count is derived from the deploy tree rather than written down.
    An earlier version asserted ``python`` appears exactly twice, and a new compose
    overlay adding ``python:3.13-alpine`` failed it -- a correct third component
    reported as a defect. A count copied out of today's tree tests the tree, not
    the property, and the property is that distinct references stay distinct.
    """
    platform = rendered["hegemony-platform.cdx.json"]

    # Only the files the platform document is built from. `collect_references`
    # walks the whole deploy tree, which includes Dockerfile.ui -- the dev image,
    # deliberately outside the document because it is never published and never
    # conveyed. Comparing every reference in the tree against a document that
    # covers the five published Dockerfiles plus the compose services is
    # comparing two different populations; it happened to agree only while the
    # dev and prod UI images named the same node tag, and stopped the moment the
    # prod builder was pinned by digest.
    covered = {artifact.dockerfile for artifact in artifacts.CATALOGUE}

    versions: dict[str, set[str]] = {}
    for reference in image_inventory.collect_references(REPO_ROOT):
        source = str(reference.source)
        if Path(source).name.startswith("Dockerfile") and source not in covered:
            continue
        # The version lives only in `raw`; `repository` has already had tag and
        # digest stripped, which is what the allowlist is keyed on.
        repository, tag, digest = image_inventory.split_reference(reference.raw)
        # Mirrors the one rule `image_component` applies before a version exists:
        # an unexpanded shell variable names nothing, so those references collapse.
        resolved = "" if "$" in (digest or tag) else (digest or tag)
        # Keyed on the whole repository, registry and namespace included. Keying on
        # the last path segment conflates `temporalio/ui` with
        # `ghcr.io/hegemony-sh/hegemony/ui` -- two unrelated images that would then
        # vouch for each other, which is the same mistake this test exists to catch.
        versions.setdefault(repository, set()).add(resolved)

    multiply_referenced = {name for name, seen in versions.items() if len(seen) > 1}
    assert {"docker"} <= multiply_referenced, (
        f"the fixture this test needs is gone: {sorted(multiply_referenced)}"
    )

    for repository in sorted(multiply_referenced):
        matching = [c for c in platform["components"] if c["name"] == repository]
        refs = {c["bom-ref"] for c in matching}
        assert len(refs) == len(matching), f"{repository}: duplicate bom-refs in {refs}"
        assert len(matching) == len(versions[repository]), (
            f"{repository} is referenced at {sorted(versions[repository])} but the "
            f"document carries {len(matching)} component(s): {[c['purl'] for c in matching]}"
        )


def test_digest_pinning_is_visible_in_the_output(
    documents: tuple[artifacts.Document, ...],
) -> None:
    """A digest-pinned reference uses the digest; a tag-only one says it is not pinned.

    Both branches are asserted over whatever the tree currently holds, not over
    named files. The earlier version used ``python`` in ``Dockerfile.api`` as its
    tag-only example and broke the moment that base was pinned -- a test failing
    because the repository got better is a test that will be deleted rather than
    read. What must stay true is that the two states remain distinguishable, so
    the test finds an example of each and fails only if a whole branch vanishes.
    """
    components = [
        component
        for document in documents
        for component in document.components
        if component.purl.startswith("pkg:docker/")
    ]
    pinned = [c for c in components if c.version.startswith("sha256:")]
    tag_only = [c for c in components if ("hegemony:image:pinned", "tag-only") in c.properties]

    assert pinned, "no digest-pinned image left; the digest branch is untested"
    assert tag_only, "no tag-only image left; delete this branch rather than leaving it vacuous"

    for component in pinned:
        # The digest is the version and the mutable tag survives as a qualifier,
        # so a reader can see both which bytes and which tag named them.
        assert "tag=" in component.purl, component.purl
        assert ("hegemony:image:pinned", "tag-only") not in component.properties

    for component in tag_only:
        assert not component.version.startswith("sha256:"), component.purl
        assert "sha256:" not in component.purl, component.purl


def test_external_services_appear_only_in_the_platform_document(
    documents: tuple[artifacts.Document, ...],
) -> None:
    """PostgreSQL is part of the platform and of no published image.

    An image document that listed the services running beside it would answer
    "what is exposed in the api image" wrongly, and the platform document that
    omitted them would answer "what does a deployment run" wrongly.
    """
    platform = next(d for d in documents if d.slug == artifacts.PLATFORM_SLUG)
    assert "postgres" in {component.name for component in platform.components}

    for document in documents:
        if document.slug == artifacts.PLATFORM_SLUG:
            continue
        assert "postgres" not in {component.name for component in document.components}, (
            document.slug
        )


def test_a_stage_reused_as_the_final_base_is_still_the_runtime_base() -> None:
    """``FROM base`` as the last instruction resolves back to the real image.

    A legal and common way to share a layer. Deciding the role by textual position
    alone labelled the actual base OS ``build-stage`` -- and therefore
    ``scope: excluded`` -- so the document said the published image's base was not
    in the published image, and named no runtime base at all.
    """
    roles = _roles(
        "FROM debian:bookworm-slim AS base\n"
        "RUN true\n"
        "FROM golang:1.26 AS builder\n"
        "RUN true\n"
        "FROM base\n"
        "COPY --from=builder /out /usr/local/bin/\n"
    )
    assert roles["debian:bookworm-slim"] == "runtime-base"
    assert roles["golang:1.26"] == "build-stage"


def test_a_from_inside_a_heredoc_is_not_an_instruction() -> None:
    """Shell text in a heredoc body cannot take over the runtime-base decision.

    The last ``FROM`` decides which image ships, so a heredoc near the end of a
    Dockerfile containing the word FROM made the document name something that is
    not the base image as the base image.
    """
    roles = _roles(
        "FROM alpine:3.20\nRUN <<EOF\necho 'FROM elastic/elasticsearch:8.0'\nEOF\nRUN true\n"
    )
    assert roles == {"alpine:3.20": "runtime-base"}


def test_a_copied_in_image_named_by_an_arg_is_not_dropped() -> None:
    """``COPY --from=${IMAGE}`` is inventoried, and reaches the licence gate.

    The guard that skips bare stage names looked for a colon or a slash in the
    *raw* token, and an unexpanded ``${IMAGE}`` has neither -- so a whole copied-in
    image was classified as an internal label and disappeared from both the bill of
    materials and the gate that reviews image licences.
    """
    roles = _roles(
        "ARG TOOL=ghcr.io/example/tool:1.2.3\n"
        "FROM alpine:3.20\n"
        "COPY --from=${TOOL} /tool /usr/local/bin/tool\n"
    )
    assert roles["ghcr.io/example/tool:1.2.3"] == "copied-in"


def test_a_clone_url_before_its_branch_still_yields_a_source_build(tmp_path: Path) -> None:
    """``git clone <url> --branch v1`` is recorded, not silently skipped.

    A pattern requiring ``--branch`` before the URL matches neither this spelling
    nor ``-b``, and the consequence is not a cosmetic gap: it drops a whole program
    compiled into a published image from the only inventory that can see it.
    """
    dockerfile = tmp_path / "deploy" / "compose" / "Dockerfile.thing"
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text(
        "ARG THING_VERSION=1.2.3\n"
        "ARG THING_COMMIT=" + "a" * 40 + "\n"
        "FROM golang:1.26\n"
        'RUN git clone --depth 1 https://github.com/example/thing.git . --branch "v${THING_VERSION}" \\\n'
        "    && go build ./...\n",
        encoding="utf-8",
    )
    builds = image_inventory.collect_source_builds(tmp_path)
    assert [(b.module, b.version, b.revision) for b in builds] == [
        ("github.com/example/thing", "v1.2.3", "a" * 40)
    ]


def test_a_program_built_in_a_throwaway_module_is_a_source_build(tmp_path: Path) -> None:
    """``go get <command>@v1`` then ``go build <command>`` records the command only.

    A Dockerfile builds a program this way when it must raise one of the
    program's dependencies, which ``go install <command>@v1`` cannot do. The
    dependency named beside it in the same ``go get`` is a version choice, not a
    program in the image, so it must not be listed as one.
    """
    dockerfile = tmp_path / "deploy" / "compose" / "Dockerfile.thing"
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text(
        "ARG TOOL_VERSION=1.2.3\n"
        "FROM golang:1.26\n"
        "WORKDIR /src/tool\n"
        "RUN go mod init example.invalid/tool-build \\\n"
        "    && go get github.com/example/tool/cmd/tool@v${TOOL_VERSION} golang.org/x/net@v0.60.0 \\\n"
        "    && CGO_ENABLED=0 go build -o /out/tool github.com/example/tool/cmd/tool\n",
        encoding="utf-8",
    )
    builds = image_inventory.collect_source_builds(tmp_path)
    assert [(b.package_path, b.module, b.version) for b in builds] == [
        ("github.com/example/tool/cmd/tool", "github.com/example/tool", "v1.2.3")
    ]


def test_every_source_operand_of_a_copy_is_a_candidate(tmp_path: Path) -> None:
    """A COPY names as many sources as it likes, in either of Docker's two forms.

    The rule is that the last operand is the destination and every earlier one is a
    source. A fixed-arity pattern that assumed exactly one source matched nothing
    at all on a two-source copy, and matched a bracket-and-comma fragment on the
    JSON form. Both failures are silent: the candidate never reaches
    ``scripts/sbom/artifacts.py``, so a first-party tree that is physically inside
    a published image stays scoped ``excluded`` -- which this repository defines as
    "not in the deployed artefact at all".
    """
    dockerfile = tmp_path / "deploy" / "compose" / "Dockerfile.thing"
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text(
        "FROM scratch AS build\n"
        "FROM scratch\n"
        # Two sources, shell form.
        "COPY --from=step_plugins plugins/steps_shell plugins/steps_flow /dest/\n"
        # Two sources, JSON form, with the quoting and commas that made a
        # fixed-arity pattern capture `\"plugins/steps_probe\",` verbatim.
        'COPY --from=step_plugins ["plugins/steps_probe", "plugins/steps_monitor", "/d/"]\n'
        # A flag after --from, which is legal and position-independent.
        "COPY --from=step_plugins --chown=1000:1000 plugins/steps_general/ /dest/\n"
        # Not a named build context: an earlier stage, and a registry reference.
        "COPY --from=build /out/ignored /dest/\n"
        "COPY --from=docker.io/library/busybox:1 /bin/ignored /dest/\n"
        # No --from at all: a path in the build context, not a named one.
        "COPY ./ignored /dest/\n",
        encoding="utf-8",
    )
    assert image_inventory.collect_copied_trees(tmp_path) == {
        "deploy/compose/Dockerfile.thing": {
            "hegemony-steps-shell",
            "hegemony-steps-flow",
            "hegemony-steps-probe",
            "hegemony-steps-monitor",
            "hegemony-steps-general",
        }
    }


def test_a_shell_expansion_before_the_tag_does_not_corrupt_the_reference() -> None:
    """``split_reference`` slices the real string, not one of a different length.

    The tag search runs against a copy with expansions masked out; masking them to
    a single character shifted every later index, so the repository and tag came
    back cut in the wrong places -- and the truncated tag no longer contained a
    ``$``, which is what the unresolved-tag honesty check looks for.
    """
    repository, tag, digest = image_inventory.split_reference("${REGISTRY}/org/app:1.2.3")
    assert (repository, tag, digest) == ("${REGISTRY}/org/app", "1.2.3", "")

    repository, tag, digest = image_inventory.split_reference("reg.example/org/app:${TAG}")
    assert (repository, tag, digest) == ("reg.example/org/app", "${TAG}", "")


def test_working_tree_only_files_are_ignored(tmp_path: Path) -> None:
    """A git-ignored compose file cannot add components to a generated document.

    ``.gitignore`` blesses ``docker-compose.override.yml`` and
    ``deploy/compose/.local/``. Both are one developer's local business, and both
    were being read -- so a developer with a port-remapping override got
    ``sbom:verify`` failing for them and nobody else, with a message that said
    nothing about why. Same class of ambient state as the environment variable the
    generator refuses to read.
    """
    compose = tmp_path / "deploy" / "compose"
    (compose / ".local").mkdir(parents=True)
    (compose / "docker-compose.yml").write_text(
        "services:\n  db:\n    image: postgres:15-alpine\n", encoding="utf-8"
    )
    (compose / "docker-compose.override.yml").write_text(
        "services:\n  cache:\n    image: valkey/valkey:8-alpine\n", encoding="utf-8"
    )
    (compose / ".local" / "scratch.yml").write_text(
        "services:\n  x:\n    image: memcached:1\n", encoding="utf-8"
    )
    found = {reference.repository for reference in image_inventory.collect_references(tmp_path)}
    assert found == {"postgres"}


def test_an_untagged_reference_is_not_called_an_operator_supplied_tag() -> None:
    """A missing tag and an operator-supplied tag are labelled differently.

    ``unresolved-tag`` tells a reader to go and find the variable that decides the
    version. For a reference with no tag at all there is no such variable, and the
    fact is a different one: the image resolves to ``latest``.
    """
    untagged = deployment.image_component(
        image_inventory.Reference(
            "alpine", "alpine", Path("deploy/compose/Dockerfile.x"), "runtime-base"
        ),
        None,
    )
    assert ("hegemony:image:pinned", "no-tag") in untagged.properties
    assert untagged.version == ""


def test_a_go_command_package_is_not_reported_as_its_module() -> None:
    """The package URL names the module, with the command package as a subpath.

    ``go install github.com/nicholas-fedor/shoutrrr/shoutrrr`` names a command
    inside a module. Recording the whole path as the module produced a package URL
    for a module that does not exist -- so it matches no advisory -- and a
    version-control URL that resolves to nothing.
    """
    document = artifacts.build(REPO_ROOT, _artifact("worker"))
    shoutrrr = next(c for c in document.components if "shoutrrr" in c.name)
    assert shoutrrr.name == "github.com/nicholas-fedor/shoutrrr"
    assert shoutrrr.purl == "pkg:golang/github.com/nicholas-fedor/shoutrrr@v0.17.0#shoutrrr"
    assert ("vcs", "https://github.com/nicholas-fedor/shoutrrr") in shoutrrr.external_references
    assert (
        "hegemony:source-build:package",
        "github.com/nicholas-fedor/shoutrrr/shoutrrr",
    ) in shoutrrr.properties


def test_a_build_only_os_package_is_optional_not_excluded() -> None:
    """gcc is ``optional``: present in the published images, and not needed by them.

    The tier in ``deploy/.os-packages-allowed.txt`` records how a package is used,
    which is what decides whether copyleft reaches Hegemony's own code. It does not
    say the bytes were removed, and no Dockerfile here uninstalls gcc, so
    ``excluded`` would tell a scanner to ignore a compiler that is present. Nor is
    it ``required``: nothing in the api or worker image needs a compiler at
    runtime, and ``required`` on a GPL-3.0-or-later component invites a licensing
    reader to infer linkage where the tier says build-time use.
    """
    for slug in ("api", "worker"):
        document = artifacts.build(REPO_ROOT, _artifact(slug))
        gcc = next(c for c in document.components if c.name == "gcc")
        assert gcc.scope == "optional", slug
        assert ("hegemony:os:tier", "build-only") in gcc.properties


def _roles(dockerfile: str) -> dict[str, str]:
    """``{reference: role}`` for one Dockerfile's text."""
    return {raw: role for raw, role in image_inventory._dockerfile_references(dockerfile)}


# --------------------------------------------------------------------------
# The licensing model: AGPL-3.0-or-later
# --------------------------------------------------------------------------

# Licences known to be compatible with AGPL-3.0-or-later code. The check fails
# closed: an identifier this set does not name counts as incompatible, so a
# licence nobody thought about -- APSL, CPAL, MS-PL, a LicenseRef -- fails
# rather than passing unexamined. GPL-3.0, AGPL-3.0 and GPL-2.0-or-later are in
# it because AGPL-3.0 section 13 permits combining with GPL-3.0 work; LGPL-2.x
# lets a recipient take the code under GPL-2.0 or any later version; MPL-2.0
# names the GPL as a secondary licence. GPL-2.0-only, AGPL-1.0-only, EPL, CDDL,
# MPL-1.x and the source-available licences are absent because they are not.
#
# Stated here rather than imported from scripts/check-image-licenses.py on
# purpose: this test is the second, independent statement of the rule.
#
# Matched exactly, never as a substring or prefix, because LGPL is the case the
# distinction exists for: "LGPL-2.0-only" contains the substring "GPL-2.0-only",
# and a substring test would judge a compatible licence by an incompatible one.
_AGPL_COMPATIBLE = frozenset(
    {
        "AGPL-1.0-or-later",
        "AGPL-3.0-only",
        "AGPL-3.0-or-later",
        "GPL-1.0-or-later",
        "GPL-2.0-or-later",
        "GPL-3.0-only",
        "GPL-3.0-or-later",
        "LGPL-2.0-only",
        "LGPL-2.0-or-later",
        "LGPL-2.1-only",
        "LGPL-2.1-or-later",
        "LGPL-3.0-only",
        "LGPL-3.0-or-later",
        "MPL-2.0",
        "0BSD",
        "Apache-2.0",
        "Artistic-2.0",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "BSL-1.0",
        "CC0-1.0",
        "curl",
        "ISC",
        "MIT",
        "MIT-0",
        "NCSA",
        "PostgreSQL",
        "PSF-2.0",
        "Python-2.0",
        "Unicode-3.0",
        "Unicode-DFS-2016",
        "Unlicense",
        "UPL-1.0",
        "X11",
        "Zlib",
    }
)


def _identifiers(text: str) -> list[str]:
    """The SPDX identifiers inside a licence string or compound expression."""
    cleaned = text.replace("(", " ").replace(")", " ")
    for operator in (" WITH ", " AND ", " OR "):
        cleaned = cleaned.replace(operator, "|")
    return [part.strip() for part in cleaned.split("|") if part.strip()]


def _is_agpl_incompatible(text: str) -> bool:
    """Whether ``text`` is not known to combine with AGPL-3.0-or-later code.

    Reads a compound expression the way a distributor may act on it. ``OR`` is a
    choice the distributor makes, so a dual-licensed component is incompatible
    only when *every* arm is -- ``EPL-2.0 OR GPL-2.0-or-later`` is not, because
    the GPL arm is available and is the one this repository elects. ``AND`` is
    cumulative, so any incompatible arm makes the whole incompatible. An arm is
    compatible only when its identifier is in ``_AGPL_COMPATIBLE``.

    Treating a disjunction as incompatible would be the wrong answer, not a
    conservative one: it would report the licence that makes dual-licensed
    dependencies usable as the reason they are not.
    """
    cleaned = text.replace("(", " ").replace(")", " ")
    for conjunct in re.split(r"\s+AND\s+", cleaned):
        arms = [arm.strip() for arm in re.split(r"\s+OR\s+", conjunct) if arm.strip()]
        # An exception ("GPL-2.0-only WITH Classpath-exception-2.0") is judged on
        # its base identifier; the exception can only widen what is permitted.
        bases = [arm.split(" WITH ", 1)[0].strip() for arm in arms]
        if not any(base in _AGPL_COMPATIBLE for base in bases):
            return True
    return False


def _is_linked(component: dict, properties: dict[str, str]) -> bool:
    """Whether this component's licence governs a Hegemony process.

    Two populations, one question. An OS package says how it is used through its
    tier, and only ``linked`` reaches Hegemony's code -- ``git`` is executed over
    a process boundary, which is mere aggregation. A PyPI distribution carries no
    tier because there is nothing to distinguish: a required wheel is imported
    into the process, which is the linked case by construction.

    Everything else -- npm build tooling, base images, services an operator runs
    beside Hegemony -- is not linked and is not judged here.
    """
    tier = properties.get("hegemony:os:tier")
    if tier is not None:
        return tier == "linked"
    return component.get("purl", "").startswith("pkg:pypi/") and (
        component.get("scope") == "required"
    )


def test_no_agpl_incompatible_licence_on_a_linked_component(rendered: dict[str, dict]) -> None:
    """Nothing linked into a Hegemony process is AGPL-incompatible, per the documents.

    This is LICENSING.md's load-bearing claim expressed over the generated
    inventory: a library *linked into* a Hegemony process forms one work with
    Hegemony's own code, so its licence must be compatible with
    AGPL-3.0-or-later. The tier records how each OS package is used, so the
    invariant is checkable -- and checking it here means the bill of materials
    confirms the licensing position rather than merely coexisting with it.

    ``scripts/check-image-licenses.py`` enforces the same rule at the source. Two
    independent statements of one invariant is the point: this one is over the
    artefact a customer actually reads.
    """
    for name, document in rendered.items():
        for component in document["components"]:
            properties = {
                entry["name"]: entry["value"] for entry in component.get("properties", [])
            }
            if not _is_linked(component, properties):
                continue
            for entry in component.get("licenses", []):
                text = entry.get("expression") or "".join(entry.get("license", {}).values())
                assert not _is_agpl_incompatible(text), (
                    f"{name}: {component['name']} is {text} and linked into a Hegemony "
                    f"process, but that licence cannot be combined with AGPL-3.0-or-later"
                )


def test_no_licence_is_emitted_as_free_text(rendered: dict[str, dict]) -> None:
    """Every licence in every document is an SPDX identifier or expression.

    `license.name` validates against the schema and is inert: it is the field
    CycloneDX provides for a licence that names nothing an enumeration knows, so
    no scanner matches it and no policy rule fires on it. Two populations used to
    land there. Fourteen PyPI distributions arrived with PyPI's legacy free text
    ("Apache 2", "MIT License", "BSD"), and five base images carried this
    repository's own `OS-AGGREGATE` marker -- which was the worse of the two,
    because it turned "the contents are a mixture" into a positive assertion that
    the component is under a licence by that name, on images whose Debian and
    Alpine userlands demonstrably contain GPL-2.0.

    A base image now states the licences that are known to apply, and the
    `compositions` entry says the enumeration is not exhaustive. That pairing is
    the honest encoding: a floor a machine can act on, plus an explicit statement
    that it is a floor.
    """
    free_text = {
        (name, component["name"], entry["license"]["name"])
        for name, document in rendered.items()
        for component in document["components"]
        for entry in component.get("licenses", [])
        if "license" in entry and "name" in entry["license"]
    }
    assert not free_text, sorted(free_text)


def test_a_base_image_states_its_copyleft_and_says_it_is_incomplete(
    rendered: dict[str, dict],
) -> None:
    """The GPL in a base userland is visible, and marked as not exhaustive.

    The two halves are only correct together: the licences alone would read as
    an inventory of an unmodified distribution userland, which no one can
    produce, and the composition alone would say nothing about what is in there.
    """
    platform = rendered["hegemony-platform.cdx.json"]
    debian = next(c for c in platform["components"] if c["name"] == "debian")
    expression = debian["licenses"][0]["expression"]
    assert "GPL-2.0-or-later" in expression
    assert "LGPL-2.1-or-later" in expression

    incomplete = {
        reference
        for composition in platform.get("compositions", [])
        if composition["aggregate"] == "incomplete"
        for reference in composition.get("assemblies", [])
    }
    assert debian["bom-ref"] in incomplete, "a stated floor must be marked as a floor"


def test_the_compatibility_check_actually_reaches_the_python_closure(
    rendered: dict[str, dict],
) -> None:
    """The linked population includes PyPI wheels, not just OS packages.

    Guards the way this check used to pass: it read `hegemony:os:tier` and
    skipped every component that had none, which is every Python distribution in
    every document. asyncssh is the case that made the omission visible -- it is
    required by the worker and carries a GPL arm -- so a green result meant
    nothing for the half of the inventory that is actually imported into a
    Hegemony process. Naming it here keeps the population honest even if the
    licence itself is later re-elected.
    """
    worker = rendered["hegemony-worker.cdx.json"]
    linked = {
        component["name"]
        for component in worker["components"]
        if _is_linked(
            component,
            {entry["name"]: entry["value"] for entry in component.get("properties", [])},
        )
    }
    assert "asyncssh" in linked
    assert "paramiko" in linked, "an LGPL wheel must be judged, not skipped"
    # An executed OS program is still excluded -- the tier, not the absence of
    # one, is what decides for the packages that carry it.
    assert "curl" not in linked
    # And build tooling that never reaches a Hegemony process stays out.
    assert "gcc" not in linked


def test_the_compatibility_rule_separates_compatible_from_incompatible() -> None:
    """GPL-3.0, AGPL-3.0 and LGPL are permitted; GPL-2.0-only, EPL, the
    source-available licences and any licence the rule does not know are not.

    The distinction is the whole content of LICENSING.md's position on linked
    dependencies, so it is asserted directly rather than left to whichever
    licences the current lockfile happens to contain. It also pins the bug the
    exact match prevents: a substring test forbids ``LGPL-2.0-only`` because
    that string contains ``GPL-2.0-only``, which would have made compatible LGPL
    dependencies -- paramiko and scp, reached through netmiko, are LGPL-2.1 --
    look like violations the moment the rule was applied beyond OS packages.
    And it pins that the rule fails closed: APSL, CPAL, MS-PL and NASA are
    GPL-incompatible licences that no short list of forbidden ones would name.
    """
    for permitted in (
        "LGPL-2.1-or-later",
        "LGPL-3.0-only",
        "LGPL-2.0-only",
        "GPL-2.0-or-later",
        "GPL-3.0-only",
        "GPL-3.0-or-later",
        "AGPL-3.0-only",
        "AGPL-3.0-or-later",
        "AGPL-1.0-or-later",
        "MPL-2.0",
        "Apache-2.0",
        "MIT",
        "PostgreSQL",
    ):
        assert not _is_agpl_incompatible(permitted), permitted

    for incompatible in (
        "GPL-2.0-only",
        "GPL-2.0",
        "AGPL-1.0-only",
        "EPL-2.0",
        "CDDL-1.0",
        "MPL-1.1",
        "Apache-1.1",
        "BSD-4-Clause",
        "BUSL-1.1",
        "SSPL-1.0",
        "Elastic-2.0",
        "APSL-2.0",
        "CPAL-1.0",
        "MS-PL",
        "NASA-1.3",
        "LicenseRef-Proprietary",
    ):
        assert _is_agpl_incompatible(incompatible), incompatible

    # OR is the distributor's choice, so one compatible arm is enough -- this is
    # asyncssh's case, and the reason it can ship at all.
    assert not _is_agpl_incompatible("EPL-2.0 OR GPL-2.0-or-later")
    assert not _is_agpl_incompatible("Apache-2.0 OR MIT")
    # ... but a disjunction of two incompatible arms is still incompatible.
    assert _is_agpl_incompatible("GPL-2.0-only OR EPL-2.0")
    # AND is cumulative: one incompatible arm is enough.
    assert _is_agpl_incompatible("MIT AND GPL-2.0-only")
    assert not _is_agpl_incompatible("MIT AND GPL-3.0-or-later")
    assert not _is_agpl_incompatible("Apache-2.0 AND BSD-3-Clause")


def test_overlay_only_services_are_optional(rendered: dict[str, dict]) -> None:
    """A service an operator opts into is ``optional``, and names its overlay.

    LICENSING.md states that no third-party service the default dev and prod
    deployments start is strong-copyleft or source-available, which is a claim about
    what a deployment runs, not about what an operator could add. A document that listed every
    overlay's services at ``scope: required`` contradicted that in front of the one
    reader the distinction exists for.
    """
    platform = rendered["hegemony-platform.cdx.json"]
    by_name = {}
    for component in platform["components"]:
        properties = {entry["name"]: entry["value"] for entry in component.get("properties", [])}
        if properties.get("hegemony:image:role") == "service":
            by_name.setdefault(component["name"], (component, properties))

    relay, properties = by_name["alpine/socat"]
    assert relay["scope"] == "optional"
    assert "hegemony:image:overlay" in properties

    openbao, properties = by_name["openbao/openbao"]
    assert openbao["scope"] == "optional"
    assert properties["hegemony:image:overlay"] == "openbao-internal"

    # A base-file service stays required, or the distinction would be vacuous.
    postgres, properties = by_name["postgres"]
    assert postgres["scope"] == "required"
    assert "hegemony:image:overlay" not in properties
    # ... and it sheds `default-in` with it. See the test below for why.


def test_default_in_never_appears_without_the_overlay_it_qualifies(
    documents: tuple[artifacts.Document, ...],
) -> None:
    """``default-in`` is a qualifier on ``overlay``, never a claim on its own.

    It says "this opt-in overlay is one the launcher opts into for you", which
    answers a question only an ``optional`` overlay component raises. On a required
    base-file service there is no question to answer, and an answer anyway does
    active harm: PostgreSQL was the sole required image carrying
    ``default-in: dev prod``, while the api, scheduler, ui, worker and temporal
    images -- every bit as present in both environments -- carried nothing. A
    reader compares those rows and concludes the api image is not in the default
    set, which is the opposite of true.

    The merge already drops ``overlay`` from a component that some base file also
    declares. Dropping the anchor and keeping the qualifier is what produced the
    orphan, so they leave together.

    Built from the sources rather than read back from ``sbom/``, so a change to
    the merge rule fails here whether or not anyone regenerated the documents.
    """
    orphans = {}
    for document in documents:
        for component in document.components:
            names = {name for name, _ in component.properties}
            if "hegemony:image:default-in" not in names:
                continue
            if "hegemony:image:overlay" not in names:
                orphans[component.name] = dict(component.properties)["hegemony:image:default-in"]
    assert not orphans, (
        f"default-in with no overlay to qualify: {sorted(orphans)}. `required` already says "
        "what default-in would say for a base-file service, and says it without inviting a "
        "false contrast against the required images that carry no such property."
    )


def test_overlay_names_match_the_compose_launchers() -> None:
    """``COMPOSE_OVERLAYS`` is exactly what the launchers accept, both of them.

    The list decides which services are optional, so it decides what the documents
    say a deployment contains. It is hand-written; this holds it against the scripts
    that actually select them, so a new overlay cannot quietly be reported as part
    of every deployment.

    Both launchers, because reading only ``dc.sh`` was how ``demo`` was missed:
    ``deploy/compose/Taskfile.yml`` carries a second, longer list and is the only
    place the demo stack is selected. An overlay absent from ``COMPOSE_OVERLAYS`` is
    treated as a base environment file, which is the failure direction that matters
    -- its services are reported at ``required`` scope, in every deployment.
    """
    script = (REPO_ROOT / "deploy" / "compose" / "dc.sh").read_text(encoding="utf-8")
    # `docker-compose.${ENV}.yml` is the base and is not captured by the pattern.
    selected = set(re.findall(r"-f \./docker-compose\.([a-z0-9-]+)\.yml", script))

    taskfile = (REPO_ROOT / "deploy" / "compose" / "Taskfile.yml").read_text(encoding="utf-8")
    valid = re.search(r'VALID_OVERLAYS="([^"]+)"', taskfile)
    assert valid, "deploy/compose/Taskfile.yml no longer declares VALID_OVERLAYS"

    assert set(deployment.COMPOSE_OVERLAYS) == selected | set(valid.group(1).split())


def test_an_always_applied_overlay_is_part_of_every_deployment(
    documents: tuple[artifacts.Document, ...],
) -> None:
    """The sandbox's services are ``required``, and nothing says they can be left out.

    docker-compose.dind.yml is still a file of its own, which is why ``dind`` stays
    in ``COMPOSE_OVERLAYS`` and the test above still finds its ``-f``. But both
    launchers add it whatever ``SERVICES`` says, so ``optional`` -- "only a named
    overlay starts this" -- would be false, and false about egress-nflog, whose
    payload is the GPL-2.0-only ulogd2. ``overlay`` and ``default-in`` go too: each
    tells a reader the service is one an operator chose.

    The expected services are read from the compose file rather than written down,
    so one added to the sandbox is held to the same rule. Built from the sources,
    so the rule fails here whether or not anyone regenerated the documents.
    """
    platform = next(d for d in documents if d.slug == artifacts.PLATFORM_SLUG)
    for overlay in deployment.COMPOSE_ALWAYS_APPLIED:
        declared = f"{artifacts.COMPOSE}/docker-compose.{overlay}.yml"
        expected = {
            image_inventory.split_reference(reference.raw)[0]
            for reference in image_inventory.collect_references(REPO_ROOT)
            if reference.role == "service" and reference.source.as_posix() == declared
        }
        found = [
            component
            for component in platform.components
            if ("hegemony:image:declared-in", declared) in component.properties
        ]
        assert {component.name for component in found} == expected, declared
        for component in found:
            assert component.scope == "required", component.purl
            names = {name for name, _ in component.properties}
            assert not names & {"hegemony:image:overlay", "hegemony:image:default-in"}, (
                component.purl
            )

    # The component the licensing position turns on, so an emptied list cannot pass.
    egress = "ghcr.io/hegemony-sh/hegemony/egress-nflog"
    assert any(
        component.name == egress and component.scope == "required"
        for component in platform.components
    ), f"{egress} is not a required component of the platform document"


def _overlays_in(argv: list[str], base: str = "") -> set[str]:
    """The overlay names in a compose command line, the base file left out."""
    named = {
        match.group(1)
        for argument in argv
        if (match := re.search(r"docker-compose\.([a-z0-9-]+)\.yml$", argument))
    }
    return named - {base}


def _overlays_dc_sh_applies(tmp_path: Path, env: str, services: str) -> set[str]:
    """The overlays ``dc.sh`` puts on the compose command line, run for real.

    dc.sh ends in ``exec docker compose ...``; a stub ``docker`` first on PATH
    prints the argv it is handed instead. Running the script, rather than matching
    its text, is what tells an append inside the ``core`` gate from one outside it.
    """
    stub = tmp_path / "docker"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    stub.chmod(0o755)
    compose_dir = REPO_ROOT / "deploy" / "compose"
    result = subprocess.run(
        ["bash", str(compose_dir / "dc.sh"), "config"],
        cwd=compose_dir,
        capture_output=True,
        text=True,
        check=False,
        # Nothing inherited: BUILD=local or EXTRA_FILES in the caller's shell would
        # add files the launcher's defaults do not.
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "ENV": env, "SERVICES": services},
    )
    assert result.returncode == 0, result.stderr
    return _overlays_in(result.stdout.split(), base=env)


def _overlays_the_taskfile_applies(services: str, env: str) -> set[str]:
    """The overlays the compose Taskfile's ``OVERLAY_FLAGS`` script emits.

    The script is taken from the YAML and run as written, with its three template
    variables filled in, so this reads the launcher rather than a paraphrase of it.
    """
    compose_dir = REPO_ROOT / "deploy" / "compose"
    taskfile = yaml.safe_load((compose_dir / "Taskfile.yml").read_text(encoding="utf-8"))
    script = taskfile["tasks"]["_compose"]["vars"]["OVERLAY_FLAGS"]["sh"]
    script = script.replace("{{.SERVICES}}", services).replace("{{.COMPOSE_DIR}}", str(compose_dir))
    script = script.replace("{{.ENV}}", env)
    assert "{{" not in script, "OVERLAY_FLAGS grew a template variable this test does not fill"
    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0, result.stderr
    return _overlays_in(result.stdout.split())


def test_default_and_always_applied_overlays_match_the_launchers(tmp_path: Path) -> None:
    """``COMPOSE_DEFAULTS`` and ``COMPOSE_ALWAYS_APPLIED`` are what the launchers start.

    Both are hand-written, and between them they decide which overlay services the
    documents call ``required`` and which carry ``default-in``. An always-applied
    overlay the launchers stopped applying would leave its services ``required``
    in a deployment that no longer runs them; one they started applying and this
    list missed would leave them ``optional`` in every deployment.

    ``core`` is the probe for the second list: it is the smallest stack either
    launcher builds, so whatever it still carries is what no ``SERVICES`` value
    can leave out. The first list records dc.sh's defaults, so only dc.sh is asked
    for it; both launchers are asked for the second, for the reason the test above
    gives.
    """
    always = set(deployment.COMPOSE_ALWAYS_APPLIED)
    for env, defaults in deployment.COMPOSE_DEFAULTS.items():
        assert _overlays_dc_sh_applies(tmp_path, env, "core") == always, env
        assert _overlays_dc_sh_applies(tmp_path, env, "") == set(defaults) | always, env
        assert _overlays_the_taskfile_applies("core", env) == always, env


def test_documents_cite_the_licensing_model(rendered: dict[str, dict]) -> None:
    """Each subject points at LICENSING.md, not just at an SPDX identifier.

    An SPDX identifier says which licence applies, not what it asks of a
    distributor or how this repository applies it to linked and executed
    components. LICENSING.md says that, so the document points at it.
    """
    version, _ = artifacts.project_metadata(REPO_ROOT)
    expected = artifacts.licensing_url(version)
    for name, document in rendered.items():
        subject = document["metadata"]["component"]
        assert {"type": "license", "url": expected} in subject.get("externalReferences", []), name


def test_licensing_reference_is_pinned_to_the_release_tag() -> None:
    """The licence reference names a tag, so it cannot change under a reader.

    ``main`` moves. A bill of materials that cites ``blob/main/LICENSING.md``
    is asserting terms it does not control, and the assertion silently becomes
    false the next time that file is edited. The release tags ``vX.Y.Z``, so a
    document generated in the release commit names an immutable path.
    """
    version, _ = artifacts.project_metadata(REPO_ROOT)
    assert version, "pyproject.toml declares a version"
    assert artifacts.licensing_url(version).endswith(f"/blob/v{version}/LICENSING.md")
    # An unversioned checkout has no tag to name, and must not emit `blob/v/`.
    assert artifacts.licensing_url("").endswith("/blob/main/LICENSING.md")


def test_licensing_tag_format_matches_the_release_configuration() -> None:
    """The ``v`` prefix is semantic-release's, not this generator's invention.

    If the release is ever reconfigured to tag differently, the URL this module
    builds stops resolving -- so the assumption is asserted here rather than left
    in a comment.

    What matters is the tag format that takes effect, not whether the key is
    written down. ``.releaserc.json`` currently omits ``tagFormat`` and inherits
    semantic-release's default of ``v${version}``; spelling that same value out
    explicitly changes nothing about the tags produced, so this must accept it.
    Testing for the key's absence instead would fail a configuration that is
    correct, which teaches the next reader to delete the test rather than trust
    it.
    """
    release = json.loads((REPO_ROOT / ".releaserc.json").read_text(encoding="utf-8"))
    assert release.get("tagFormat", "v${version}") == "v${version}", (
        "the release no longer tags v${version}, so the licence reference "
        "scripts/sbom/artifacts.py builds points at a tag that does not exist"
    )
    assert "sbom/*.cdx.json" in _github_plugin_asset_paths(release), (
        "the release must attach the documents generated from the tag's sources, "
        "or a released document names a tag whose LICENSING.md it was not "
        "generated against"
    )


def _github_plugin_asset_paths(release: dict) -> list[str]:
    """The asset paths ``@semantic-release/github`` attaches to the release."""
    for plugin in release.get("plugins", []):
        if isinstance(plugin, list) and plugin[0] == "@semantic-release/github":
            return [
                asset if isinstance(asset, str) else asset["path"]
                for asset in plugin[1].get("assets", [])
            ]
    return []


def _git_plugin_assets(release: dict) -> list[str]:
    """The asset globs ``@semantic-release/git`` is configured to commit."""
    for plugin in release.get("plugins", []):
        if isinstance(plugin, list) and plugin[0] == "@semantic-release/git":
            return plugin[1].get("assets", [])
    return []


def test_pypi_components_carry_a_licence(rendered: dict[str, dict]) -> None:
    """The PyPI half of every document states licences, not blanks.

    ``uv.lock`` has no licence field -- the key is absent from its schema -- so
    for a while every PyPI component came out unlicensed while the npm half of
    the same document sat near complete, because ``package-lock.json`` does carry
    one. A bill of materials read by a licence reviewer that answers "unknown"
    for 90 of 112 components is not doing the job it exists for.

    The floor is deliberately a floor and not an exact number: it must fail if
    the committed map stops being read or stops being refreshed, and must not
    fail because one upstream project declares nothing.
    """
    for name, document in rendered.items():
        pypi = [
            component
            for component in document["components"]
            if component.get("purl", "").startswith("pkg:pypi/")
            and not any(
                property["name"] == "hegemony:first-party"
                for property in component.get("properties", [])
            )
        ]
        if not pypi:
            continue
        licensed = [component for component in pypi if component.get("licenses")]
        assert len(licensed) >= int(len(pypi) * 0.9), (
            f"{name}: only {len(licensed)} of {len(pypi)} third-party PyPI components carry a "
            f"licence. Run 'task licenses:python' and commit THIRD-PARTY-LICENSES.json."
        )


def test_the_licence_map_covers_every_pinned_distribution() -> None:
    """The map must describe the lockfile, or coverage rots one bump at a time.

    This is the same assertion ``generate-python-licenses.py --check`` makes, and
    it is duplicated here on purpose: that check runs in the static-checks job
    behind a path filter, and this one runs wherever the test suite does. A gate
    that a new dependency can walk past is the failure mode the map exists to
    prevent, so it is worth two doors.
    """
    lock = python_lock.load(REPO_ROOT / "uv.lock")
    pinned = {
        f"{package['name']}=={package['version']}"
        for package in lock["package"]
        if package.get("source", {}).get("registry")
    }
    committed = json.loads((REPO_ROOT / python_lock.LICENCE_MAP).read_text(encoding="utf-8"))[
        "packages"
    ]
    assert pinned == committed.keys(), (
        f"missing: {sorted(pinned - committed.keys())[:5]}, "
        f"stale: {sorted(committed.keys() - pinned)[:5]}. Run 'task licenses:python'."
    )


def test_first_party_distributions_assert_no_licence(rendered: dict[str, dict]) -> None:
    """Hegemony's own packages (extensions and pinned plugins) are flagged, never licensed.

    Their licence is a fact about another repository, which this one cannot read
    -- and now that the map fills in everything else, a blank here has to stay a
    deliberate silence rather than looking like the gap that was just closed.
    """
    for name, document in rendered.items():
        for component in document["components"]:
            first_party = any(
                property["name"] == "hegemony:first-party"
                for property in component.get("properties", [])
            )
            if first_party:
                assert not component.get("licenses"), (
                    f"{name}: {component['name']} is first-party and must assert no licence"
                )


def test_the_linkage_tier_is_visible_to_a_generic_viewer(rendered: dict[str, dict]) -> None:
    """The exec/linked distinction must survive leaving this repository.

    It is the load-bearing claim in the licensing position: a copyleft program
    that is executed is mere aggregation, and the same licence on a library that
    is linked would reach Hegemony's own code. That argument is worthless if the
    only place it appears is a ``hegemony:`` property, which no SBOM viewer
    reads -- and it did not appear anywhere else. Every OS package was
    ``type: library`` with no description, so a viewer showed ``git``
    (GPL-2.0-only, executed, harmless) and ``libpq-dev`` (linked) identically.

    So the tier is now carried by ``type`` and ``description``, the two fields
    every viewer renders, and this pins that. ``library`` is reserved for the
    linked tier; anything executed or build-only is an ``application``.
    """
    seen = {"exec": 0, "linked": 0, "build-only": 0}
    for name, document in rendered.items():
        for component in document["components"]:
            tier = next(
                (
                    property["value"]
                    for property in component.get("properties", [])
                    if property["name"] == "hegemony:os:tier"
                ),
                None,
            )
            if tier is None:
                continue
            seen[tier] = seen.get(tier, 0) + 1
            expected = "library" if tier == "linked" else "application"
            assert component["type"] == expected, (
                f"{name}: {component['name']} is tier {tier} but type {component['type']}; "
                f"a viewer would read it as {'linked' if component['type'] == 'library' else 'separate'}"
            )
            assert component.get("description"), (
                f"{name}: {component['name']} states its tier only in a hegemony: property"
            )

    assert seen["exec"] and seen["linked"], (
        f"both branches must be exercised, saw {seen}; without a linked example this "
        f"test would pass on a document that called everything an application"
    )


def test_first_party_components_are_identifiable(rendered: dict[str, dict]) -> None:
    """Hegemony's own code is marked, because Hegemony's licence covers only it.

    LICENSING.md: "AGPL-3.0-or-later covers Hegemony's own code. Hegemony cannot
    grant rights over third-party software distributed alongside it." A reader
    working out which components that sentence applies to needs to be able to tell
    them apart, and the sibling plugin distributions look like any other dependency
    until the flag says otherwise.
    """
    api = rendered["hegemony-api.cdx.json"]
    flagged = [
        component
        for component in api["components"]
        if {"name": "hegemony:first-party", "value": "true"} in component.get("properties", [])
    ]
    assert len(flagged) >= 10, "the plugin SDKs and wheels must be identifiable"

    subject = api["metadata"]["component"]
    assert subject["licenses"] == [{"license": {"id": "AGPL-3.0-or-later"}}]


def test_only_real_spdx_identifiers_become_a_license_id() -> None:
    """``BSD`` is free text; ``BSD-3-Clause`` is an identifier.

    CycloneDX's ``license.id`` is a reference to the SPDX enumeration, so a value
    outside it does not merely overclaim -- the document fails schema validation.
    A shape test cannot see this: ``BSD`` is shaped exactly like ``MIT``, is a
    common licence field in older npm packages, and is not an SPDX identifier.

    Nothing in the current lockfile trips it. The exposure is the next
    ``npm update``, and neither the `sbom-sync` hook nor the Static Checks job
    would catch it -- both only compare bytes, and the schema test below runs in
    the Python job, which an npm-only change does not trigger.
    """
    assert license_kind("MIT") == "id"
    assert license_kind("GPL-2.0-only") == "id"
    assert license_kind("MIT OR Apache-2.0") == "expression"

    for free_text in ("BSD", "Apache 2.0", "MIT/X11", "UNLICENSED", "SEE LICENSE IN LICENSE"):
        assert license_kind(free_text) == "name", free_text


def test_no_vendored_spdx_id_is_rejected_by_the_schema() -> None:
    """Every vendored identifier must be one the validating schema accepts.

    Vendored because the generator is stdlib-only, and gated here because the two
    sides decide different things: this list decides what ``license_kind`` calls
    an ``id``, and the schema decides what a document may carry. An identifier in
    the list but not in the schema is the exact defect the vendoring exists to
    prevent -- ``license_kind`` returns ``id``, and validation then rejects the
    document.

    A SUBSET, not equality, and the asymmetry is the point. The two failure
    directions are not equally bad:

    * vendored but not in the schema -- an invalid document. A real defect.
    * in the schema but not vendored -- the licence is written as
      ``license.name`` instead of ``license.id``. Less precise, always valid.

    Equality would fail the build for the second case, which is how this test
    failed on CI: the list had been generated against a newer
    ``cyclonedx-python-lib`` than ``uv.lock`` resolves, so it claimed 33
    identifiers -- ``UnRAR``, ``WordNet``, ``Vixie-Cron`` and others -- that the
    validating schema does not know. Asserting the subset catches that, and
    stops a routine library bump from failing a build over identifiers nothing
    in this repository uses.

    Refresh with ``task sbom:refresh-spdx`` to regain the precision when the
    library moves forward; nothing breaks until then.
    """
    pytest.importorskip(
        "cyclonedx.schema", reason="the enumeration ships with cyclonedx-python-lib"
    )
    resources = importlib.resources.files("cyclonedx.schema") / "_res"
    published = set(
        json.loads((resources / "spdx.SNAPSHOT.schema.json").read_text(encoding="utf-8"))["enum"]
    )
    unknown = spdx_licenses.SPDX_LICENSE_IDS - published
    assert not unknown, (
        f"{len(unknown)} vendored identifier(s) are not in the schema this "
        f"environment validates against, so license_kind would emit a license.id "
        f"the validator rejects: {sorted(unknown)[:10]}. Run 'task sbom:refresh-spdx' "
        f"and commit scripts/sbom/spdx_licenses.py"
    )


def test_an_unresolved_digest_is_not_reported_as_a_version() -> None:
    """A ``@${DIGEST}`` that no ARG resolved is absent, not a version.

    The same rule as for an unresolved tag, and it was missed because a non-empty
    digest also skipped the branch that records what is unknown -- so the shell
    text became the version and went into the package URL. It survives an ARG with
    no default, and every compose ``image:``, which no ARG expansion reaches.
    """
    component = deployment.image_component(
        image_inventory.Reference(
            "example/app",
            "example/app:1.0@${IMAGE_DIGEST}",
            Path("deploy/compose/docker-compose.dev.yml"),
            "service",
        ),
        None,
    )
    assert component.version == "1.0", "the resolved tag survives"
    assert "$" not in component.purl
    assert ("hegemony:image:digest-source", "${IMAGE_DIGEST}") in component.properties

    # A real digest still wins over the tag.
    digest = "sha256:" + "a" * 64
    resolved = deployment.image_component(
        image_inventory.Reference(
            "example/app",
            f"example/app:1.0@{digest}",
            Path("deploy/compose/docker-compose.dev.yml"),
            "service",
        ),
        None,
    )
    assert resolved.version == digest
    assert "tag=1.0" in resolved.purl


def test_allowlist_licences_are_spdx_shaped_or_a_known_marker() -> None:
    """No free text can reach a CycloneDX ``license.id`` field.

    The serializer decides between an SPDX identifier, an SPDX expression and free
    text from the string alone. That is only safe while the allowlists hold
    identifiers, so the constraint is enforced at the source: a prose licence field
    fails here, rather than being emitted as an identifier that validates and lies.
    """
    for allowlist in deployment.allowlists(REPO_ROOT):
        for entry in allowlist.values():
            tokens = re.split(r"\s+(?:OR|AND|WITH)\s+", entry.license_id)
            for token in tokens:
                assert SPDX_TOKEN_RE.match(token.strip("()")), (
                    f"{entry.repository}: {entry.license_id!r} is not SPDX-shaped"
                )


def test_an_operator_supplied_tag_is_not_reported_as_a_version(
    rendered: dict[str, dict],
) -> None:
    """A shell expansion never reaches a version or a package URL.

    The compose files name Hegemony's own images as
    ``ghcr.io/.../api:${HEGEMONY_IMAGE_TAG:?...}``, and the operator's Docker
    resolves that, not anything here. Copying the text into a version field would
    put braces, a default and an error message -- spaces included -- into a package
    URL, which is worse than admitting the version is unknown, because it looks
    like data and a tool would parse it. The variable is kept as a property so a
    reader can see which one decides the answer.
    """
    for name, document in rendered.items():
        for component in document["components"]:
            assert "$" not in component.get("version", ""), f"{name}: {component['bom-ref']}"
            assert "$" not in component.get("purl", ""), f"{name}: {component['bom-ref']}"
            assert " " not in component.get("purl", ""), f"{name}: {component['bom-ref']}"

    platform = rendered["hegemony-platform.cdx.json"]
    api_image = next(
        component
        for component in platform["components"]
        if component["name"].endswith("/hegemony/api")
    )
    properties = {entry["name"]: entry["value"] for entry in api_image["properties"]}
    assert properties["hegemony:image:pinned"] == "unresolved-tag"
    assert "HEGEMONY_IMAGE_TAG" in properties["hegemony:image:tag-source"]
    assert "version" not in api_image


def test_platform_document_links_to_each_image_document(
    generated: Path, rendered: dict[str, dict]
) -> None:
    """Each of Hegemony's own images points at the document that details it.

    The platform document lists the five published images as constituents without
    repeating their contents. A reader holding only that document would otherwise
    have no way to discover that the detail exists.
    """
    platform = rendered["hegemony-platform.cdx.json"]
    linked = {}
    for component in platform["components"]:
        for reference in component.get("externalReferences", []):
            if reference["type"] == "bom":
                linked[component["name"]] = reference["url"]

    assert linked == {
        artifact.image: artifacts.output_name_for(artifact.slug) for artifact in artifacts.CATALOGUE
    }
    # Resolved the way a consumer resolves an iri-reference: against the directory
    # the document is in, not against the repository root. The prefixed form used
    # to pass this test by naming a real file from the root while resolving to
    # sbom/sbom/... for anyone actually reading the document.
    for url in linked.values():
        assert (generated / url).is_file(), url
        assert "/" not in url, f"{url} is not a sibling of the document that links it"


# --------------------------------------------------------------------------
# The documents themselves
# --------------------------------------------------------------------------


def test_documents_validate_against_the_cyclonedx_schema(rendered: dict[str, dict]) -> None:
    """Every document validates against the official CycloneDX 1.6 JSON schema.

    The gate that was missing. ``sbom:verify`` compares bytes and the structural
    tests here check the fields this generator knows it writes, so nothing noticed
    whether the result was a *valid* CycloneDX document -- and the one field where
    that is easy to get wrong is ``license.id``, whose schema type is the SPDX
    enumeration and whose value comes from unreviewed npm manifests. A routine
    ``npm update`` could have landed an invalid document with a green build.

    The schema ships inside ``cyclonedx-python-lib``, which reaches this
    environment transitively through ``pip-audit``. Skipped rather than failed when
    it is absent, because the generator itself is stdlib-only on purpose and this
    test must not be the thing that makes a dependency mandatory.
    """
    jsonschema = pytest.importorskip("jsonschema", reason="validation needs jsonschema")
    referencing = pytest.importorskip("referencing", reason="validation needs referencing")
    pytest.importorskip("cyclonedx.schema", reason="the schema ships with cyclonedx-python-lib")
    # Fetched through importorskip rather than a `from ... import` so the
    # typechecker does not have to resolve it: `referencing` reaches this
    # repository only transitively, under `jsonschema`, and `ty` rightly refuses
    # to resolve a module nothing declares.
    draft7 = pytest.importorskip(
        "referencing.jsonschema", reason="validation needs referencing"
    ).DRAFT7

    resources = importlib.resources.files("cyclonedx.schema") / "_res"

    def load(name: str) -> dict:
        return json.loads((resources / name).read_text(encoding="utf-8"))

    def retrieve(uri: str):
        # The bundled schema $refs its siblings by bare filename, and the files on
        # disk carry a `.SNAPSHOT` infix.
        stem = uri.rsplit("/", 1)[-1]
        for candidate in (stem, stem.replace(".schema.json", ".SNAPSHOT.schema.json")):
            try:
                return draft7.create_resource(load(candidate))
            except FileNotFoundError:
                continue
        raise LookupError(uri)

    validator = jsonschema.Draft7Validator(
        load("bom-1.6.SNAPSHOT.schema.json"),
        registry=referencing.Registry(retrieve=retrieve),
    )
    for name, document in rendered.items():
        errors = sorted(
            validator.iter_errors(document), key=lambda error: list(error.absolute_path)
        )
        assert not errors, "\n".join(
            f"{name}: {'/'.join(str(part) for part in error.absolute_path)}: {error.message}"
            for error in errors[:5]
        )


def test_documents_declare_cyclonedx_16(rendered: dict[str, dict]) -> None:
    """Every document is a CycloneDX 1.6 BOM with the fields the spec requires."""
    for name, document in rendered.items():
        assert document["bomFormat"] == "CycloneDX", name
        assert document["specVersion"] == "1.6", name
        assert document["version"] == 1, name
        assert document["serialNumber"].startswith("urn:uuid:"), name
        assert document["metadata"]["component"]["name"], name
        assert document["metadata"]["tools"]["components"][0]["name"] == "hegemony-sbom"


def test_component_fields_are_valid(rendered: dict[str, dict]) -> None:
    """Types, scopes and hash algorithms stay inside the CycloneDX enumerations."""
    types = {"library", "application", "container", "platform", "operating-system"}
    scopes = {"required", "optional", "excluded"}
    algorithms = {"SHA-256", "SHA-384", "SHA-512"}

    for name, document in rendered.items():
        for component in document["components"]:
            assert component["type"] in types, f"{name}: {component['type']}"
            assert component["scope"] in scopes, f"{name}: {component['scope']}"
            assert component["name"], name
            for digest in component.get("hashes", []):
                assert digest["alg"] in algorithms, f"{name}: {digest['alg']}"
                assert re.fullmatch(r"[0-9a-f]+", digest["content"]), name


def test_unknown_values_are_omitted_not_invented(rendered: dict[str, dict]) -> None:
    """Nothing is written as a placeholder standing in for "unknown".

    An SBOM that says ``NOASSERTION`` where CycloneDX has no such value, or an
    empty string for a version, turns "nobody knows" into an assertion a tool will
    act on. Absence is the honest encoding, so absence is what is asserted.
    """
    for name, document in rendered.items():
        for component in document["components"]:
            assert component.get("version") != "", name
            for entry in component.get("licenses", []):
                rendered_license = entry.get("expression") or "".join(
                    entry.get("license", {}).values()
                )
                assert rendered_license not in {"", "NOASSERTION", "NONE", "UNKNOWN"}, (
                    f"{name}: {component['bom-ref']}"
                )


def test_every_python_licence_is_traceable_to_the_committed_map(
    rendered: dict[str, dict],
) -> None:
    """No PyPI licence may appear that the committed map does not state.

    This test used to assert the opposite -- that PyPI components carry no
    licence at all -- and said that a change which started asserting them "has
    to come with a source for them, and this test is where that conversation
    happens". THIRD-PARTY-LICENSES.json is that source: generated by
    scripts/generate-python-licenses.py from the exact pinned version's PyPI
    metadata, committed, and read as one more committed input so the generator
    still needs no install and no network.

    So the assertion inverts rather than disappears. What must not happen is a
    licence appearing from somewhere else -- inferred from a name, defaulted, or
    copied off a sibling package -- so every value emitted is checked against the
    map, byte for byte.
    """
    committed = json.loads((REPO_ROOT / python_lock.LICENCE_MAP).read_text(encoding="utf-8"))[
        "packages"
    ]

    for name, document in rendered.items():
        for component in document["components"]:
            purl = component.get("purl", "")
            if not purl.startswith("pkg:pypi/") or not component.get("licenses"):
                continue
            key = f"{component['name']}=={component['version']}"
            entry = committed.get(key)
            assert entry, f"{name}: {key} carries a licence with no entry in the map"
            emitted = {
                value.get("expression")
                or value["license"].get("id")
                or value["license"].get("name")
                for value in component["licenses"]
            }
            assert emitted == {entry["license"]}, (
                f"{name}: {key} emits {emitted} but the map says {entry['license']!r}"
            )


def test_dependency_graph_references_only_declared_components(
    rendered: dict[str, dict],
) -> None:
    """Every ``ref`` and ``dependsOn`` names a component or the subject."""
    for name, document in rendered.items():
        known = {component["bom-ref"] for component in document["components"]}
        known.add(document["metadata"]["component"]["bom-ref"])
        for edge in document["dependencies"]:
            assert edge["ref"] in known, f"{name}: {edge['ref']}"
            for target in edge["dependsOn"]:
                assert target in known, f"{name}: {edge['ref']} -> {target}"


def test_opaque_components_have_no_dependency_entry(rendered: dict[str, dict]) -> None:
    """An image or OS package gets no ``dependsOn``, and a composition says why.

    CycloneDX gives an empty ``dependsOn`` and an absent one different meanings.
    Emitting an empty one for a Debian package would claim it depends on nothing,
    which is not something this repository is in a position to know.
    """
    for name, document in rendered.items():
        described = {edge["ref"] for edge in document["dependencies"]}
        opaque = {
            component["bom-ref"]
            for component in document["components"]
            if component["type"] == "container"
            or component.get("purl", "").startswith(("pkg:deb/", "pkg:apk/", "pkg:golang/"))
        }
        assert not (opaque & described), name

        unknown: set[str] = set()
        for composition in document["compositions"]:
            if composition["aggregate"] == "unknown":
                unknown.update(composition.get("dependencies", []))
        assert opaque <= unknown, f"{name}: undeclared unknowns {sorted(opaque - unknown)}"


def test_image_contents_are_declared_incomplete(rendered: dict[str, dict]) -> None:
    """Container components are marked as not enumerated, not as complete.

    Reading inside an image is a container scanner's job -- ``task
    security:trivy:images`` does it. What matters here is that the document does
    not imply otherwise.
    """
    for name, document in rendered.items():
        containers = {
            component["bom-ref"]
            for component in document["components"]
            if component["type"] == "container"
        }
        if not containers:
            continue
        incomplete: set[str] = set()
        for composition in document["compositions"]:
            if composition["aggregate"] == "incomplete":
                incomplete.update(composition.get("assemblies", []))
        assert containers <= incomplete, name


def test_documents_record_the_files_they_were_derived_from(
    rendered: dict[str, dict],
) -> None:
    """Each document names its inputs, and every one of them exists.

    So that a reader who disagrees with the inventory knows which file to change,
    and so that a renamed input fails a test instead of silently narrowing the
    document.
    """
    for name, document in rendered.items():
        inputs = [
            entry["value"]
            for entry in document["metadata"]["properties"]
            if entry["name"] == "hegemony:sbom:input"
        ]
        assert inputs, name
        for path in inputs:
            assert (REPO_ROOT / path).exists(), f"{name}: {path}"


def test_every_source_a_component_names_is_a_recorded_input(
    documents: tuple[artifacts.Document, ...],
) -> None:
    """A document's input list names every file its components came from.

    Not a tidiness check. The platform document's external services come from the
    compose files' ``image:`` lines, and a hand-written input list had omitted
    them -- so the document named the Dockerfiles and the allowlists while quietly
    depending on a dozen compose overlays a reader could not see. The list is now
    derived from what the components themselves report, and this test is what keeps
    a new source of facts from being added without appearing there.
    """
    for document in documents:
        # Half one: the properties the derivation itself uses. Imported rather
        # than restated, so the two cannot silently disagree.
        declared = {
            value
            for component in document.components
            for name, value in component.properties
            if name in artifacts._SOURCE_PROPERTIES
        }
        assert not declared - set(document.inputs), document.slug

        # Half two, and the one that earns the test: ANY property whose value is a
        # repository-relative path to a real file must be a recorded input,
        # whatever the property is called. The first half cannot see a parser that
        # starts reading a new file under a fourth property name -- it is derived
        # from the same tuple -- so on its own it can only ever confirm what the
        # production code already guarantees.
        for component in document.components:
            for name, value in component.properties:
                looks_like_a_source = (
                    value.startswith(("deploy/", "apps/", "packages/", "scripts/"))
                    and (REPO_ROOT / value).is_file()
                )
                if looks_like_a_source:
                    assert value in document.inputs, (
                        f"{document.slug}: {name}={value} is a file the document reads "
                        f"but does not record as an input"
                    )


def test_platform_document_covers_every_image_component(
    documents: tuple[artifacts.Document, ...],
) -> None:
    """Nothing in a per-image document is missing from the platform document.

    The two views are slices of one inventory. If an image's SBOM listed a
    component the platform's did not, one of them would be wrong, and the platform
    document is the one people hand to auditors.
    """
    platform = next(d for d in documents if d.slug == artifacts.PLATFORM_SLUG)
    covered = {component.key for component in platform.components}
    for document in documents:
        if document.slug == artifacts.PLATFORM_SLUG:
            continue
        missing = {component.key for component in document.components} - covered
        assert not missing, f"{document.slug}: {sorted(missing)[:5]}"


def test_platform_document_includes_the_development_closure(
    documents: tuple[artifacts.Document, ...],
) -> None:
    """Test and lint dependencies are in the platform document, marked excluded.

    They never ship, so no image document lists them; they are what runs to build
    and verify a release, so a supply-chain reader needs them somewhere.
    """
    platform = next(d for d in documents if d.slug == artifacts.PLATFORM_SLUG)
    pytest_component = next(
        component for component in platform.components if component.name == "pytest"
    )
    assert pytest_component.scope == "excluded"
    assert ("hegemony:pypi:tree", "development") in pytest_component.properties


def test_subject_version_and_licence_come_from_pyproject() -> None:
    """The platform's own version and licence are read, not hard-coded."""
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version, license_id = artifacts.project_metadata(REPO_ROOT)
    assert version == data["project"]["version"]
    assert license_id == data["project"]["license"]["text"]


def _artifact(slug: str) -> artifacts.Artifact:
    """The catalogue entry with this slug."""
    return next(entry for entry in artifacts.CATALOGUE if entry.slug == slug)


def test_components_are_hashable_and_totally_ordered() -> None:
    """Components sort by an explicit total key, so ties cannot reorder output."""
    first = Component(key="a", name="a", kind="library", version="1")
    second = Component(key="a", name="a", kind="library", version="2")
    assert first.sort_key() < second.sort_key()
    assert len({first, second}) == 2


# --------------------------------------------------------------------------
# The licence summary
# --------------------------------------------------------------------------


def test_the_summary_is_written_beside_the_documents_and_verified_with_them(
    generated: Path,
) -> None:
    """The reading guide is an output of the same generator, not a separate file.

    That is what makes it safe: it lands in the same ``rendered`` map, so
    ``--check`` compares it byte for byte with the documents. A summary
    maintained beside the documents rather than with them would drift, and a
    stale licence summary is worse than none.
    """
    assert (generated / summary.OUTPUT_NAME).is_file()
    result = run("--check", "--output-dir", str(generated))
    assert result.returncode == 0, result.stdout + result.stderr


def test_every_licence_in_the_documents_is_classified(
    documents: tuple[artifacts.Document, ...],
) -> None:
    """No licence reaches the summary as ``unclassified``.

    The classifier names its families explicitly and returns ``unclassified`` for
    anything else, so this is the gate that turns "a dependency bump introduced a
    licence nobody here has considered" into a failure a person reads, rather than
    a row quietly filed under a heading that may be wrong.
    """
    unknown = set()
    for allowlist in deployment.allowlists(REPO_ROOT):
        for entry in allowlist.values():
            for identifier in summary.identifiers(entry.license_id):
                if summary.classify(identifier) == "unclassified":
                    unknown.add(identifier)
    for document in documents:
        for component in document.components:
            for value in component.licenses:
                for identifier in summary.identifiers(value):
                    if summary.classify(identifier) == "unclassified":
                        unknown.add(identifier)
    assert not unknown, (
        f"unclassified licence(s): {sorted(unknown)}. Add each to the right family in "
        "scripts/sbom/summary.py after reading what it requires."
    )


def test_every_licence_has_an_obligation_entry(
    documents: tuple[artifacts.Document, ...],
) -> None:
    """No licence reaches the checklist with its obligations unstated.

    The same principle as the family classifier: an identifier the table does not
    name contributes nothing to its row, which would read as "this licence asks
    for nothing" -- the most dangerous possible default. Absent has to fail
    instead, so a licence arriving with a dependency bump gets read.
    """
    missing = set()
    for document in documents:
        for component in document.components:
            for value in component.licenses:
                for identifier in summary.identifiers(value):
                    if license_kind(identifier) != "id":
                        continue
                    if identifier not in summary._OBLIGATIONS:
                        missing.add(identifier)
    assert not missing, (
        f"no obligation entry for: {sorted(missing)}. Read the licence and add one to "
        "_OBLIGATIONS in scripts/sbom/summary.py; an empty frozenset is a valid answer "
        "for a licence that asks nothing, but it has to be written down."
    )


def test_an_or_expression_carries_both_arms_obligations() -> None:
    """A choice of licence widens what a reader must consider, not narrows it.

    asyncssh is `EPL-2.0 OR GPL-2.0-or-later`. Reporting only the elected arm would
    hide the choice; reporting the union is what lets someone see what electing the
    other arm would cost. The elected arm is a decision, recorded in
    THIRD-PARTY-NOTICES.md, not something this table should quietly apply.
    """
    both = summary.obligations("EPL-2.0 OR GPL-2.0-or-later")
    assert summary._OBLIGATIONS["EPL-2.0"] <= both
    assert summary._OBLIGATIONS["GPL-2.0-or-later"] <= both
    # The GPL arm reaches the combined work and the EPL arm does not, so the union
    # has to carry it or the table would understate the choice.
    assert "work" in both


def test_a_with_exception_is_not_read_as_a_second_licence() -> None:
    """SPDX ``WITH`` joins a licence to an exception, not two licences.

    ``GPL-2.0-only WITH Classpath-exception-2.0`` is one licence with a carve-out.
    Splitting on ``WITH`` handed ``Classpath-exception-2.0`` to the classifier as
    though it stood alone: it fell to ``unclassified`` and had no obligation entry,
    so the two gates that exist to catch a licence nobody has considered would have
    failed the build on a perfectly valid expression.

    The exception is dropped rather than classified. What it does is narrow the
    obligations of the licence it attaches to, and this file summarises what a
    licence asks before a reader turns to its text -- where the exception is
    written. The full value, exception included, is what the tables render.
    """
    expression = "GPL-2.0-only WITH Classpath-exception-2.0"
    assert summary.identifiers(expression) == ["GPL-2.0-only"]
    assert summary.classify("GPL-2.0-only") == summary.classify(expression.split(" WITH ")[0])
    assert summary.classify("GPL-2.0-only") != "unclassified"
    assert summary.obligations(expression) == summary._OBLIGATIONS["GPL-2.0-only"]

    # An exception attached to one arm of a compound expression leaves the other
    # arms alone; the split on AND/OR still happens, it just runs first.
    assert summary.identifiers("MIT OR (GPL-2.0-only WITH Classpath-exception-2.0)") == [
        "MIT",
        "GPL-2.0-only",
    ]


def test_the_summary_counts_each_component_once(
    documents: tuple[artifacts.Document, ...],
) -> None:
    """The all-documents table counts components, not appearances.

    The platform document is a superset of the five image documents, so summing
    per-document counts triple-counts most packages: MIT read 1342 for a set that
    holds 670. A reviewer reads that column as "how many notices do I owe", so the
    number has to be a count of distinct components.
    """
    tally = summary._counts(documents)

    distinct = {
        value: len(
            {
                component.key
                for document in documents
                for component in document.components
                if value in component.licenses
            }
        )
        for value in tally["*"]
    }
    assert tally["*"] == collections.Counter(distinct)

    platform = next(d for d in documents if d.slug == "platform")
    mit = sum(1 for component in platform.components if "MIT" in component.licenses)
    assert tally["*"]["MIT"] == mit, "the platform document already holds every MIT component"


def test_the_summary_links_every_identifier_to_its_text(
    generated: Path,
    documents: tuple[artifacts.Document, ...],
) -> None:
    """A reviewer can reach the authoritative licence from any row.

    The whole point of the file is that it makes no legal claim of its own, which
    only works if the text it defers to is one click away.
    """
    rendered = (generated / summary.OUTPUT_NAME).read_text(encoding="utf-8")
    seen = {
        identifier
        for document in documents
        for component in document.components
        for value in component.licenses
        for identifier in summary.identifiers(value)
    }
    for identifier in sorted(seen):
        if license_kind(identifier) != "id":
            continue
        assert f"https://spdx.org/licenses/{identifier}.html" in rendered, identifier


def test_linking_an_identifier_does_not_match_inside_a_longer_one() -> None:
    """A shorter identifier is never linked inside a longer one.

    Found while type-checking the first version, which substituted with repeated
    `str.replace`. `GPL-2.0-or-later` occurs inside `LGPL-2.0-or-later` and `MIT`
    inside `MIT-0`, so a value naming both produced a link to a licence that is not
    the one named -- in a compliance document, on the copyleft identifiers where it
    matters most. Sorting longest-first narrows it and does not close it, because
    the shorter identifier can still stand alone earlier in the string.
    """
    linked = summary._link("GPL-2.0-or-later AND LGPL-2.0-or-later")
    assert "[GPL-2.0-or-later](https://spdx.org/licenses/GPL-2.0-or-later.html)" in linked
    assert "[LGPL-2.0-or-later](https://spdx.org/licenses/LGPL-2.0-or-later.html)" in linked
    assert "L[GPL" not in linked, "the LGPL identifier was linked through its middle"

    linked = summary._link("MIT AND MIT-0")
    assert "[MIT](https://spdx.org/licenses/MIT.html)" in linked
    assert "[MIT-0](https://spdx.org/licenses/MIT-0.html)" in linked
    assert "MIT.html)-0" not in linked

    # Order-independence is the load-bearing claim: the boundary assertions do the
    # work, not a longest-first sort, so the shortest-first order -- the worst case
    # for leftmost alternation -- has to come out right too.
    assert summary._link("MIT-0 AND MIT") == (
        "[MIT-0](https://spdx.org/licenses/MIT-0.html) AND "
        "[MIT](https://spdx.org/licenses/MIT.html)"
    )

    # A value that is not an SPDX identifier is left alone rather than linked to a
    # page that does not exist.
    assert summary._link("OS-AGGREGATE") == "OS-AGGREGATE"


def test_the_summary_states_that_it_is_not_legal_advice(
    rendered: dict[str, dict], generated: Path
) -> None:
    """The disclaimer is load-bearing, so it is asserted rather than trusted.

    The file groups licences into obligation families, which reads like a legal
    reading unless it says plainly that it is not one. ``rendered`` is requested so
    this runs against a generated tree rather than whatever is on disk.
    """
    text = (generated / summary.OUTPUT_NAME).read_text(encoding="utf-8")
    assert "states no legal conclusion" in text
    assert "GENERATED FILE" in text


def test_supplier_defaults_to_the_project(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEGEMONY_SBOM_SUPPLIER_NAME", raising=False)
    monkeypatch.delenv("HEGEMONY_SBOM_SUPPLIER_URL", raising=False)
    assert cyclonedx.supplier() == {"name": "Hegemony project", "url": ["https://hegemony.sh"]}


def test_supplier_can_be_set_by_a_distributor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEGEMONY_SBOM_SUPPLIER_NAME", "Example Distributor Ltd")
    monkeypatch.setenv("HEGEMONY_SBOM_SUPPLIER_URL", "https://example.com")
    assert cyclonedx.supplier() == {
        "name": "Example Distributor Ltd",
        "url": ["https://example.com"],
    }


def test_blank_supplier_variables_fall_back_to_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEGEMONY_SBOM_SUPPLIER_NAME", "  ")
    monkeypatch.setenv("HEGEMONY_SBOM_SUPPLIER_URL", "")
    assert cyclonedx.supplier()["name"] == "Hegemony project"


def test_a_distributor_name_alone_gets_no_project_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEGEMONY_SBOM_SUPPLIER_NAME", "Example Distributor Ltd")
    monkeypatch.delenv("HEGEMONY_SBOM_SUPPLIER_URL", raising=False)
    assert cyclonedx.supplier() == {"name": "Example Distributor Ltd"}


def test_a_url_without_a_name_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEGEMONY_SBOM_SUPPLIER_NAME", raising=False)
    monkeypatch.setenv("HEGEMONY_SBOM_SUPPLIER_URL", "https://example.com")
    assert cyclonedx.supplier() == {"name": "Hegemony project", "url": ["https://hegemony.sh"]}
