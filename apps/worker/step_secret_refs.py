# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Secret fields a step handler resolves itself, with the step's own values.

Handlers keep their secret fields out of the platform's rendering
(``raw_config_keys``) and resolve each one through
``services.resolve_secret_ref`` when they need the value. Until now that
resolution saw only ``secret()`` and ``vars``, so a reference could not name
a per-run secret (``tls/certs/<the certificate this run renews>``). This
module gives it the step's values under a narrow contract:

- A reference that uses no step value resolves exactly as before.
- A reference that uses step values must be written as ``secret()`` calls
  whose argument joins quoted text, ``vars`` lookups and step values with
  ``~``, for example
  ``{{ secret('vault://orgs/acme/secrets/tls/certs/' ~ inputs.cert_name ~ '-current/key_b64') }}``.
  Statements, nested ``secret()`` calls and step values outside a
  ``secret()`` argument are refused, so the text written in the field is
  the only template that ever runs.
- Each step value must exist: its lookup and every filter's result are
  checked before the next filter runs, so a filter cannot turn a missing
  value into text that selects a different secret.
- Each step value must fit inside one path segment: letters, digits, ``.``,
  ``_`` and ``-``, starting with a letter, digit or ``_``, at most 128
  characters. A value never adds a segment and never forms ``.`` or ``..``.
  This is checked on the value after its filters.
- The backend and the namespace come from the step author's text: the text
  before the first step value must start with ``<scheme>://orgs/<run org>/``.
  Such a reference therefore reaches only the run organization's own
  secrets; the designated shared organization, and for the default
  organization the paths outside ``orgs/``, stay reachable through fixed
  references only.
- The reference is rendered once. A resolved value is data: text in it that
  looks like a template or a reference is returned as it is.

A reference written with ``{{ }}`` inside its text
(``vault://orgs/acme/secrets/{{ inputs.name }}/key``) is not supported and is
refused with the supported spelling, rather than rendered into the
reference text and handed back as if it were the secret.
"""

from __future__ import annotations

import contextvars
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from jinja2 import TemplateSyntaxError, Undefined, UndefinedError, meta, nodes
from jinja2.defaults import DEFAULT_NAMESPACE

from packages.core.templates import SecretLookupError, TemplateResolver, create_jinja_env

#: Template helpers and Jinja built-ins: every name a reference could use
#: before step values were available. A reference naming nothing else is
#: resolved exactly as it always was.
_HELPER_NAMES = frozenset({"secret", "env", "file", "vars"})
_STATIC_NAMES = _HELPER_NAMES | frozenset(DEFAULT_NAMESPACE)

#: Render-time names of the internal helpers the rewrite calls. Written
#: references cannot reach them: the check below refuses any call other than
#: ``secret()``.
_STEP_LOOKUP_HELPER = "__hegemony_step_lookup__"
_STEP_VALUE_HELPER = "__hegemony_step_value__"
_SECRET_PARTS_HELPER = "__hegemony_secret_from_parts__"

#: A step value inside a secret path: part of one segment, never a separator
#: and never a ``.``/``..`` segment of its own.
_PATH_PART_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
PATH_PART_MAX_CHARS = 128

#: Filters that turn a missing value into a fallback. A step value in a path
#: must exist (every value its filters receive is checked), so they are
#: refused there with a message that says so.
_FALLBACK_FILTERS = frozenset({"default", "d"})

#: The start of a reference's text, as written: ``scheme://``.
_REFERENCE_TEXT_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*://")

SUPPORTED_FORM = "{{ secret('vault://orgs/<org>/secrets/<folder>/' ~ inputs.name ~ '/<key>') }}"


class SecretReferenceError(ValueError):
    """A secret reference that uses step values and breaks the contract above.

    The message names the reference's parts by how they are written
    (``inputs.cert_name``), never by their values.
    """


@dataclass
class StepSecretScope:
    """The step's template names, for the secret fields its handler resolves.

    ``resolve_step_templates`` fills ``names`` with the same values the
    step's other settings rendered with (inputs, step outputs, run and loop
    variables, devices, run metadata); the activity binds the scope around
    the handler's execution.
    """

    names: dict[str, Any] = field(default_factory=dict)

    def capture(self, template_globals: Mapping[str, Any]) -> None:
        """Keep the step's own names from a rendering environment's globals."""
        self.names = {
            name: value for name, value in template_globals.items() if name not in _STATIC_NAMES
        }


_current_scope: contextvars.ContextVar[StepSecretScope | None] = contextvars.ContextVar(
    "hegemony_step_secret_scope", default=None
)


def bind_step_secret_scope(scope: StepSecretScope) -> contextvars.Token[StepSecretScope | None]:
    """Bind the executing step's scope; returns the reset token."""
    return _current_scope.set(scope)


