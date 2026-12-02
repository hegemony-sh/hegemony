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
MAX_CLIENT_REGEX_STEPS = 100_000_000
_BOUNDS = re.compile(r"^\{(\d+)(,(\d*))?\}")


def _quantifier_reach(pattern: str, index: int, lengths: int) -> tuple[int, int]:
    """The choices and the most repetitions the quantifier at ``index`` allows."""
    if pattern[index] == "?":
        return 2, 1
    bounds = _BOUNDS.match(pattern[index:]) if pattern[index] == "{" else None
    if bounds is None or (bounds.group(2) is not None and not bounds.group(3)):
        return lengths, lengths  # *, +, {n,}
    if bounds.group(2) is None:
        return 1, int(bounds.group(1))  # {n}
    low, high = int(bounds.group(1)), int(bounds.group(3))
    return min(high - low + 1, lengths), min(high, lengths)


def estimate_client_regex_steps(pattern: str, subject_length: int) -> float:
    """Port of ``estimateClientRegexSteps`` in ``apps/ui/src/lib/safeRegex.ts``.

    The start positions (one for a ``^`` pattern with no alternation), times the
    choices (each quantifier's possible lengths and each group's alternatives),
    times the width one try can walk. Keep it aligned with the TypeScript.
    """
    lengths = subject_length + 1
    starts = 1 if pattern.startswith("^") and "|" not in pattern else lengths
    # Each frame: [width of the current alternative, widest closed, alternatives].
    frames: list[list[int]] = [[0, 0, 1]]
    choices = 1
    last_atom_width = 0
    escaped = in_class = after_quantifier = False
    group_opened_at = -1

    def add_atom(width: int) -> None:
        nonlocal last_atom_width, after_quantifier
        frames[-1][0] += width
        last_atom_width = width
        after_quantifier = False

    index = 0
    while index < len(pattern):
        ch = pattern[index]
        if escaped:
            escaped = False
            add_atom(1)
        elif ch == "\\":
            escaped = True
        elif in_class:
            if ch == "]":
                in_class = False
                add_atom(1)
        elif ch == "[":
            in_class = True
        elif ch == "(":
            frames.append([0, 0, 1])
            group_opened_at, after_quantifier = index, False
        elif ch == "|":
            frame = frames[-1]
            frame[1], frame[0] = max(frame[1], frame[0]), 0
            frame[2] += 1
            after_quantifier = False
        elif ch == ")" and len(frames) > 1:
            width, widest, alternatives = frames.pop()
            choices *= alternatives
            add_atom(max(widest, width))
        elif ch == "?" and group_opened_at == index - 1:
            pass  # (?: opens a group; after an escaped \( a ? is a quantifier
        elif ch == "?" and after_quantifier:
            after_quantifier = False  # a lazy marker
        elif (length := _regex_quantifier_len(pattern, index)) == 0:
            add_atom(0 if ch in "^$" else 1)
        else:
            factor, most = _quantifier_reach(pattern, index, lengths)
            choices *= max(factor, 1)
            frames[-1][0] += last_atom_width * max(most - 1, 0)
            if choices > MAX_CLIENT_REGEX_STEPS:
                return float("inf")
            index += length - 1
            after_quantifier = True
        index += 1

    width, widest, alternatives = frames[0]
    return float(starts * choices * alternatives * max(widest, width, 1))


def fits_client_regex_budget(pattern: str, subject_length: int) -> bool:
    """Port of ``fitsClientRegexBudget``: whether the browser matches at all."""
    return estimate_client_regex_steps(pattern, subject_length) <= MAX_CLIENT_REGEX_STEPS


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
