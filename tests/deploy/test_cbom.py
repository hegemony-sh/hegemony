# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The cryptography inventory and its bill of materials.

``scripts/sbom/cryptography.py`` is written by hand, so these tests hold it to
the repository: every file it names exists, every algorithm it names is
defined, and every product version it names is the one deployed. A version
bump fails here until someone checks the product's defaults again.
"""

from __future__ import annotations

import importlib.resources
import importlib.util
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from scripts.sbom import cryptography as inventory

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE = REPO_ROOT / "deploy" / "compose"


def _version() -> str:
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]


def _document() -> dict:
    """The bill as the inventory renders it; the generator writes these bytes."""
    return json.loads(inventory.render(_version()))


def test_the_generator_writes_the_bill_the_inventory_renders(tmp_path: Path) -> None:
    """``scripts/generate-sbom.py`` writes exactly what ``render`` returns.

    The bill is not committed (releases attach it), so the generator's own
    output is what a release ships and what this compares.
    """
    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "generate-sbom.py"),
            "--output-dir",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    written = (tmp_path / inventory.OUTPUT_NAME).read_text(encoding="utf-8")
    assert written == inventory.render(_version())


def test_the_bill_is_a_valid_cyclonedx_16_document() -> None:
    jsonschema = pytest.importorskip("jsonschema", reason="validation needs jsonschema")
    referencing = pytest.importorskip("referencing", reason="validation needs referencing")
    pytest.importorskip("cyclonedx.schema", reason="the schema ships with cyclonedx-python-lib")
    draft7 = pytest.importorskip(
        "referencing.jsonschema", reason="validation needs referencing"
    ).DRAFT7
    resources = importlib.resources.files("cyclonedx.schema") / "_res"

    def load(name: str) -> dict:
        return json.loads((resources / name).read_text(encoding="utf-8"))

    def retrieve(uri: str):
        stem = uri.rsplit("/", 1)[-1]
        for candidate in (stem, stem.replace(".schema.json", ".SNAPSHOT.schema.json")):
            try:
                return draft7.create_resource(load(candidate))
            except FileNotFoundError:
                continue
        raise LookupError(uri)

    validator = jsonschema.Draft7Validator(
        load("bom-1.6.SNAPSHOT.schema.json"), registry=referencing.Registry(retrieve=retrieve)
    )
    errors = sorted(validator.iter_errors(_document()), key=lambda error: list(error.path))
    assert not errors, "\n".join(
        f"{'/'.join(str(part) for part in error.absolute_path)}: {error.message}"
        for error in errors[:5]
    )


def test_every_reference_resolves_and_every_algorithm_is_used() -> None:
    refs = [algorithm.ref for algorithm in inventory.ALGORITHMS]
    used = {ref for use in inventory.USES for ref in use.algorithms}

    assert len(refs) == len(set(refs))
    assert len({use.ref for use in inventory.USES}) == len(inventory.USES)
    assert used <= set(refs), sorted(used - set(refs))
    assert set(refs) <= used, sorted(set(refs) - used)
    assert {use.area for use in inventory.USES} == set(inventory.AREAS)


def test_every_algorithm_has_a_quantum_rating_that_fits_it() -> None:
    for algorithm in inventory.ALGORITHMS:
        assert algorithm.quantum in inventory.QUANTUM_LABELS, algorithm.ref
        if algorithm.quantum == inventory.VULNERABLE:
            # Shor's algorithm breaks it: NIST category 0.
            assert algorithm.primitive in {"signature", "key-agree", "pke"}, algorithm.ref
            assert algorithm.nist_category == 0, algorithm.ref
        if algorithm.quantum == inventory.HYBRID:
            assert algorithm.primitive == "kem", algorithm.ref


def test_every_file_the_inventory_names_exists() -> None:
    for use in inventory.USES:
        for location in use.locations:
            repository, _, path = location.rpartition(":")
            if repository:
                assert repository in inventory.REPOSITORY_URLS, location
                # The plugin repositories may sit beside this one locally or under
                # _<name> in CI; when one is checked out, the path must exist there.
                for root in (REPO_ROOT.parent / repository, REPO_ROOT / f"_{repository}"):
                    if root.is_dir():
                        assert (root / path).is_file(), location
                # Either way the module ships in the plugin's wheel, which uv
                # installs from PyPI: what follows `src/` is its path in there.
                if "/src/" in path:
                    module_path = path.split("/src/", 1)[1]
                    spec = importlib.util.find_spec(module_path.split("/", 1)[0])
                    if spec is not None and spec.submodule_search_locations:
                        package_root = Path(next(iter(spec.submodule_search_locations))).parent
                        assert (package_root / module_path).is_file(), location
            else:
                assert (REPO_ROOT / path).is_file(), location


def _image_tag(compose_file: str, image: str) -> str:
    text = (COMPOSE / compose_file).read_text(encoding="utf-8")
    # One version, however many services run the image.
    [tag] = set(re.findall(rf"image: {re.escape(image)}:(\S+)", text))
    return tag


def _locked(package: str) -> str:
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    [version] = [entry["version"] for entry in lock["package"] if entry["name"] == package]
    return version


def _named_versions(product: str) -> set[str]:
    pattern = re.compile(rf"\b{re.escape(product)} (\d+(?:\.\d+)*)")
    return {
        match
        for use in inventory.USES
        for text in (use.implementation, use.key, use.purpose)
        for match in pattern.findall(text)
    }


@pytest.mark.parametrize(
    ("product", "deployed"),
    [
        ("Keycloak", lambda: _image_tag("docker-compose.auth.yml", "keycloak/keycloak")),
        ("Caddy", lambda: _image_tag("docker-compose.https.yml", "caddy").removesuffix("-alpine")),
        ("OpenBao", lambda: _image_tag("docker-compose.openbao-internal.yml", "openbao/openbao")),
        ("asyncssh", lambda: _locked("asyncssh")),
        ("paramiko", lambda: _locked("paramiko")),
        ("cryptography", lambda: _locked("cryptography")),
        ("PyJWT", lambda: _locked("pyjwt")),
    ],
)
def test_the_versions_named_are_the_versions_deployed(product: str, deployed) -> None:
    """A product's defaults were checked at the version named; a bump re-checks them."""
    named = _named_versions(product)
    version = deployed()

    assert named, f"the inventory names no {product} version"
    for name in named:
        assert version == name or version.startswith(name + "."), (
            f"the inventory describes {product} {name}, but {version} is deployed: check "
            f"its defaults again and update scripts/sbom/cryptography.py"
        )