def reset_step_secret_scope(token: contextvars.Token[StepSecretScope | None]) -> None:
    """Unbind the step's scope (use in the activity's ``finally``)."""
    _current_scope.reset(token)


def current_step_secret_scope() -> StepSecretScope | None:
    """The scope bound for the executing step, or None outside one."""
    return _current_scope.get()


_parse_env: Any = None


def uses_step_values(template: str) -> bool:
    """Whether ``template`` names anything beyond the template helpers.

    Raises:
        TemplateSyntaxError: ``template`` does not parse.
    """
    global _parse_env
    if _parse_env is None:
        # Parsing only: the same syntax as the rendering environment.
        _parse_env = create_jinja_env()
    return bool(meta.find_undeclared_variables(_parse_env.parse(template)) - _STATIC_NAMES)


# --- Checking and rewriting a reference that uses step values -------------


def _describe(node: nodes.Node) -> str:
    """How an expression is written, for messages (never its value)."""
    if isinstance(node, nodes.Name):
        return node.name
    if isinstance(node, nodes.Getattr):
        return f"{_describe(node.node)}.{node.attr}"
    if isinstance(node, nodes.Getitem) and isinstance(node.arg, nodes.Const):
        return f"{_describe(node.node)}[{node.arg.value!r}]"
    if isinstance(node, nodes.Filter) and node.node is not None:
        return f"{_describe(node.node)} | {node.name}"
    return "an expression"


def _lookup_root(node: nodes.Node) -> str | None:
    """The name a lookup chain starts from, or None when it is not one.

    A lookup is a name followed by attributes and constant subscripts
    (``inputs.cert_name``, ``targets.web[0].name``).
    """
    while isinstance(node, (nodes.Getattr, nodes.Getitem)):
        if isinstance(node, nodes.Getitem) and not isinstance(node.arg, nodes.Const):
            return None
        node = node.node
    return node.name if isinstance(node, nodes.Name) else None


def _constant_arguments(node: nodes.Filter) -> bool:
    """Whether a filter's arguments are all written constants."""
    return (
        node.dyn_args is None
        and node.dyn_kwargs is None
        and all(isinstance(arg, nodes.Const) for arg in node.args)
        and all(isinstance(kw.value, nodes.Const) for kw in node.kwargs)
    )


def _operand_kind(node: nodes.Node) -> str:
    """``"text"`` for the author's own text, ``"step"`` for a step value.

    Text is a quoted constant or a ``vars`` lookup; a step value is a lookup
    rooted at any other name, optionally through filters with constant
    arguments (``inputs.cert_name | lower``).

    Raises:
        SecretReferenceError: anything else.
    """
    if isinstance(node, nodes.Const):
        if isinstance(node.value, str) or (
            isinstance(node.value, int) and not isinstance(node.value, bool)
        ):
            return "text"
    elif isinstance(node, nodes.Filter):
        if node.name in _FALLBACK_FILTERS:
            raise SecretReferenceError(
                f"{_describe(node.node) if node.node is not None else 'a value'} cannot have a "
                f"fallback ({node.name}) in a secret path: a missing step value fails the step"
            )
        if node.node is not None and _constant_arguments(node):
            return _operand_kind(node.node)
    else:
        root = _lookup_root(node)
        if root == "vars":
            return "text"
        if root is not None and root not in _STATIC_NAMES:
            return "step"
        if root in _HELPER_NAMES:
            raise SecretReferenceError(
                f"a secret path cannot use {root}() or {root} inside another secret()"
            )
    raise SecretReferenceError(
        f"{_describe(node)} cannot build a secret path: join quoted text, vars and "
        "step values with ~"
    )


