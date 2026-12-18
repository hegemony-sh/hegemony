# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Template reference parsing utilities.

This module provides Jinja template detection and backend-tag reservation
for Hegemony template references.

**Only Jinja template syntax is supported:**

- ``{{ secret('scheme://path/key') }}`` — dynamic backends (e.g. OpenBao)
- ``{{ vars.NAME }}`` — global variables
- ``{{ env('VAR_NAME') }}`` — environment variables (platform configuration only)
- ``{{ file('filename') }}`` — Docker secrets files (platform configuration only)

Bare URI-scheme strings (``env://...``, ``file://...``, ``vault://...``) are
**not** a supported reference format and are treated as plain literals at
runtime.  The ``parse_secret_uri`` helper exists solely for the
``{{ secret() }}`` Jinja helper's internal use.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from jinja2 import TemplateSyntaxError

from .sandbox import BoundedSandboxedEnvironment

# Reserved schemes that should NOT be treated as dynamic backend tags.
# Used by backend-registration validation (settings router) to prevent
# registering backends named "http", "env", etc.
RESERVED_SCHEMES = frozenset(
    {
        "http",
        "https",
        "ftp",
        "ftps",
        "sftp",
        "ssh",
        "mailto",
        "tel",
        "data",
        "postgres",
        "postgresql",
        "mysql",
        "mongodb",
        "redis",
        "amqp",
        "amqps",
        "ldap",
        "ldaps",
        # Reserved for built-in Jinja helpers (env(), file())
        "env",
        "file",
        # Reserved — removed in favour of {{ vars.NAME }} Jinja syntax
        "var",
    }
)

# ---------------------------------------------------------------------------
# Jinja detection patterns (centralised — used by resolver and worker)
# ---------------------------------------------------------------------------

_JINJA_DELIMITERS = (("{{", "}}"), ("{%", "%}"))

# A value that does not lex but still reads as one ``{{ ... }}`` (for example
# ``{{ 'unclosed }}``): it counts as one expression, so its caller compiles it
# and reports the syntax error instead of treating it as plain text.
_JINJA_EXPRESSION_PATTERN = re.compile(r"^\{\{((?:(?!\}\}).)*)\}\}$", re.DOTALL)

# Lexes with the syntax of every Hegemony template environment. Lexing reads
# delimiters only: no names are looked up and nothing runs or renders.
_LEX_ENV = BoundedSandboxedEnvironment()

#: Token types that end a single ``{{ ... }}`` expression or sit outside one.
_NOT_INSIDE_ONE_EXPRESSION = frozenset(
    {"variable_begin", "variable_end", "block_begin", "block_end", "comment_begin", "data"}
)


def contains_jinja(value: str) -> bool:
    """Check if a string contains any Jinja template expressions.

    Returns True when *any* ``{{ }}`` or ``{% %}`` block appears in *value*,
    including one that spans line breaks. Text with a literal ``{{`` and a
    later ``}}`` therefore counts as a template even when they sit on
    different lines, just as Jinja reads it; wrap such text in
    ``{% raw %}…{% endraw %}`` to keep it literal.
    """
    if not isinstance(value, str):
        return False
    return any(True for _ in iter_jinja_blocks(value))


def iter_jinja_blocks(text: str) -> Iterator[str]:
    """Yield each ``{{ ... }}`` and ``{% ... %}`` block of ``text``, left to right.

    A block runs from its opening delimiter to the first matching closing one
    after it, line breaks included, as Jinja reads it. The scan looks at each
    character a bounded number of times, however many unclosed delimiters
    the text holds.
    """
    pos = 0
    # Next index of each opener at or after ``pos``; -1 once none is left.
    next_open = {opener: text.find(opener) for opener, _ in _JINJA_DELIMITERS}
    while True:
        candidates = [
            (index, opener, closer)
            for opener, closer in _JINJA_DELIMITERS
            if (index := next_open[opener]) >= 0
        ]
        if not candidates:
            return
        start, opener, closer = min(candidates)
        end = text.find(closer, start + 2)
        if end < 0:
            # No closer after this opener means none after any later one.
            next_open[opener] = -1
            continue
        pos = end + 2
        yield text[start:pos]
        for other, _ in _JINJA_DELIMITERS:
            if 0 <= next_open[other] < pos:
                next_open[other] = text.find(other, pos)


def jinja_expression_source(value: str) -> str | None:
    """The source inside ``value`` when the whole value is one ``{{ ... }}`` expression.

    Read with Jinja's own lexer, so a ``}}`` that closes a literal next to the
    delimiter (``{{ {'id': x}}}``) or sits in a string (``{{ '}}' }}``) does
    not end the expression early, and ``-``/``+`` whitespace control is
    allowed. The value must start with ``{{`` and end with ``}}`` (one trailing
    line break aside, which Jinja drops). Text that does not lex counts when
    it reads as one ``{{ ... }}``, so compiling the source reports the error.
    ``None`` for any other value.
    """
    if not isinstance(value, str):
        return None
    # Checked on the text itself: ``-`` whitespace control makes the lexer
    # drop the whitespace around ``{{- 1 -}}``, so its tokens alone would
    # accept `` {{- 1 }}`` as if it spanned the whole value.
    if not value.startswith("{{") or not value.removesuffix("\n").endswith("}}"):
        return None
    try:
        tokens = list(_LEX_ENV.lex(value))
    except TemplateSyntaxError:
        match = _JINJA_EXPRESSION_PATTERN.match(value)
        return match.group(1) if match else None
    if (
        len(tokens) < 2
        or tokens[0][1] != "variable_begin"
        or tokens[-1][1] != "variable_end"
        or any(token[1] in _NOT_INSIDE_ONE_EXPRESSION for token in tokens[1:-1])
    ):
        return None
    return "".join(token[2] for token in tokens[1:-1])


def is_jinja_expression(value: str) -> bool:
    """Check if the ENTIRE string is a single Jinja expression (``{{ ... }}``).

    This is stricter than :func:`contains_jinja` — the whole value must be
    wrapped in ``{{ }}``. See :func:`jinja_expression_source`.
    """
    return jinja_expression_source(value) is not None


# ---------------------------------------------------------------------------
# Dynamic secret URI parsing — used internally by {{ secret() }} helper
# ---------------------------------------------------------------------------


class SecretLookupError(ValueError):
    """A secret reference the resolver refused, or a secret or key it did not find.

    Raised by the resolver's own checks only, so its message names the
    reference, path, backend and key, never a value. A backend client's own
    error is never wrapped in it: callers that show messages can trust this
    type and report anything else by its type alone.
    """


_DYNAMIC_URI_PATTERN = re.compile(r"^([a-zA-Z][a-zA-Z0-9_]*)://(.+)$")

_TEMPLATE_DELIMITER_PATTERN = re.compile(r"\{\{|\}\}|\{%|%\}")

# Non-anchored: finds {{ secret('scheme://...') }} refs embedded anywhere in a string
# and captures the scheme. Used to detect and tier-check refs in backend configs.
_SECRET_TEMPLATE_PATTERN = re.compile(r"\{\{\s*secret\(\s*['\"]([a-zA-Z][a-zA-Z0-9_]*)://")


def find_secret_ref_schemes(value: object) -> set[str]:
    """Collect the schemes of all ``{{ secret('scheme://...') }}`` refs in ``value``.

    Recurses into dicts and lists; non-string leaves contribute nothing. Backend
    configs use this to detect dynamic-secret references (a config with an empty
    result resolves with the builtin env/file resolvers alone — "tier 0").
    """
    schemes: set[str] = set()
    if isinstance(value, str):
        schemes.update(match.group(1) for match in _SECRET_TEMPLATE_PATTERN.finditer(value))
    elif isinstance(value, dict):
        for item in value.values():
            schemes |= find_secret_ref_schemes(item)
    elif isinstance(value, list):
        for item in value:
            schemes |= find_secret_ref_schemes(item)
    return schemes


# ---------------------------------------------------------------------------
# env()/file() detection — organization content may not use them
# ---------------------------------------------------------------------------

# Quoted literals are dropped first, so text such as "a file (x)" inside a
# string never counts as a call.
_QUOTED_LITERAL_PATTERN = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"")
# A bare call: not an attribute (``obj.file(``) and not part of a longer name.
_ENV_FILE_CALL_PATTERN = re.compile(r"(?<![\w.])(?:env|file)\s*\(")

