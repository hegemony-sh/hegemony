#!/bin/bash -eu
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Builds every fuzz/*_fuzzer.py into $OUT as a standalone PyInstaller
# executable plus the wrapper ClusterFuzzLite runs, with its seed corpus and
# libFuzzer options. The platform's dependencies are the ones uv.lock pins
# (with their hashes), the same set the API and worker images install; the
# image's own Atheris is kept, as it is built for this toolchain.

pip3 install --no-cache-dir uv
uv export --frozen --all-extras --no-dev --no-emit-project \
  --no-emit-package hegemony-registry --format requirements-txt -o /tmp/requirements.txt
pip3 install --no-cache-dir --require-hashes --no-deps -r /tmp/requirements.txt
# The registry extension lives in this repository (extensions/registry).
pip3 install --no-cache-dir --no-deps ./extensions/registry

python3 fuzz/seed_corpus.py build/fuzz-corpus

for fuzzer in fuzz/*_fuzzer.py; do
  name=$(basename -s .py "$fuzzer")
  package="$name.pkg"
  (cd "build/fuzz-corpus/$name" && zip -q -r "$OUT/${name}_seed_corpus.zip" .)
  printf '[libfuzzer]\nmax_len = 16384\ntimeout = 10\nrss_limit_mb = 2048\n' > "$OUT/$name.options"
  mkdir -p /tmp/fuzz-build
  # --paths: the harnesses import the platform (apps, packages) from the
  # checkout and seed_corpus from fuzz/.
  pyinstaller --specpath /tmp/fuzz-build --workpath "/tmp/fuzz-build/$name" --distpath "$OUT" \
    --paths . --paths fuzz --onefile --name "$package" "$fuzzer"
  # Pure-Python targets: no sanitizer library to preload.
  cat > "$OUT/$name" <<WRAPPER
#!/bin/sh
# LLVMFuzzerTestOneInput for fuzzer detection.
this_dir=\$(dirname "\$0")
"\$this_dir/$package" "\$@"
WRAPPER
  chmod +x "$OUT/$name"
done
