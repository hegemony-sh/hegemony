#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fuzz the ReDoS guard: :func:`apps.api.services.flow_interface.validation.is_safe_regex_pattern`.

Input: a ``regex``/``not_regex`` rule a flow author puts on a form field, as
the pattern (the first line) and a value someone types into the form (the
rest). The server matches rules with RE2, which is linear; the browser runs
them with a backtracking engine, and runs only a pattern this guard (a port
of the client's own) calls safe. Python's ``re`` backtracks like the
browser's engine, so it stands in for it here.

Oracle: a pattern the guard calls safe, and Python compiles, fully matches
the typed value and a set of values built to make a backtracking engine
work hard (each literal character of the pattern repeated, then a character
that cannot match) quickly: each match under :data:`MAX_MATCH_SECONDS`, and
the whole input within the libFuzzer ``-timeout``. A pattern the guard calls
safe must also be one RE2 accepts or refuses with ``ValueError``, as the
server compiles it.
"""

import contextlib
import os
import re
import sys
import time
from pathlib import Path

import atheris

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# The validation module reads settings on import; these never reach a server.
os.environ.setdefault("HEGEMONY_DATABASE_URL", "postgresql+asyncpg://fuzz:fuzz@localhost:1/fuzz")
os.environ.setdefault("HEGEMONY_TEMPORAL_HOST", "localhost:1")
os.environ.setdefault("HEGEMONY_AUTH_DISABLED", "true")

with atheris.instrument_imports(include=["apps.api.services.flow_interface.validation"]):
    from apps.api.services.flow_interface.validation import is_safe_regex_pattern
    from packages.core.templates.filters import compile_linear_regex

#: A safe pattern matches these subjects in microseconds; a second means the
#: engine is backtracking.
MAX_MATCH_SECONDS = 1.0
#: How long the typed value and the built values are.
SUBJECT_CHARS = 64
_META = frozenset("\\^$.|?*+()[]{}")


def _subjects(pattern: str, typed: str) -> list[str]:
    literals = list(dict.fromkeys(ch for ch in pattern if ch not in _META))
    pumps = [ch * SUBJECT_CHARS + "\x00" for ch in literals[:8]]
    if literals:
        pumps.append(("".join(literals) * SUBJECT_CHARS)[: SUBJECT_CHARS * 2] + "\x00")
    return [typed[: SUBJECT_CHARS * 4], *pumps]


@atheris.instrument_func
def test_one_input(data: bytes) -> None:
    """Run one input against the oracle in the module docstring."""
    pattern, _, typed = data.decode("utf-8", errors="replace").partition("\n")
    if not is_safe_regex_pattern(pattern):
        return
    with contextlib.suppress(ValueError):  # RE2 refusing a pattern is fine
        compile_linear_regex(pattern)
    try:
        compiled = re.compile(pattern)
    except (re.error, OverflowError, RecursionError):
        return
    for subject in _subjects(pattern, typed):
        started = time.perf_counter()
        compiled.fullmatch(subject)
        elapsed = time.perf_counter() - started
        assert elapsed < MAX_MATCH_SECONDS, (
            f"{pattern!r} took {elapsed:.2f} s on {subject!r}, yet the guard calls it safe"
        )


if __name__ == "__main__":
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
