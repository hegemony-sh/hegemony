# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``ctx.config_source``: the settings a handler asks for, as the author wrote them.

The worker renders a step's ``{{ }}`` templates before the handler runs, so the
handler alone cannot tell which values came from one. A shell step needs to: on
a Windows host it refuses a cmd.exe line that had a value, as ``| quote`` is
POSIX quoting (hegemony-step-plugins#194). These run against the installed SDK.
"""

import dataclasses

import pytest

from apps.worker.flow_activities import HandlerContext, _config_source
from tests.worker.test_handler_context_tags import _CapturingHandler, _run_step, _step_input

COMMANDS = ["hostname", "echo {{ inputs.name | quote }}"]


class _SourceHandler(_CapturingHandler):
    config_source_keys = frozenset({"commands", "absent"})


@pytest.mark.asyncio
async def test_handler_gets_the_settings_it_asks_for_as_written():
    handler = _SourceHandler()
    step_input = _step_input()
    step_input.config = {"commands": list(COMMANDS), "shell": "default"}

    result = await _run_step(handler, step_input)

    assert result.success is True
    # Only the keys it asked for, and only those the step has.
    assert handler.ctx.config_source == {"commands": COMMANDS}
    # A copy: a handler that changes it does not reach the step's input.
    handler.ctx.config_source["commands"].append("del *")
    assert step_input.config["commands"] == COMMANDS


@pytest.mark.asyncio
async def test_a_handler_that_asks_for_nothing_gets_an_empty_map():
    handler = _CapturingHandler()
    step_input = _step_input()
    step_input.config = {"commands": list(COMMANDS)}

    result = await _run_step(handler, step_input)

    assert result.success is True
    assert handler.ctx.config_source == {}


def test_only_string_keys_are_copied():
    class _Odd:
        config_source_keys = frozenset({"commands", 1})

    assert _config_source(_Odd(), {"commands": ["a"], "1": "x"}) == {"commands": ["a"]}


def test_handler_context_declares_config_source():
    assert "config_source" in {f.name for f in dataclasses.fields(HandlerContext)}
