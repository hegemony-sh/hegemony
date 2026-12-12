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

FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:cf91ac02d2834df5c3d83f6bd90df052603a8bdbb3520702851eecad26d0c7b5

COPY . $SRC/hegemony
WORKDIR $SRC/hegemony
COPY .clusterfuzzlite/build.sh $SRC/
