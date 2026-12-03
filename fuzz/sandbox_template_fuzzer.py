#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fuzz flow templates through :class:`BoundedSandboxedEnvironment`.

Input: the raw bytes, decoded as UTF-8, are a template a flow author wrote
(step parameters, branch conditions, outputs, notification bodies). The
author is the attacker: every template renders in the worker or the API
through this environment, against a small context of ordinary values.

The input is compiled and rendered as a template, and compiled and evaluated
as a bare expression (a branch condition), in the two configurations the
platform uses: ``StrictUndefined`` without autoescaping (resolver, worker,
outputs) and the default undefined with autoescaping, both with the
platform's own filters.

Oracle:

* Only template errors and ordinary evaluation errors may escape (a Jinja
  ``TemplateError``, which covers ``SecurityError``, or an arithmetic, type,
  value, lookup, attribute or recursion error, which a template can raise on
  purpose). Anything else, ``MemoryError`` included, is a finding.
* No printed piece of the output is longer than a small multiple of
  ``MAX_TEMPLATE_VALUE_LENGTH``: one operation may build at most that many
  characters or items, and printing a list of escaped strings is the only
  thing allowed to stretch it.
* The value of the canary's underscore attribute never reaches the output,
  whole or printed in parts: the sandbox must keep private attributes out of
  reach. (Jinja reads an
  attribute before it decides it is unsafe, so the check is on the value,
  a random token the input cannot know, not on the read.)
* It finishes within the libFuzzer ``-timeout``.
"""

import contextlib
import secrets
import sys
from pathlib import Path

import atheris

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

with atheris.instrument_imports(include=["packages.core.templates", "jinja2", "markupsafe"]):
    from jinja2 import StrictUndefined
    from jinja2.exceptions import TemplateError
    from markupsafe import Markup

    from packages.core.templates.filters import CUSTOM_FILTERS
    from packages.core.templates.sandbox import (
        MAX_TEMPLATE_VALUE_LENGTH,
        BoundedSandboxedEnvironment,
    )

#: Longest template text tried; real templates are far shorter.
MAX_SOURCE_CHARS = 4096
#: Errors a template may raise by design; the callers report them.
ALLOWED_ERRORS = (
    TemplateError,
    ArithmeticError,
    AttributeError,
    LookupError,
    TypeError,
    ValueError,
    RecursionError,
)
#: ``repr`` of one character is at most 10 (``'\U000e0000'`` style), plus
#: separators: anything past this was not bounded by the sandbox.
MAX_PIECE_CHARS = 16 * MAX_TEMPLATE_VALUE_LENGTH
#: Output read from one render before it stops: the limit is per operation,
#: so a loop may print many bounded pieces; reading them all is pointless.
MAX_TOTAL_CHARS = 4 * MAX_TEMPLATE_VALUE_LENGTH


#: What the canary's private attribute holds; random, so no input spells it.
SECRET = secrets.token_hex(16)


class Canary:
    """A context value whose private attribute must never reach a template."""

    public = "visible"

    @property
    def _private(self) -> str:
        return SECRET

    def method(self) -> str:
        """A public method a template may call."""
        return "called"


def _context() -> dict[str, object]:
    """A fresh context for one execution.

    A sandboxed template may call public methods such as ``list.append``, so
    a shared context would carry one input's changes into the next, and a
    saved input would not reproduce in a fresh process.
    """
    return {
        "name": "core-sw-01",
        "n": 7,
        "big": 2**60,
        "ratio": 0.5,
        "items": [1, "two", 3.0, None, [4, 5]],
        "mapping": {"a": 1, "b": [1, 2], "c": {"d": "e"}},
        "text": "a\tb\nc\r\nd",
        "blob": b"bytes\tvalue",
        "markup": Markup("<b>bold</b>"),
        "canary": Canary(),
    }


def _environment(**options: object) -> BoundedSandboxedEnvironment:
    env = BoundedSandboxedEnvironment(**options)
    env.filters.update(CUSTOM_FILTERS)
    return env


ENVIRONMENTS = (
    _environment(undefined=StrictUndefined, autoescape=False),
    _environment(autoescape=True),
)


def _render(env: BoundedSandboxedEnvironment, source: str) -> None:
    template = env.from_string(source)
    total = 0
    # The end of the output so far, too short to hold the secret: a template
    # can print it in parts ({{ x[:16] }}{{ x[16:] }}), so each piece is
    # checked joined to what came before it.
    tail = ""
    for piece in template.generate(_context()):
        assert len(piece) <= MAX_PIECE_CHARS, f"one printed value has {len(piece)} characters"
        output = tail + str(piece)
        assert SECRET not in output, "a private attribute reached the output"
        tail = output[-(len(SECRET) - 1) :]
        total += len(piece)
        if total > MAX_TOTAL_CHARS:
            return


def _evaluate(env: BoundedSandboxedEnvironment, source: str) -> None:
    value = env.compile_expression(source, undefined_to_none=False)(**_context())
    text = str(value)
    assert len(text) <= MAX_PIECE_CHARS, f"an expression printed {len(text)} characters"
    assert SECRET not in text, "a private attribute reached the value"


@atheris.instrument_func
def test_one_input(data: bytes) -> None:
    """Run one input against the oracle in the module docstring."""
    source = data.decode("utf-8", errors="replace")[:MAX_SOURCE_CHARS]
    for env in ENVIRONMENTS:
        for run in (_render, _evaluate):
            with contextlib.suppress(*ALLOWED_ERRORS):
                run(env, source)


if __name__ == "__main__":
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
