# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Step-scoped registry of resolved secret values, for output redaction.

Every secret the platform resolves while a step executes — device, enable,
and bastion credentials, plus ``secret()``/``file()`` template resolutions —
is registered here. The step's progress-event emitter and evidence-artifact
persistence redact registered values from everything they write, so a
credential echoed by a device (config transcripts, debug output) never
reaches the run-events stream, Temporal heartbeats, or artifacts in clear.

Scope is deliberate: only *platform-resolved* secrets are covered. A literal
an operator types straight into a command list is indistinguishable from
ordinary text — we redact used secrets; we cannot guarantee more.

The registry rides a contextvar bound around each step activity, so
concurrent steps keep separate sets and everything executing in the step's
context (including ``asyncio.to_thread`` offloads, and calls offloaded to the
worker loop's default executor, see :class:`StepContextExecutor`) registers
into the right one. Consumers that must work from other threads capture the
live set object at bind time instead of reading the contextvar.
"""

from __future__ import annotations

import contextvars
import json
import logging
from collections.abc import Callable, Collection
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, ParamSpec, TypeVar

logger = logging.getLogger(__name__)

_P = ParamSpec("_P")
_T = TypeVar("_T")

#: Shortest device, enable or bastion credential the worker logs in with.
#: Every connection path refuses a shorter resolved value before it reaches
#: the secret registry or an output sink (see
#: :func:`require_credential_length`), so no connection credential falls
#: below the redaction floor.
CREDENTIAL_MIN_CHARS = 4

#: Redaction floor: values shorter than this are never redacted — substring-
#: replacing 1-3 char values corrupts ordinary output (every "a", every port
#: "22") beyond the secrecy such a value affords. Equal to
#: :data:`CREDENTIAL_MIN_CHARS`, so the floor only ever drops short
#: ``secret()``/``file()`` values, never a connection credential. The output
#: sink re-exports it.
REDACT_MIN_CHARS = CREDENTIAL_MIN_CHARS

#: Replacement marker for redacted values.
REDACTED = "[redacted]"

#: Floor for one line of a multi-line secret, registered on its own (see
#: :func:`register_step_secrets`). Higher than :data:`REDACT_MIN_CHARS`: the
#: short lines of a JSON or YAML secret (``{``, ``},``, ``key: x``) carry
#: little of it and would mask the same lines in ordinary output.
REDACT_LINE_MIN_CHARS = 8

_step_secrets: contextvars.ContextVar[set[str] | None] = contextvars.ContextVar(
    "hegemony_step_secret_values", default=None
)


def bind_step_secrets() -> contextvars.Token:
    """Start a fresh secret set for the executing step; returns the reset token."""
    return _step_secrets.set(set())


def reset_step_secrets(token: contextvars.Token) -> None:
    """Drop the step's secret set (use in the activity's ``finally``)."""
    _step_secrets.reset(token)


def current_step_secrets() -> set[str] | None:
    """The live secret set for the executing step — the shared object, not a copy.

    Consumers that emit from outside the step's context (closures created in
    the activity, bare executor threads) hold on to this object; values
    registered later in the step are visible through it.
    """
    return _step_secrets.get()


def register_step_secrets(*values: str | None) -> None:
    """Record resolved secret values for redaction; never raises.

    No-op outside a bound step (e.g. worker startup resolutions). Values
    below the redaction floor are dropped with a warning — they would shred
    ordinary output if substring-replaced.

    A value that spans lines (a PEM key, a JSON credentials file) is also
    registered line by line, each line stripped of surrounding whitespace,
    from :data:`REDACT_LINE_MIN_CHARS` up. Output does not always hold such a
    value whole: a step may cut long output at a line end, a device may echo
    it with other line endings or indentation, a log may quote one line. The
    whole value still goes first, as redaction replaces the longest first.
    """
    registry = _step_secrets.get()
    if registry is None:
        return
    for value in values:
        if not value:
            continue
        if len(value) < REDACT_MIN_CHARS:
            logger.warning(
                "secret registry: a resolved secret shorter than %d chars will not "
                "be redacted from step output; use longer credentials",
                REDACT_MIN_CHARS,
            )
            continue
        registry.add(value)
        registry.update(secret_lines(value))


def require_credential_length(subject: str, credentials: dict[str, str | None]) -> None:
    """Refuse a resolved credential shorter than :data:`CREDENTIAL_MIN_CHARS`.

    ``credentials`` maps the inventory field a value came from (such as
    ``access_config.ssh.password_ref``) to its resolved value; an empty or
    ``None`` value is an unset one and passes. ``subject`` names the device
    or jump host. The error names the subject and the fields, never a value
    or its length, so it is safe to log and show.

    Raises:
        ValueError: a set value is shorter than the minimum.
    """
    short = [
        field for field, value in credentials.items() if value and len(value) < CREDENTIAL_MIN_CHARS
    ]
    if short:
        raise ValueError(
            f"{subject}: {', '.join(short)} resolves to a credential shorter than "
            f"{CREDENTIAL_MIN_CHARS} characters; device, enable and jump-host "
            f"credentials must be at least {CREDENTIAL_MIN_CHARS} characters long"
        )


def secret_lines(value: str) -> set[str]:
    """The lines of a multi-line ``value`` long enough to mask on their own."""
    if "\n" not in value and "\r" not in value:
        return set()
    return {
        line
        for line in (raw.strip() for raw in value.splitlines())
        if len(line) >= REDACT_LINE_MIN_CHARS
    }


def install_resolver_observer() -> None:
    """Feed every ``secret()``/``file()`` template resolution into the registry.

    Idempotent; called at worker import time. The core template package stays
    framework-free — it exposes a plain observer callable the embedding
    application installs.
    """
    from packages.core.templates import set_secret_observer

    set_secret_observer(register_step_secrets)


def install_log_redaction() -> None:
    """Mask the executing step's secret values in every record the worker logs.

    Libraries log what they send to a device: scrapli and asyncssh write each
    command at INFO, so a configuration line carrying a resolved secret would
    reach the worker's log in clear. The worker's own lines and exception
    text are covered too. A record's arguments are masked before they are
    formatted, and the formatted text is masked again in the escaped forms
    repr() and JSON give a value (scrapli logs ``write: %r``). As for step
    output, only platform-resolved values are masked. Idempotent; called at
    worker import time.
    """
    from packages.core.logging_setup import set_log_redactor

    set_log_redactor(_redact_log_value)


class StepContextExecutor(ThreadPoolExecutor):
    """A thread pool that runs each call in the context it was submitted from.

    asyncio's default executor runs a call with no context variables, so a
    library that offloads blocking I/O with ``loop.run_in_executor(None, ...)``
    (netmiko's transport does) logs from a thread where no step is bound:
    what it logs reaches the worker's log unmasked and without run and step
    ids. As the worker loop's default executor, this pool runs the call in a
    copy of the submitting task's context, as ``asyncio.to_thread`` does.
    """

    def submit(self, fn: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs) -> Future[_T]:
        """Schedule ``fn(*args, **kwargs)`` in a copy of the caller's context."""
        context = contextvars.copy_context()

        def call() -> _T:
            return context.run(fn, *args, **kwargs)

        return super().submit(call)


def quoted_forms(value: str) -> set[str]:
    """``value`` as a message may quote it: as is, and escaped by repr() or JSON."""
    return {
        value,
        repr(value)[1:-1],
        repr(value.encode())[2:-1],
        json.dumps(value)[1:-1],
        json.dumps(value, ensure_ascii=False)[1:-1],
    }


def _redact_log_value(value: Any) -> Any:
    # Logging runs in the caller's context, so this is the step that logged;
    # outside a step there is nothing to mask.
    secrets = _step_secrets.get()
    if not secrets:
        return value
    forms = {form for secret in secrets for form in quoted_forms(secret)}
    return _redact_log_shaped(value, secrets, forms)


def _redact_log_shaped(value: Any, secrets: Collection[str], forms: Collection[str]) -> Any:
    """Mask ``forms`` in a log value's text, keeping its shape; bytes by ``secrets``.

    Only plain tuples, lists and dicts are entered: a subclass (a named tuple,
    an ordered dict) formats differently once rebuilt, and its formatted text
    is masked with the rest of the message anyway.
    """
    if isinstance(value, str):
        return redact_text(value, forms)
    if isinstance(value, bytes):
        for secret in sorted(secrets, key=lambda item: -len(item)):
            value = value.replace(secret.encode(), REDACTED.encode())
        return value
    if type(value) in (tuple, list):
        return type(value)(_redact_log_shaped(item, secrets, forms) for item in value)
    if type(value) is dict:
        return {
            _redact_log_shaped(key, secrets, forms): _redact_log_shaped(item, secrets, forms)
            for key, item in value.items()
        }
    return value


def redact_text(text: str, secrets: Collection[str]) -> str:
    """Replace every registered secret in ``text``, longest-first."""
    if not text or not secrets:
        return text
    for secret in sorted(secrets, key=lambda value: -len(value)):
        text = text.replace(secret, REDACTED)
    return text


def redact_json(value: Any, secrets: Collection[str]) -> Any:
    """Recursively redact registered secrets in a JSON-shaped structure."""
    if not secrets:
        return value
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, dict):
        # Keys too: a tool can key a map by a value it was given (a
        # Terraform output keyed by a variable, a report keyed by token).
        # Two keys that redact to the same text merge, the later value
        # winning: losing an entry beats showing the secret.
        return {
            (redact_text(key, secrets) if isinstance(key, str) else key): redact_json(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_json(item, secrets) for item in value]
    return value


def secret_paths(value: Any, secrets: Collection[str], path: str) -> list[str]:
    """Name where :func:`redact_json` would change ``value``, never the values.

    Returns paths such as ``output.results[0].stdout`` for every string (or
    string key) under ``path`` that contains a registered secret. A key that
    is itself secret appears redacted in the path, so the paths are safe to
    log and show.
    """
    if not secrets:
        return []
    if isinstance(value, str):
        return [path] if any(secret in value for secret in secrets) else []
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            name = redact_text(key, secrets) if isinstance(key, str) else str(key)
            if isinstance(key, str) and name != key:
                found.append(f"{path}.{name}")
            found.extend(secret_paths(item, secrets, f"{path}.{name}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(secret_paths(item, secrets, f"{path}[{index}]"))
    return found


def redact_artifact(artifact: dict[str, Any], secrets: Collection[str]) -> dict[str, Any]:
    """Redact registered secrets from an evidence artifact before persistence.

    Covers the display name, ``content_text``, and a recursive walk of
    ``content_json`` — the fields that carry session output.
    """
    if not secrets:
        return artifact
    redacted = dict(artifact)
    if isinstance(redacted.get("name"), str):
        redacted["name"] = redact_text(redacted["name"], secrets)
    if isinstance(redacted.get("content_text"), str):
        redacted["content_text"] = redact_text(redacted["content_text"], secrets)
    if redacted.get("content_json") is not None:
        redacted["content_json"] = redact_json(redacted["content_json"], secrets)
    return redacted
