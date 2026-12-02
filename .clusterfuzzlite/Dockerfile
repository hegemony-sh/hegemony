# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# The ClusterFuzzLite build image: OSS-Fuzz's Python builder, which carries
# Atheris and PyInstaller. Pinned by digest, the same one the plugin
# repositories use; Renovate proposes the new digest when the tag moves.
# Scheduled fuzzing runs from .github/workflows/fuzz_nightly.yml without it;
# this is for ClusterFuzzLite and OSS-Fuzz style builds of the same harnesses
# (docs/development/fuzzing.md).

FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:21f6fab17ace4dc76e1c56de91ee95d3d03da021df94b41056ba036f6c6f55e9

COPY . $SRC/hegemony
WORKDIR $SRC/hegemony
COPY .clusterfuzzlite/build.sh $SRC/
