#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fuzz bundle path checks: :mod:`apps.api.services.sync._shared.path_safety`.

Input: a relative path named by a Git repository or an import bundle (an
attached file, a flow directory, a sync base path). Whoever can push to a
synced repository or upload a bundle writes it, and the API joins it to a
checkout or a work directory before reading or writing there.

Oracle:

* :func:`normalize_relative_path` raises only :class:`UnsafePathError`, and
  what it returns is non-empty, has no ``..``, ``.`` or empty segment, no
  leading ``/``, no backslash and no NUL.
* :func:`safe_join` raises only :class:`UnsafePathError` (or ``OSError`` for
  a name the file system refuses), and the path it returns lies inside the
  root.
"""

import atexit
import shutil
import sys
import tempfile
from pathlib import Path

import atheris

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

with atheris.instrument_imports(include=["apps.api.services.sync._shared.path_safety"]):
    from apps.api.services.sync._shared.errors import UnsafePathError
    from apps.api.services.sync._shared.path_safety import normalize_relative_path, safe_join

# A checkout with a nested directory and a file, and no symlinks.
ROOT = Path(tempfile.mkdtemp(prefix="hegemony-fuzz-paths-")).resolve()
atexit.register(shutil.rmtree, ROOT, ignore_errors=True)
(ROOT / "flows" / "edge").mkdir(parents=True)
(ROOT / "flows" / "edge" / "flow.yaml").write_text("name: edge\n")


@atheris.instrument_func
def test_one_input(data: bytes) -> None:
    """Run one input against the oracle in the module docstring."""
    path = data.decode("utf-8", errors="replace")
    try:
        normalized = normalize_relative_path(path)
    except UnsafePathError:
        return
    assert normalized, "normalized to an empty path"
    assert not normalized.startswith("/"), f"{normalized!r} is absolute"
    assert "\\" not in normalized, f"{normalized!r} has a backslash"
    assert "\x00" not in normalized, f"{normalized!r} has a NUL"
    segments = normalized.split("/")
    assert all(s not in ("", ".", "..") for s in segments), f"{normalized!r} has a bad segment"
    try:
        joined = safe_join(ROOT, path)
    except (UnsafePathError, OSError):
        return
    assert joined.is_relative_to(ROOT), f"{path!r} escaped the root as {joined}"


if __name__ == "__main__":
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