def _operands(node: nodes.Node) -> list[nodes.Node]:
    """The parts a ``secret()`` argument joins with ``~``."""
    if isinstance(node, nodes.Concat):
        return [part for child in node.nodes for part in _operands(child)]
    if isinstance(node, nodes.Add):
        raise SecretReferenceError("join the parts of a secret path with ~, not +")
    return [node]


def _call_helper(name: str, value: nodes.Expr, label: str, lineno: int) -> nodes.Call:
    """``name(value, label)``, a call to one of the internal helpers."""
    return nodes.Call(
        nodes.Name(name, "load", lineno=lineno),
        [value, nodes.Const(label, lineno=lineno)],
        [],
        None,
        None,
        lineno=lineno,
    )


def _check_filter_inputs(node: nodes.Expr, lineno: int) -> nodes.Expr:
    """Check every value a step value's filters receive for a missing value.

    Filters such as ``pprint`` or ``length`` accept an undefined value and
    return text (``Undefined``, ``0``) that the final path check would
    accept, and filters such as ``first`` or ``attr`` can return an undefined
    value from a defined one. So the lookup and each filter's result are
    checked before the next filter runs: ``inputs.b | first | lower`` becomes
    ``(__step_lookup__(__step_lookup__(inputs.b, "inputs.b") | first,
    "inputs.b | first")) | lower``. The last result is checked by
    ``__step_value__``.
    """
    if isinstance(node, nodes.Filter) and node.node is not None:
        label = _describe(node.node)
        checked = _check_filter_inputs(node.node, lineno)
        node.node = _call_helper(_STEP_LOOKUP_HELPER, checked, label, lineno)
    return node


def _rewrite_secret_call(call: nodes.Call) -> nodes.Expr:
    """Route a ``secret()`` call that uses step values through the checks.

    ``secret(a ~ inputs.b ~ c)`` becomes
    ``__secret_from_parts__(a, __step_value__(inputs.b, "inputs.b"), c)``, with
    the values a filter receives checked as well (``_check_filter_inputs``);
    a call that uses no step value is left alone.
    """
    if len(call.args) != 1 or call.kwargs or call.dyn_args or call.dyn_kwargs:
        raise SecretReferenceError("secret() takes exactly one reference")
    parts = _operands(call.args[0])
    kinds = [_operand_kind(part) for part in parts]
    if "step" not in kinds:
        return call
    args: list[nodes.Expr] = []
    for part, kind in zip(parts, kinds, strict=True):
        if kind == "step":
            label = _describe(part)
            checked = _check_filter_inputs(part, call.lineno)
            args.append(_call_helper(_STEP_VALUE_HELPER, checked, label, call.lineno))
        else:
            args.append(part)
    return nodes.Call(
        nodes.Name(_SECRET_PARTS_HELPER, "load", lineno=call.lineno),
        args,
        [],
        None,
        None,
        lineno=call.lineno,
    )


def _rewrite_output(node: nodes.Expr, *, written_reference: bool) -> nodes.Expr:
    """Check one ``{{ }}`` expression and rewrite the ``secret()`` calls in it."""
    if isinstance(node, nodes.Call):
        if isinstance(node.node, nodes.Name) and node.node.name == "secret":
            return _rewrite_secret_call(node)
    elif isinstance(node, nodes.Filter):
        if node.node is not None and _constant_arguments(node):
            node.node = _rewrite_output(node.node, written_reference=written_reference)
            return node
    elif isinstance(node, nodes.Const) or _lookup_root(node) == "vars":
        return node
    if written_reference:
        raise SecretReferenceError(
            "a secret reference cannot have {{ }} inside its text; build the path in "
            f"secret() instead: {SUPPORTED_FORM}"
        )
    raise SecretReferenceError(
        f"{_describe(node)} is used outside secret(): a step value can only be part of "
        f"a secret path, as in {SUPPORTED_FORM}"
    )


def check_and_rewrite(env: Any, template: str) -> nodes.Template:
    """Parse a reference that uses step values, check it and rewrite it.

    Raises:
        SecretReferenceError: the reference breaks the contract in the
            module docstring.
        TemplateSyntaxError: the reference does not parse.
    """
    tree = env.parse(template)
    written_reference = any(
        isinstance(child, nodes.TemplateData) and _REFERENCE_TEXT_RE.match(child.data.strip())
        for output in tree.body
        if isinstance(output, nodes.Output)
        for child in output.nodes
    )
    for statement in tree.body:
        if not isinstance(statement, nodes.Output):
            raise SecretReferenceError(
                "a secret reference that uses step values takes no {% %} statements"
            )
        statement.nodes = [
            child
            if isinstance(child, nodes.TemplateData)
            else _rewrite_output(child, written_reference=written_reference)
            for child in statement.nodes
        ]
    tree.set_environment(env)
    return tree


