# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for flow-level output evaluation."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.api.services.flow_outputs import FlowOutputError, evaluate_flow_outputs


def _run(**overrides):
    values = {
        "id": uuid4(),
        "name": "parented-child",
        "flow_name": "Child Flow",
        "resolved_inputs_json": {"ticket_prefix": "INC"},
        "params_json": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_flow_outputs_preserve_native_whole_expression_values():
    outputs = evaluate_flow_outputs(
        run=_run(),
        definition_json={
            "outputs": {
                "ticket": {
                    "label": "Ticket",
                    "type": "object",
                    "expression": "{{ steps['create'].output.ticket }}",
                },
                "summary": {
                    "label": "Summary",
                    "type": "string",
                    "expression": "{{ inputs.ticket_prefix }}-{{ steps['create'].output.id }}",
                },
            }
        },
        step_outputs={
            "create": {
                "output": {
                    "id": "42",
                    "ticket": {"id": "42", "status": "open"},
                }
            }
        },
    )

    assert outputs["ticket"] == {"id": "42", "status": "open"}
    assert outputs["summary"] == "INC-42"


def test_a_compact_record_expression_stays_native():
    """A ``}}`` that closes a literal does not end the expression early."""
    outputs = evaluate_flow_outputs(
        run=_run(),
        definition_json={
            "outputs": {
                "ticket": {
                    "label": "Ticket",
                    "type": "object",
                    "expression": "{{ {'id': steps['create'].output.id}}}",
                },
            }
        },
        step_outputs={"create": {"output": {"id": "42"}}},
    )

    assert outputs["ticket"] == {"id": "42"}


def test_flow_outputs_stringify_native_values_for_string_outputs():
    outputs = evaluate_flow_outputs(
        run=_run(),
        definition_json={
            "outputs": {
                "git_result": {
                    "label": "Git Result",
                    "type": "string",
                    "expression": "{{ steps['sync-with-git'].output }}",
                }
            }
        },
        step_outputs={
            "sync-with-git": {
                "output": {
                    "summary": {"total": 3, "succeeded": 3, "failed": 0},
                    "status": "synced",
                }
            }
        },
    )

    assert (
        outputs["git_result"]
        == '{"status":"synced","summary":{"failed":0,"succeeded":3,"total":3}}'
    )


def test_flow_outputs_reject_protected_helpers():
    with pytest.raises(FlowOutputError, match="protected helper"):
        evaluate_flow_outputs(
            run=_run(),
            definition_json={
                "outputs": {
                    "leak": {
                        "label": "Leak",
                        "type": "string",
                        "expression": "{{ secret('vault://path/key') }}",
                    }
                }
            },
            step_outputs={},
        )


def test_flow_outputs_enforce_declared_type():
    with pytest.raises(FlowOutputError, match="expected type 'number'"):
        evaluate_flow_outputs(
            run=_run(),
            definition_json={
                "outputs": {
                    "count": {
                        "label": "Count",
                        "type": "number",
                        "expression": "{{ steps['s'].output.value }}",
                    }
                }
            },
            step_outputs={"s": {"output": {"value": "not-a-number"}}},
        )


def test_flow_outputs_reject_non_finite_numbers():
    with pytest.raises(FlowOutputError, match="did not evaluate to JSON data"):
        evaluate_flow_outputs(
            run=_run(),
            definition_json={
                "outputs": {
                    "count": {
                        "label": "Count",
                        "type": "number",
                        "expression": "{{ steps['s'].output.value }}",
                    }
                }
            },
            step_outputs={"s": {"output": {"value": float("nan")}}},
        )


def test_flow_outputs_refuse_an_oversized_value():
    with pytest.raises(FlowOutputError, match="template size limit"):
        evaluate_flow_outputs(
            run=_run(),
            definition_json={
                "outputs": {"big": {"label": "Big", "expression": "{{ 'a' * 10**10 }}"}}
            },
            step_outputs={},
        )
