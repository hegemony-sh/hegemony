# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Custom Jinja2 filters (Ansible-inspired).

Built-in Jinja2 already provides: int, float, lower, upper, trim,
default (d), string, list, abs, round, etc.

These add config-oriented helpers missing from the standard set.

.. note:: Regex engine
   ``regex_replace`` and ``regex_search`` run the pattern with RE2
   (``google-re2``), whose matching time grows linearly with the input. RE2
   reads Python's ``re`` syntax except backreferences in the pattern (``\\1``)
   and lookaround (``(?=``, ``(?!``, ``(?<=``, ``(?<!``); a pattern that uses
   them is refused. A pattern longer than :data:`REGEX_MAX_PATTERN_LENGTH`, a
   value longer than :data:`REGEX_MAX_SUBJECT_LENGTH` characters and a
   ``regex_replace`` result longer than the template size limit are refused
   too. Each refusal is a ``ValueError``, so the template fails like any other
   filter error.
"""

from __future__ import annotations

import re
import shlex
from typing import Any

import re2

from .sandbox import MAX_TEMPLATE_VALUE_LENGTH

#: Longest pattern the regex filters accept.
REGEX_MAX_PATTERN_LENGTH = 2048
#: Longest value (as a string) the regex filters accept.
REGEX_MAX_SUBJECT_LENGTH = 1024 * 1024

_RE2_OPTIONS = re2.Options()
_RE2_OPTIONS.log_errors = False  # a refused pattern is reported to the caller

# A backslash escape in a regex_replace replacement: a group reference
# (``\1``, ``\g<name>``) or an escaped character.
_REPLACEMENT_ESCAPE = re.compile(r"\\(?:g<([^>]*)>|(\d{1,2})|.)", re.DOTALL)

_BOOL_TRUTHY = frozenset({"true", "yes", "1", "on"})
_BOOL_FALSY = frozenset({"false", "no", "0", "off", ""})


def compile_linear_regex(pattern: str) -> Any:
    """Compile ``pattern`` with RE2, raising ``ValueError`` for syntax RE2 lacks.

    Shared by the template filters and the flow interface's regex rules.
    """
    try:
        return re2.compile(pattern, _RE2_OPTIONS)
    except re2.error as exc:
        reason = exc.args[0].decode() if exc.args and isinstance(exc.args[0], bytes) else exc
        raise ValueError(f"unsupported or invalid pattern: {reason}") from exc


def _filter_bool(value: Any) -> bool:
    """Convert a value to a Python bool (Ansible-compatible).

    Truthy: ``true``, ``yes``, ``1``, ``on`` (case-insensitive).
    Falsy:  ``false``, ``no``, ``0``, ``off``, ``""`` (case-insensitive).

    Returns:
        Python bool — Jinja2 stringifies as ``True`` / ``False``.

    Raises:
        ValueError: If the value cannot be interpreted as boolean.
    """
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in _BOOL_TRUTHY:
        return True
    if s in _BOOL_FALSY:
        return False
    raise ValueError(f"Cannot convert {value!r} to bool")


def _filter_ternary(value: Any, true_val: str, false_val: str, none_val: str | None = None) -> str:
    """Return one of two (or three) values based on truthiness.

    Usage: ``{{ some_flag | ternary("enabled", "disabled") }}``
    """
    if value is None and none_val is not None:
        return none_val
    return true_val if value else false_val


def _compile_bounded(name: str, value: Any, pattern: str) -> tuple[Any, str]:
    pattern = str(pattern)
    subject = str(value)
    if len(pattern) > REGEX_MAX_PATTERN_LENGTH:
        raise ValueError(
            f"{name}: the pattern is longer than {REGEX_MAX_PATTERN_LENGTH} characters"
        )
    if len(subject) > REGEX_MAX_SUBJECT_LENGTH:
        raise ValueError(f"{name}: the value is longer than {REGEX_MAX_SUBJECT_LENGTH} characters")
    try:
        return compile_linear_regex(pattern), subject
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from exc


def _replacement_groups(compiled: Any, template: str) -> list[int]:
    """The group numbers ``template`` refers to, once per reference.

    Escapes that are not group references are skipped; a reference to a group
    the pattern lacks is left for ``expand`` to refuse.
    """
    groups: list[int] = []
    for escape in _REPLACEMENT_ESCAPE.finditer(template):
        name, digits = escape.groups()
        if name is not None:
            group = int(name) if name.isdigit() else compiled.groupindex.get(name)
        elif digits is not None:
            group = int(digits)
        else:
            continue
        if isinstance(group, int) and 0 <= group <= compiled.groups:
            groups.append(group)
    return groups


def _filter_regex_replace(value: str, pattern: str, replacement: str) -> str:
    r"""Regex-based string replacement.

    Usage: ``{{ value | regex_replace("^foo", "bar") }}``
    """
    compiled, subject = _compile_bounded("regex_replace", value, pattern)
    template = str(replacement)
    groups = _replacement_groups(compiled, template)
    # Expanding each match here keeps a running total, so a replacement that
    # would grow past the size limit stops before the result is built. Each
    # expansion is sized first from the replacement's length and the groups
    # it refers to, so a single expansion is never built over the limit.
    budget = MAX_TEMPLATE_VALUE_LENGTH - len(subject)

    def expand(match: Any) -> str:
        nonlocal budget
        span = match.end() - match.start()
        estimate = len(template) + sum(
            max(match.end(group) - match.start(group), 0) for group in groups
        )
        if estimate - span > budget:
            raise ValueError(
                f"regex_replace: the result is longer than {MAX_TEMPLATE_VALUE_LENGTH} characters"
            )
        text = match.expand(template)
        budget -= len(text) - (match.end() - match.start())
        if budget < 0:
            raise ValueError(
                f"regex_replace: the result is longer than {MAX_TEMPLATE_VALUE_LENGTH} characters"
            )
        return text

    return compiled.sub(expand, subject)


def _filter_regex_search(value: str, pattern: str) -> str:
    """Return the first regex match (or empty string).

    Usage: ``{{ value | regex_search("\\d+") }}``
    """
    compiled, subject = _compile_bounded("regex_search", value, pattern)
    m = compiled.search(subject)
    return m.group(0) if m else ""


def _filter_mandatory(value: Any, msg: str = "value is required") -> Any:
    """Fail the render if the value is undefined or empty.

    Usage: ``{{ some_var | mandatory("some_var must be set") }}``
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError(msg)
    return value


def _filter_quote(value: Any) -> str:
    """Quote a value as one literal word for a POSIX shell command line.

    Usage: ``systemctl restart {{ inputs.service | quote }}``. An input of
    ``nginx; rm -rf ~`` then reaches the shell as the single argument
    ``'nginx; rm -rf ~'`` instead of a second command. ``None`` becomes the
    empty word ``''``. Same name and behavior as Ansible's ``quote`` filter,
    except that a value with a line break is refused: step commands are split
    into lines after rendering, which would cut the quoted word in two and run
    its second half as a command of its own.
    """
    text = "" if value is None else str(value)
    if "\n" in text or "\r" in text:
        raise ValueError(
            "quote: the value contains a line break, which would split the command "
            "line; pass it as an environment variable instead"
        )
    # Each ' becomes '"'"' and the word is wrapped in '': bounded before it is
    # built, since chained quotes grow the text about threefold each (and Jinja
    # folds a chain over a constant while it compiles the template).
    if len(text) + 2 + 4 * text.count("'") > MAX_TEMPLATE_VALUE_LENGTH:
        raise ValueError(f"quote: the result is longer than {MAX_TEMPLATE_VALUE_LENGTH} characters")
    return shlex.quote(text)


CUSTOM_FILTERS: dict[str, Any] = {
    "bool": _filter_bool,
    "quote": _filter_quote,
    "ternary": _filter_ternary,
    "regex_replace": _filter_regex_replace,
    "regex_search": _filter_regex_search,
    "mandatory": _filter_mandatory,
}