# --- Resolving ---------------------------------------------------------------


class _StepValue(str):
    """A step value already checked as part of a secret path.

    ``label`` is how the value is written (``inputs.cert_name``).
    """

    label: str

    def __new__(cls, text: str, label: str) -> _StepValue:
        value = super().__new__(cls, text)
        value.label = label
        return value


def _written_form(message: str, step_values: list[_StepValue]) -> str:
    """``message`` with each step value replaced by how it is written.

    A lookup error names the rendered path, and a step value may itself be
    secret (an input rendered from ``secret()``) or derived from one
    (``| lower``), where redacting known values would miss it. So the path
    is logged as written: ``orgs/acme/secrets/tls/certs/{inputs.cert_name}-current``.
    """
    labels: dict[str, list[str]] = {}
    for value in step_values:
        written = labels.setdefault(str(value), [])
        if value.label not in written:
            written.append(value.label)
    if not labels:
        return message
    # One pass, longest value first, so a replacement is never matched again.
    longest_first = sorted(labels, key=lambda text: len(text), reverse=True)
    pattern = re.compile("|".join(re.escape(text) for text in longest_first))
    return pattern.sub(lambda match: "{" + " or ".join(labels[match.group(0)]) + "}", message)


def check_path_part(value: Any, label: str) -> str:
    """``value`` as text, when it can be part of one secret path segment.

    Raises:
        SecretReferenceError: the value is undefined, not text or a number,
            or not a valid path part. The message names ``label``, never
            the value.
    """
    if isinstance(value, Undefined):
        raise SecretReferenceError(f"{label} is not defined for this step")
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise SecretReferenceError(
            f"{label} cannot be part of a secret path: it is not text or a number"
        )
    text = str(value)
    if not text:
        reason = "it is empty"
    elif len(text) > PATH_PART_MAX_CHARS:
        reason = f"it is longer than {PATH_PART_MAX_CHARS} characters"
    elif not _PATH_PART_RE.fullmatch(text):
        reason = (
            "it may hold only letters, digits, '.', '_' and '-', and must start with "
            "a letter, a digit or '_'"
        )
    else:
        return text
    raise SecretReferenceError(f"{label} cannot be part of a secret path: {reason}")


def own_namespace_prefix(text: str, org_slug: str | None) -> bool:
    """Whether ``text`` starts with ``<scheme>://orgs/<org_slug>/``."""
    if not org_slug:
        return False
    match = _REFERENCE_TEXT_RE.match(text)
    return match is not None and text[match.end() :].startswith(f"orgs/{org_slug}/")


def build_helpers(
    secret_helper: Callable[[str], str], org_slug: str | None
) -> dict[str, Callable[..., str]]:
    """The render-time helpers the rewritten reference calls."""

    def step_lookup(value: Any, label: str) -> Any:
        if isinstance(value, Undefined):
            raise SecretReferenceError(f"{label} is not defined for this step")
        return value

    def step_value(value: Any, label: str) -> str:
        return _StepValue(check_path_part(value, label), label)

    def secret_from_parts(*parts: Any) -> str:
        texts: list[str] = []
        step_values: list[_StepValue] = []
        prefix: str | None = None
        for part in parts:
            if isinstance(part, Undefined):
                # A vars lookup that misses: raise Jinja's own error.
                str(part)
            if isinstance(part, _StepValue):
                if prefix is None:
                    prefix = "".join(texts)
                step_values.append(part)
            texts.append(str(part))
        reference = "".join(texts)
        if not own_namespace_prefix(prefix or "", org_slug):
            raise SecretReferenceError(
                "a secret path built from step values must name its backend and this "
                f"run's organization before the first step value: start it with "
                f"'<scheme>://orgs/{org_slug or '<org>'}/'"
            )
        # The text starts in the organization's namespace and no step value
        # adds a segment, so the whole path stays in it; the helper then
        # applies the general policy (no empty, '.' or '..' segment, org
        # confinement) before any backend I/O.
        try:
            return secret_helper(reference)
        except SecretLookupError as exc:
            # Its message names the rendered path; the log gets it as written.
            raise SecretLookupError(_written_form(str(exc), step_values)) from None

    return {
        _STEP_LOOKUP_HELPER: step_lookup,
        _STEP_VALUE_HELPER: step_value,
        _SECRET_PARTS_HELPER: secret_from_parts,
    }


