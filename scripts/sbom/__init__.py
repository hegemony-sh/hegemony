# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A bill of materials for Hegemony, derived from committed files only.

WHY THIS EXISTS. Hegemony ships five container images built from four unrelated
dependency surfaces -- ``uv.lock``, ``apps/ui/package-lock.json``, the images and
OS packages named in ``deploy/``, and three Go programs the worker image compiles
from upstream source. No existing gate sees more than one of them, and no tool in
the repository can answer "what is in the thing we published" in one place.

WHY NOT A SCANNER. ``trivy image --format cyclonedx`` produces a fine SBOM and is
the wrong tool for this job. It needs the built image, so it needs a registry, a
network and a Docker daemon; it reports what one build happened to contain rather
than what the sources say it must contain; and its output is neither reviewable
in a pull request nor reproducible from a checkout. This generator answers the
complementary question -- what the committed sources declare -- and its answer is
a file a reviewer can read and a reader can regenerate byte for byte from a bare
clone with no virtual environment, no ``node_modules`` and no network. The two
are worth having together: a scanner finds what a build added that nobody
declared, and this finds what was declared.

WHAT MAKES IT DETERMINISTIC. Every input is a committed file. Nothing reads the
clock, the environment, the network, the installed interpreter or the filesystem
order. Every collection is sorted by an explicit key before serialization, the
JSON is dumped with sorted keys, and the document's serial number is derived from
its own content rather than drawn at random. :mod:`scripts.sbom.cyclonedx`
carries the full contract, and ``tests/deploy/test_sbom.py`` proves each clause.

WHAT IT DOES NOT KNOW is as important as what it does, and is recorded rather
than guessed: PyPI licences (they are not in a lockfile), OS package versions
(the Dockerfiles do not pin them), and the contents of any image not built here.
See ``docs/development/sbom.md``.

Deliberately stdlib-only. An auditor should be able to clone the repository and
regenerate the bill of materials with nothing but Python; requiring a dependency
install would make the artefact depend on the very thing it describes.
"""
