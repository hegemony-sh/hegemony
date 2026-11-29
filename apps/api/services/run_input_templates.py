# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Templates in the values a run starts with.

A run input that holds a template (``{{ ... }}`` or ``{% ... %}``) is rendered
by the worker when a step reads it, with the helpers the flow's own steps
have. A run input is not flow code, though: nobody reviews it and no flow
version records it. So wherever a run is created:

* **Only someone who may edit the flow may put a template in its inputs**
  (``PUT /flows/{flow_id}``, ``flow:manage`` by default). The run and schedule
  routes decide this with :func:`may_template_run_inputs`, because they hold
  the caller.
* **A run-input template never calls** ``secret()``, ``env()`` **or**
  ``file()``, whoever submits it (:func:`template_errors`). A flow that needs
  a secret reads it in its own steps.
* **Inputs from a webhook or a parent flow are data**
  (:data:`LITERAL_INPUT_SOURCES`). Whoever holds a webhook URL writes its
  payload, and a parent's values were already rendered in the parent. The
  worker never renders these (the workflow's ``literal_input_keys``), and the
  input checks treat ``{{`` in them as plain text.
* **A repository file the API looked up is data**
  (:func:`resolved_file_input_keys`). Its value carries the file's name and
  the metadata whoever uploaded it wrote, so the worker never renders it
  either, and ``{{`` in it is plain text.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from jinja2 import TemplateSyntaxError, nodes
from jinja2.sandbox import SandboxedEnvironment

from packages.core.enums import RunTriggerSource
from packages.core.templates import contains_jinja

from ..auth import lookup_permission
from ..auth.org_resolution import effective_org_roles
from ..auth.principal import Principal
from ..tenancy import OrgContext
from .file_refs import REPOSITORY_FILE_FIELD_TYPE

LITERAL_INPUT_SOURCES = frozenset({RunTriggerSource.WEBHOOK, RunTriggerSource.FLOW})

PROTECTED_HELPERS = frozenset({"secret", "env", "file"})

# Parsing only: the worker's environment (create_jinja_env) uses the default
# syntax and no extensions, so a text parses the same way here and there.
_PARSER = SandboxedEnvironment()


def may_template_run_inputs(principal: Principal, org: OrgContext, flow_id: UUID) -> bool:
    """Whether the caller may put templates in this flow's run inputs.

    The same permission as editing the flow, resolved through the registry so
    an allocation of ``flow:manage`` moves this with it.
    """
    rule = lookup_permission("PUT", f"/flows/{flow_id}")
    if rule is None:
        return False
    if rule.policy == "authenticated":
        return True
    return rule.policy == "roles" and bool(
        effective_org_roles(principal, org) & rule.required_roles
    )


def _template_texts(value: Any) -> Iterator[str]:
    """Each text in ``value`` that the worker would render as a template.

    A list of texts is also yielded joined by newlines, because the worker
    renders a ``commands`` list as one template: a template split over its
    lines is checked whole. Mapping keys count too, since a text field turns
    an object into one string, keys included.
    """
    if isinstance(value, str):
        if contains_jinja(value):
            yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _template_texts(key)
            yield from _template_texts(item)
    elif isinstance(value, list):
        if value and all(isinstance(item, str) for item in value):
            joined = "\n".join(value)
            if contains_jinja(joined):
                yield joined
        for item in value:
            yield from _template_texts(item)


def templated_fields(params: Mapping[str, Any]) -> list[str]:
    """The inputs whose value holds a template anywhere inside it."""
    return sorted(key for key, value in params.items() if any(_template_texts(value)))


def _calls_protected_helper(text: str) -> bool:
    try:
        tree = _PARSER.parse(text)
    except TemplateSyntaxError:
        # The worker cannot render it in this form either; a step reading it
        # fails instead.
        return False
    return any(node.name in PROTECTED_HELPERS for node in tree.find_all(nodes.Name))


def template_errors(params: Mapping[str, Any]) -> list[str]:
    """One message per input whose template names ``secret``, ``env`` or ``file``.

    Any mention counts, not only a call: ``{% set s = secret %}`` would call
    it later under another name.
    """
    return [
        f"Field '{key}': a template in a run input may not use secret(), env() or file()"
        for key, value in sorted(params.items())
        if any(_calls_protected_helper(text) for text in _template_texts(value))
    ]


def refuse_unpermitted_templates(params: Mapping[str, Any], *, may_template: bool) -> None:
    """Raise unless the templates in ``params`` are ones the caller may submit."""
    templated = templated_fields(params)
    if templated and not may_template:
        raise HTTPException(
            status_code=403,
            detail=(
                "Only someone who may edit this flow can put templates in its inputs. "
                f"Enter plain values for: {', '.join(templated)}"
            ),
        )
    errors = template_errors(params)
    if errors:
        raise HTTPException(
            status_code=400,
            detail=f"Input validation errors: {', '.join(errors)}",
        )


def literal_input_keys(params: Mapping[str, Any]) -> list[str]:
    """The inputs a webhook or parent flow submitted, which the worker must not render.

    An input sent as null takes the field's default, which the flow's author
    wrote, so it stays renderable.
    """
    return sorted(key for key, value in params.items() if value is not None)


def _is_resolved_file(value: Any) -> bool:
    """Whether ``value`` is a file the API looked up (it carries the file's id)."""
    return isinstance(value, Mapping) and isinstance(value.get("file_id"), str)


def resolved_file_input_keys(
    field_types: Mapping[str, str], resolved_inputs: Mapping[str, Any]
) -> list[str]:
    """The repository-file inputs whose files the API looked up at run creation.

    Such a value is data: the file's name, path and details, and the metadata
    whoever uploaded the file wrote. The worker must not render it, and a
    ``{{`` in it is no template. A value with a template the API left for the
    worker (``{{ vars.FW_REPO }}``) has no file id, so it stays renderable.

    Args:
        field_types: Each run-form field's type, by field id.
        resolved_inputs: The inputs as their field types resolved them.
    """
    keys: list[str] = []
    for key, value in resolved_inputs.items():
        if field_types.get(key) != REPOSITORY_FILE_FIELD_TYPE or value is None:
            continue
        items = value if isinstance(value, list) else [value]
        if items and all(_is_resolved_file(item) for item in items):
            keys.append(key)
    return sorted(keys)