def _refuse_secret_in_vars(*_args: Any, **_kwargs: Any) -> str:
    raise SecretReferenceError(
        "a variable used in a secret path built from step values cannot call secret()"
    )


def path_text_vars(resolver: Any) -> Any:
    """``vars`` for a reference that uses step values, or None without variables.

    A variable's value may itself be a template, rendered when first used.
    Rendered in the reference's own environment it would see the step's
    names and could call ``secret()``, so a step value could reach the path
    unchecked. These variables render with neither: no step names, and
    ``secret()`` (like ``env()`` and ``file()``) refused.
    """
    variables = getattr(resolver, "variables", None) or {}
    if not variables:
        return None
    vars_env = create_jinja_env(TemplateResolver(variables=variables))
    vars_env.globals["secret"] = _refuse_secret_in_vars
    return vars_env.globals.get("vars")


def render_step_secret_ref(
    resolver: Any, scope: StepSecretScope, template: str, org_slug: str | None
) -> str:
    """Render a reference that uses step values, once, with the step's names.

    Blocking (``secret()`` reads the backend): run it off the event loop,
    in a copy of the step's context so resolved values reach the step's
    redaction registry.

    Raises:
        SecretReferenceError: the reference breaks the contract.
        TemplateSyntaxError, UndefinedError, ValueError: it cannot be
            rendered or resolved.
    """
    env = create_jinja_env(resolver)
    env.globals.update(scope.names)
    variables = path_text_vars(resolver)
    if variables is None:
        env.globals.pop("vars", None)
    else:
        env.globals["vars"] = variables
    tree = check_and_rewrite(env, template)
    compiled = env.from_string(tree)
    return compiled.render(build_helpers(env.globals["secret"], org_slug))


def describe_failure(exc: Exception) -> str:
    """The step's error for a failed reference: the contract's reason, else the kind.

    The step's error is kept (run history, the step run), so like the
    platform's other resolution failures it never quotes a resolver, Jinja or
    backend message, which can carry secret paths or template source. The
    contract's own refusals name how values are written and the rule broken;
    everything else is reported by kind, with the detail in the worker log.
    """
    if isinstance(exc, SecretReferenceError):
        return str(exc)
    if isinstance(exc, TemplateSyntaxError):
        return "the reference has a template syntax error; the worker log has the detail"
    if isinstance(exc, UndefinedError):
        return "the reference names a value this step does not have; the worker log has the detail"
    if isinstance(exc, SecretLookupError):
        return "the secret could not be resolved; the worker log has the detail"
    return f"the secret backend failed ({type(exc).__name__})"


def log_detail(exc: Exception) -> str:
    """What the worker log records about a failed reference.

    Messages are recorded only for errors this code and the resolver raise
    themselves, which name paths and how values are written; a backend's own
    error, a ``ValueError`` included, is recorded by its type alone, since
    its message may quote what the backend was sent.
    """
    if isinstance(exc, (SecretReferenceError, SecretLookupError, UndefinedError)):
        return f"{type(exc).__name__}: {exc}"
    if isinstance(exc, TemplateSyntaxError):
        # Its full text quotes the template line.
        return f"TemplateSyntaxError: {exc.message} (line {exc.lineno})"
    return type(exc).__name__


__all__ = [
    "PATH_PART_MAX_CHARS",
    "SUPPORTED_FORM",
    "SecretReferenceError",
    "StepSecretScope",
    "bind_step_secret_scope",
    "check_and_rewrite",
    "check_path_part",
    "current_step_secret_scope",
    "describe_failure",
    "log_detail",
    "own_namespace_prefix",
    "path_text_vars",
    "render_step_secret_ref",
    "reset_step_secret_scope",
    "uses_step_values",
]
