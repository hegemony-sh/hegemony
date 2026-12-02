#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fuzz the flow editor's YAML tab: :func:`apps.api.services.flow_yaml_edit.parse_flow_yaml`.

Input: the text a user edits in the YAML tab and sends to the check and
apply routes. Any user who may edit a flow writes it. It is parsed against a
realistic stored preview (:data:`seed_corpus.FLOW_PREVIEW`, the shape
``build_flow_yaml_preview`` writes), and once more as both the edited and the
stored text, so the stored side's parsing is fuzzed too.

Oracle:

* :class:`FlowYamlError` is the only error that may escape: the routes turn
  it into a list of issues with line numbers, and anything else is a 500.
* A text that parses yields a draft save request.
* It finishes within the libFuzzer ``-timeout`` and ``-rss_limit_mb``: alias
  bombs and deep nesting are refused, not expanded.
"""

import sys
from pathlib import Path

import atheris

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

with atheris.instrument_imports(include=["apps.api.services.flow_yaml_edit"]):
    from apps.api.schemas import FlowDefinitionCreate
    from apps.api.services.flow_yaml_edit import FlowYamlError, parse_flow_yaml

from seed_corpus import FLOW_PREVIEW

# The stored preview itself must be accepted, or every input stops at the
# read-only comparison and the harness fuzzes nothing past it.
parse_flow_yaml(FLOW_PREVIEW, FLOW_PREVIEW)


@atheris.instrument_func
def test_one_input(data: bytes) -> None:
    """Run one input against the oracle in the module docstring."""
    text = data.decode("utf-8", errors="replace")
    for current in (FLOW_PREVIEW, text):
        try:
            parsed = parse_flow_yaml(text, current)
        except FlowYamlError:
            continue
        assert isinstance(parsed.request, FlowDefinitionCreate)


if __name__ == "__main__":
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
