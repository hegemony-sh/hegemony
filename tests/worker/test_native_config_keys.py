# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A handler's ``native_config_keys``: settings that render to values, not text.

A download step's ``file`` setting set to ``{{ inputs.firmware }}`` must reach
the handler as the file reference the run form gave, not as the text of one.
"""

from __future__ import annotations

import pytest

from apps.worker.flow_activities import StepInput, StepOutput, _render_step_templates
from packages.core.templates import TemplateResolver

FIRMWARE = {
    "repository": "Firmware",
    "path": "iosxe/cat9k.bin",
    "folder": "iosxe",
    "filename": "cat9k.bin",
}


@pytest.fixture(autouse=True)
def _no_backends(monkeypatch):
    async def _resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr("apps.worker.template_resolver.get_template_resolver", _resolver)


def _step(config: dict) -> StepInput:
    return StepInput(
        run_id="run-1",
        flow_id="flow-1",
        step_run_id="sr-1",
        step_id="stage",
        name="Stage image",
        handler="shell.file_download",
        config=config,
        params={},
        timeout_seconds=300,
        target_devices_by_role={},
        resolved_inputs={"firmware": FIRMWARE},
    )


class _Handler:
    raw_config_keys = frozenset()
    native_config_keys = frozenset({"file"})


class _PlainHandler:
    raw_config_keys = frozenset()


@pytest.mark.asyncio
async def test_a_native_key_gets_the_value_and_the_others_get_text():
    rendered = await _render_step_templates(
        _step({"file": "{{ inputs.firmware }}", "note": "{{ inputs.firmware.filename }}"}),
        _Handler(),
        target_devices=[],
    )

    assert not isinstance(rendered, StepOutput), rendered
    config, _params, _outputs = rendered
    assert config["file"] == FIRMWARE
    assert config["note"] == "cat9k.bin"


@pytest.mark.asyncio
async def test_a_native_key_keeps_a_compact_record_native():
    """``{{ {...}}}``: the record's closing brace touches ``}}`` and the value
    is still one whole expression."""
    rendered = await _render_step_templates(
        _step({"file": "{{ {'path': inputs.firmware.path}}}"}),
        _Handler(),
        target_devices=[],
    )

    assert not isinstance(rendered, StepOutput), rendered
    config, _params, _outputs = rendered
    assert config["file"] == {"path": "iosxe/cat9k.bin"}


@pytest.mark.asyncio
async def test_without_native_keys_a_value_renders_as_text():
    rendered = await _render_step_templates(
        _step({"file": "{{ inputs.firmware }}"}), _PlainHandler(), target_devices=[]
    )

    assert not isinstance(rendered, StepOutput), rendered
    config, _params, _outputs = rendered
    assert isinstance(config["file"], str)


@pytest.mark.asyncio
async def test_a_native_key_is_rendered_once(monkeypatch):
    """Rendering it as text too would read a secret() in it twice."""
    from apps.worker import template_resolver

    seen: list[str] = []
    real = template_resolver._resolve_value_with_path

    def spy(resolver, value, *, path):
        seen.append(path)
        return real(resolver, value, path=path)

    monkeypatch.setattr(template_resolver, "_resolve_value_with_path", spy)

    rendered = await _render_step_templates(
        _step({"file": "{{ inputs.firmware }}", "note": "x"}), _Handler(), target_devices=[]
    )

    assert not isinstance(rendered, StepOutput), rendered
    assert "config" in seen
    assert not any(path.startswith("config.file") for path in seen)