ENV_AND_FILE_SAVE_ERROR = (
    "env() and file() are only available in platform configuration (secret backend "
    "and inventory provider settings), but they are used in {fields}. Store the value as a "
    "secret and use {{{{ secret('backend://path/key') }}}}."
)


def uses_env_or_file(text: str) -> bool:
    """Return whether ``text`` calls ``env()`` or ``file()`` inside a Jinja block."""
    if not isinstance(text, str) or ("{{" not in text and "{%" not in text):
        return False
    return any(
        _ENV_FILE_CALL_PATTERN.search(_QUOTED_LITERAL_PATTERN.sub("''", block))
        for block in iter_jinja_blocks(text)
    )


def find_env_file_refs(value: object, path: str = "$") -> list[str]:
    """Return the locations in ``value`` whose strings call ``env()`` or ``file()``.

    Recurses into dicts and lists and reports dotted paths (``$.a.b[0]``).
    Used by save-time checks to give a clear error; names built dynamically
    are left to the runtime guard in :class:`TemplateResolver`.
    """
    if isinstance(value, str):
        return [path] if uses_env_or_file(value) else []
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            found.extend(find_env_file_refs(item, f"{path}.{key}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(find_env_file_refs(item, f"{path}[{index}]"))
    return found


def env_file_refs_error(paths: list[str]) -> str:
    """Build the save-time error for the ``paths`` :func:`find_env_file_refs` returned."""
    shown = ", ".join(f"'{p}'" for p in paths[:5])
    if len(paths) > 5:
        shown += f" and {len(paths) - 5} more"
    return ENV_AND_FILE_SAVE_ERROR.format(fields=shown)


def parse_secret_uri(value: str) -> tuple[str, str, str]:
    """Parse a ``scheme://path/key`` string into (backend_tag, path, key).

    This is used **only** by the ``{{ secret('...') }}`` Jinja helper to
    interpret the URI passed by the user inside the template expression.

    Args:
        value: URI string, e.g. ``"vault://orgs/default/secrets/db/password"``

    Returns:
        Tuple of (backend_tag, path, key).

    Raises:
        SecretLookupError: If the URI format is invalid or uses a reserved scheme.
    """
    if not isinstance(value, str):
        raise SecretLookupError(f"Reference must be a string, got {type(value).__name__}")

    # A reference is rendered once, where it is written; template syntax that
    # reaches here sits inside its text (``secret('…/{{ inputs.x }}/key')``)
    # and is never rendered. Say so rather than look the text up as a path.
    if _TEMPLATE_DELIMITER_PATTERN.search(value):
        raise SecretLookupError(
            "Invalid secret reference: template syntax inside a reference is not rendered. "
            "Build the path in the expression instead, e.g. "
            "secret('vault://orgs/acme/secrets/' ~ inputs.name ~ '/key')"
        )

    match = _DYNAMIC_URI_PATTERN.match(value)
    if not match:
        raise SecretLookupError(
            f"Invalid secret reference: '{value}'. "
            "Expected 'backend://path/key' (e.g. 'vault://orgs/default/secrets/db/password')"
        )

    backend_tag = match.group(1)
    full_path = match.group(2)

    if backend_tag.lower() in RESERVED_SCHEMES:
        raise SecretLookupError(f"Reserved scheme '{backend_tag}' cannot be used with secret().")

    if "/" not in full_path:
        raise SecretLookupError(
            f"Reference must include both path and key: '{value}'. Expected 'backend://path/key'"
        )

    path, key = full_path.rsplit("/", 1)
    if not path or not key:
        raise SecretLookupError(f"Reference must have non-empty path and key: '{value}'")

    return backend_tag, path, key
