#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fuzz the browser's ReDoS defences for form-field regex rules.

Input: a ``regex``/``not_regex`` rule a flow author puts on a form field, as
the pattern (the first line) and a value someone types into the form (the
rest). The server matches rules with RE2, which is linear. The browser runs
them with a backtracking engine, and only when two checks let it: the shape
guard, :func:`apps.api.services.flow_interface.validation.is_safe_regex_pattern`
(a port of the client's ``isSafeClientRegexPattern``), and the work budget,
:func:`fits_client_regex_budget` below (a port of the client's
``fitsClientRegexBudget`` in ``apps/ui/src/lib/safeRegex.ts``; keep the two
aligned). Python's ``re`` backtracks like the browser's engine, so it stands
in for it here, searching as the browser's ``RegExp.test`` does: unanchored,
from every start position until one matches.

Oracle: a pattern the guard calls safe, and Python compiles, searches each
subject the budget admits (the typed value, and values built to make a
backtracking engine work hard: each literal character of the pattern
repeated, then a character that cannot match) quickly: each match under
:data:`MAX_MATCH_SECONDS`, and the whole input within the libFuzzer
``-timeout``. A pattern the guard calls safe must also be one RE2 accepts or
refuses with ``ValueError``, as the server compiles it.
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
    from apps.api.services.flow_interface.validation import (
        _regex_quantifier_len,
        is_safe_regex_pattern,
    )
    from packages.core.templates.filters import compile_linear_regex

#: A safe pattern matches these subjects in microseconds; a second means the
#: engine is backtracking.
MAX_MATCH_SECONDS = 1.0
#: How long the typed value and the built values are.
SUBJECT_CHARS = 64
_META = frozenset("\\^$.|?*+()[]{}")
#: ``MAX_CLIENT_REGEX_STEPS`` in ``apps/ui/src/lib/safeRegex.ts``.
MAX_CLIENT_REGEX_STEPS = 1_000_000
_BOUNDS = re.compile(r"^\{(\d+)(,(\d*))?\}")


def _quantifier_factor(pattern: str, index: int, lengths: int) -> int:
    """How many lengths the quantifier at ``index`` lets its atom take."""
    if pattern[index] == "?":
        return 2
    bounds = _BOUNDS.match(pattern[index:]) if pattern[index] == "{" else None
    if bounds is None:
        return lengths  # *, +
    if bounds.group(2) is None:
        return 1  # {n}
    if not bounds.group(3):
        return lengths  # {n,}
    return min(int(bounds.group(3)) - int(bounds.group(1)) + 1, lengths)


def fits_client_regex_budget(pattern: str, subject_length: int) -> bool:
    """Port of ``fitsClientRegexBudget``: whether the browser matches at all.

    Each quantifier multiplies the ways to try a value (``*``, ``+``, ``{n,}``:
    the length plus one; ``?``: two; ``{n,m}``: m - n + 1), and an unanchored
    search multiplies by the start positions.
    """
    lengths = subject_length + 1
    steps = 1 if pattern.startswith("^") and "|" not in pattern else lengths
    escaped = in_class = after_quantifier = False
    group_opened_at = -1
    index = 0
    while index < len(pattern):
        ch = pattern[index]
        if escaped:
            escaped = after_quantifier = False
        elif ch == "\\":
            escaped = True
        elif in_class:
            in_class = ch != "]"
        elif ch == "[":
            in_class, after_quantifier = True, False
        elif ch == "(":
            group_opened_at, after_quantifier = index, False
        elif ch == "?" and group_opened_at == index - 1:
            pass  # (?: opens a group; after an escaped \( a ? is a quantifier
        elif (ch == "?" and after_quantifier) or (
            (length := _regex_quantifier_len(pattern, index)) == 0
        ):
            # A lazy marker after a quantifier, or no quantifier at all.
            after_quantifier = False
        else:
            steps *= max(_quantifier_factor(pattern, index, lengths), 1)
            if steps > MAX_CLIENT_REGEX_STEPS:
                return False
            index += length - 1
            after_quantifier = True
        index += 1
    return True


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
        if not fits_client_regex_budget(pattern, len(subject)):
            continue  # the browser leaves this one to the server
        started = time.perf_counter()
        compiled.search(subject)  # RegExp.test, as the browser runs it
        elapsed = time.perf_counter() - started
        assert elapsed < MAX_MATCH_SECONDS, (
            f"{pattern!r} took {elapsed:.2f} s on {subject!r}, yet the guard calls it safe"
        )


if __name__ == "__main__":
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
