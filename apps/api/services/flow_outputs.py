# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow-level output evaluation helpers."""

from __future__ import annotations

import json
import re
from typing import Any

from jinja2 import StrictUndefined

from packages.core.templates.filters import CUSTOM_FILTERS
from packages.core.templates.parser import contains_jinja, is_jinja_expression
from packages.core.templates.sandbox import BoundedSandboxedEnvironment

from ..models import Run

_PROTECTED_HELPER_RE = re.compile(r"\b(secret|env|file)\s*\(")


class FlowOutputError(ValueError):
    """Raised when a flow output definition cannot be evaluated safely."""


def get_flow_output_definitions(
    definition_json: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """Return normalized output definitions from a flow definition JSON blob."""
    if not isinstance(definition_json, dict):
        return {}
    raw_outputs = definition_json.get("outputs")
    if not isinstance(raw_outputs, dict):
        return {}

    outputs: dict[str, dict[str, Any]] = {}
    for output_id, output_def in raw_outputs.items():
        if not isinstance(output_id, str) or not isinstance(output_def, dict):
            continue
        outputs[output_id] = dict(output_def)
    return outputs


def _ensure_no_protected_helpers(output_id: str, expression: str) -> None:
    if _PROTECTED_HELPER_RE.search(expression):
        raise FlowOutputError(
            f"Output '{output_id}' uses a protected helper; secret(), env(), and file() are not allowed"
        )


def _build_output_env(context: dict[str, Any]) -> BoundedSandboxedEnvironment:
    env = BoundedSandboxedEnvironment(undefined=StrictUndefined, autoescape=False)
    env.filters.update(CUSTOM_FILTERS)
    env.globals.update(context)
    return env


def _evaluate_expression(env: BoundedSandboxedEnvironment, expression: str) -> Any:
    if is_jinja_expression(expression):
        inner = expression.strip()[2:-2].strip()
        compiled = env.compile_expression(inner, undefined_to_none=False)
        return compiled()

    if contains_jinja(expression):
        return env.from_string(expression).render()

    return expression


def _coerce_value_for_type(expected_type: str, value: Any) -> Any:
    if expected_type != "string" or isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _assert_type(output_id: str, expected_type: str, value: Any) -> None:
    if expected_type == "any":
        return
    if expected_type == "string" and isinstance(value, str):
        return
    if (
        expected_type == "number"
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
    ):
        return
    if expected_type == "boolean" and isinstance(value, bool):
        return
    if expected_type == "object" and isinstance(value, dict):
        return
    if expected_type == "array" and isinstance(value, list):
        return
    raise FlowOutputError(
        f"Output '{output_id}' expected type '{expected_type}' but evaluated to "
        f"'{type(value).__name__}'"
    )


def _assert_json_serializable(output_id: str, value: Any) -> None:
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise FlowOutputError(f"Output '{output_id}' did not evaluate to JSON data") from exc


def evaluate_flow_outputs(
    *,
    run: Run,
    definition_json: dict[str, Any] | None,
    step_outputs: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate flow-level outputs for a completed run.

    Output expressions may reference ``inputs``, ``steps``, ``run_id``,
    ``run_name``, and ``flow_name``. Protected helpers are intentionally absent
    and explicitly rejected so outputs can be safely persisted or consumed by a
    parent flow.
    """
    output_defs = get_flow_output_definitions(definition_json)
    if not output_defs:
        return {}

    inputs = run.resolved_inputs_json or run.params_json or {}
    context = {
        "inputs": inputs,
        "steps": step_outputs,
        "run_id": str(run.id),
        "run_name": run.name,
        "flow_name": run.flow_name,
    }
    env = _build_output_env(context)

    evaluated: dict[str, Any] = {}
    for output_id, output_def in output_defs.items():
        expression = str(output_def.get("expression", "")).strip()
        if not expression:
            raise FlowOutputError(f"Output '{output_id}' has an empty expression")
        _ensure_no_protected_helpers(output_id, expression)

        try:
            value = _evaluate_expression(env, expression)
        except Exception as exc:
            raise FlowOutputError(f"Output '{output_id}' evaluation failed: {exc}") from exc

        expected_type = str(output_def.get("type") or "any")
        try:
            value = _coerce_value_for_type(expected_type, value)
        except (TypeError, ValueError) as exc:
            raise FlowOutputError(
                f"Output '{output_id}' could not be converted to type '{expected_type}'"
            ) from exc
        _assert_type(output_id, expected_type, value)
        _assert_json_serializable(output_id, value)
        evaluated[output_id] = value

    return evaluated
