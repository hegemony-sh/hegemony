# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for worker template resolution helper logging/context behavior."""

import logging

import pytest

from apps.worker.template_resolver import resolve_step_templates
from packages.core.templates import TemplateResolver


class _OkResolver:
    _variables = {}

    @property
    def variables(self):
        return self._variables

    def set_jinja_env(self, _jinja_env):
        return None

    def resolve_value(self, value):
        if isinstance(value, dict):
            return {k: f"resolved:{v}" for k, v in value.items()}
        return value


class _FailResolver:
    _variables = {}

    @property
    def variables(self):
        return self._variables

    def set_jinja_env(self, _jinja_env):
        return None

    def resolve_value(self, _value):
        raise RuntimeError("boom")


@pytest.mark.asyncio
async def test_resolve_step_templates_success(monkeypatch):
    async def _fake_get_template_resolver(**_kwargs):
        return _OkResolver()

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, params = await resolve_step_templates(
        {"password": "{{ env('PASS') }}"},
        {"token": "{{ secret('vault://x/y') }}"},
        run_id="run-1",
        step_id="step-1",
    )

    assert config == {"password": "{{ env('PASS') }}"}
    assert params == {"token": "{{ secret('vault://x/y') }}"}


@pytest.mark.asyncio
async def test_resolve_step_templates_success_uses_public_resolver_api(monkeypatch):
    """Path-aware wrapper must delegate through resolve_value().

    Regression: calling resolve_string() directly broke lightweight test doubles
    that intentionally only implement the public resolve_value() API.
    """

    async def _fake_get_template_resolver(**_kwargs):
        return _OkResolver()

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, _ = await resolve_step_templates(
        {"message": "{{ env('PASS') }}"},
        {},
        run_id="run-public-api",
        step_id="step-public-api",
    )

    assert config == {"message": "{{ env('PASS') }}"}


@pytest.mark.asyncio
async def test_resolve_step_templates_failure_logs_context(monkeypatch, caplog):
    async def _fake_get_template_resolver(**_kwargs):
        return _FailResolver()

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    with caplog.at_level(logging.ERROR, logger="apps.worker.template_resolver"):
        with pytest.raises(RuntimeError, match="boom"):
            await resolve_step_templates(
                {"password": "{{ env('PASS') }}"},
                {"token": "{{ secret('vault://x/y') }}"},
                run_id="run-abc",
                step_id="step-xyz",
            )

    assert "Reference resolution failed (run_id=run-abc, step_id=step-xyz)" in caplog.text


@pytest.mark.asyncio
async def test_resolve_step_templates_renders_flow_name_and_run_name(monkeypatch):
    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, params = await resolve_step_templates(
        {"message": "{{ flow_name }} / {{ run_name }}"},
        {},
        run_id="run-ctx",
        step_id="step-ctx",
        flow_name="Upgrade Flow",
        run_name="Nightly Run",
    )

    assert config["message"] == "Upgrade Flow / Nightly Run"
    assert params == {}


@pytest.mark.asyncio
async def test_resolve_step_templates_renders_random_short_hash_aliases(monkeypatch):
    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )
    monkeypatch.setattr("apps.worker.template_resolver.secrets.token_hex", lambda _size: "a1b2c3")

    config, params = await resolve_step_templates(
        {"name": ("{{ run_name }}_{{ some_random_short_hash }}_{{ random_short_hash }}")},
        {},
        run_id="run-random",
        step_id="step-random",
        run_name="Nightly Run",
    )

    assert config["name"] == "Nightly Run_a1b2c3_a1b2c3"
    assert params == {}


@pytest.mark.asyncio
async def test_resolve_step_templates_exposes_parent_run_name_alias(monkeypatch):
    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )
    monkeypatch.setattr("apps.worker.template_resolver.secrets.token_hex", lambda _size: "a1b2c3")

    config, params = await resolve_step_templates(
        {"name": "{{ parent_run_name }}_{{ some_random_short_hash }}"},
        {"run_name": "Child Override"},
        run_id="run-parent-alias",
        step_id="step-parent-alias",
        run_name="Nightly Run",
    )

    assert config["name"] == "Nightly Run_a1b2c3"
    assert params == {"run_name": "Child Override"}


@pytest.mark.asyncio
async def test_resolve_step_templates_renders_step_outputs(monkeypatch):
    """Step outputs injected as {{ steps.NODE_ID.field }}."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    step_outputs = {
        "check_ssh": {
            "success": True,
            "status": "SUCCESS",
            "summary": "SSH connection OK",
            "metrics": {"latency_ms": 12},
        }
    }

    config, params = await resolve_step_templates(
        {"msg": "Result: {{ steps.check_ssh.summary }}"},
        {},
        run_id="run-chain",
        step_id="apply",
        step_outputs=step_outputs,
    )

    assert config["msg"] == "Result: SSH connection OK"


@pytest.mark.asyncio
async def test_resolve_step_templates_empty_step_outputs_safe(monkeypatch):
    """Empty/None step_outputs should not break resolution."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, _ = await resolve_step_templates(
        {"msg": "hello"},
        {},
        run_id="run-safe",
        step_id="step-safe",
        step_outputs=None,
    )

    assert config["msg"] == "hello"


@pytest.mark.asyncio
async def test_resolve_step_templates_params_never_replace_step_outputs(monkeypatch):
    """A param named ``steps`` must not replace the real step outputs.

    Whoever starts a run supplies its params; letting one shadow ``steps``
    would let them change what an existing flow does without editing it.
    """

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, _ = await resolve_step_templates(
        {"msg": "{{ steps }}"},
        {"steps": "user-value"},
        run_id="run-no-override",
        step_id="step-no-override",
        step_outputs={"node": {"summary": "injected"}},
    )

    assert config["msg"] == "{'node': {'summary': 'injected'}}"


@pytest.mark.parametrize("name", ["steps", "device", "devices", "targets", "run_name"])
@pytest.mark.asyncio
async def test_a_runtime_name_stays_reserved_when_the_step_has_no_value(monkeypatch, name):
    """Without step outputs or devices, a same-named param still cannot fill the name."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    with pytest.raises(Exception, match="undefined"):
        await resolve_step_templates(
            {"msg": "{{ " + name + ".command }}"},
            {name: {"command": "attacker-chosen-command"}},
            run_id="run-reserved",
            step_id="step-reserved",
        )


@pytest.mark.asyncio
async def test_resolve_step_templates_renders_global_vars(monkeypatch):
    """Global variables exposed as {{ vars.NAME }} in Jinja context."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(
            backends={},
            variables={"SMTP_HOST": "mail.example.com", "NTP_SERVER": "ntp.example.com"},
        )

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, _ = await resolve_step_templates(
        {"cmd": "echo {{ vars.SMTP_HOST }}"},
        {},
        run_id="run-vars",
        step_id="step-vars",
    )

    assert config["cmd"] == "echo mail.example.com"


@pytest.mark.asyncio
async def test_resolve_step_templates_mixed_content_vars(monkeypatch):
    """Mixed-content variable values resolve via LazyVars JIT rendering."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(
            backends={},
            variables={
                "HOST": "example.com",
                "URL": "https://{{ vars.HOST }}:8080",
            },
        )

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, _ = await resolve_step_templates(
        {"endpoint": "{{ vars.URL }}/api"},
        {},
        run_id="run-mixed",
        step_id="step-mixed",
    )

    assert config["endpoint"] == "https://example.com:8080/api"


@pytest.mark.asyncio
async def test_resolve_step_templates_var_with_filter(monkeypatch):
    """Jinja filters in variable values resolve correctly."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(
            backends={},
            variables={
                "HOST": "example.com",
                "UPPER_HOST": "{{ vars.HOST | upper }}",
            },
        )

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, _ = await resolve_step_templates(
        {"header": "Host: {{ vars.UPPER_HOST }}"},
        {},
        run_id="run-filter",
        step_id="step-filter",
    )

    assert config["header"] == "Host: EXAMPLE.COM"


@pytest.mark.asyncio
async def test_resolve_step_templates_renders_flow_inputs(monkeypatch):
    """Step config can reference resolved flow/form inputs as {{ inputs.NAME }}."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, _ = await resolve_step_templates(
        {"target": "{{ inputs.hostname }}"},
        {},
        run_id="run-inputs",
        step_id="step-inputs",
        resolved_inputs={"hostname": "switch-01"},
    )

    assert config["target"] == "switch-01"


@pytest.mark.asyncio
async def test_resolve_step_templates_input_cross_reference(monkeypatch):
    """An input whose value references another input must not fail with
    "'inputs' is undefined" during the input pre-resolution pass.

    Regression: the pre-resolution pass rendered raw input values before the
    ``inputs`` Jinja global was seeded, crashing on cross-references.
    """

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, _ = await resolve_step_templates(
        {"fqdn": "{{ inputs.derived }}"},
        {},
        run_id="run-xref",
        step_id="step-xref",
        resolved_inputs={"base": "host", "derived": "{{ inputs.base }}.example.com"},
    )

    assert config["fqdn"] == "host.example.com"


@pytest.mark.asyncio
async def test_resolve_step_templates_input_cross_reference_resolves(monkeypatch):
    """An input value that references a sibling resolved input resolves.

    Templated values pass through the API resolver verbatim, so both fields
    arrive in ``resolved_inputs`` and the cross-reference renders on the worker.
    """

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, _ = await resolve_step_templates(
        {"target": "{{ inputs.ipv4_address }}"},
        {},
        run_id="run-param-xref",
        step_id="step-param-xref",
        resolved_inputs={
            "vlan_id": "74",
            "ipv4_address": "192.168.{{ inputs['vlan_id'] }}.1",
        },
    )

    assert config["target"] == "192.168.74.1"


@pytest.mark.asyncio
async def test_resolve_step_templates_empty_resolved_inputs_do_not_fall_back(monkeypatch):
    """An empty resolved_inputs mapping is authoritative, not a legacy fallback."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    with pytest.raises(Exception) as excinfo:
        await resolve_step_templates(
            {"target": "{{ inputs.hostname }}"},
            {"hostname": "raw-only-value"},
            run_id="run-empty-resolved-inputs",
            step_id="step-empty-resolved-inputs",
            resolved_inputs={},
        )

    assert getattr(excinfo.value, "template_path", None) == "config.target"


@pytest.mark.asyncio
async def test_a_literal_input_reaches_templates_as_text(monkeypatch):
    """A webhook's or parent flow's values are data: never rendered themselves.

    A step template that reads one gets its text, and the same value in
    ``params`` reaches the handler unrendered. A default next to it, which the
    flow's author wrote, still renders.
    """

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )
    sent = "{{ run_id }}"

    config, params = await resolve_step_templates(
        {"message": "{{ inputs.message }}", "greeting": "{{ inputs.greeting }}"},
        {"message": sent},
        run_id="run-literal",
        step_id="step-literal",
        flow_name="Deploy",
        resolved_inputs={"message": sent, "greeting": "Hello from {{ flow_name }}"},
        literal_input_keys=frozenset({"message"}),
    )

    assert config == {"message": sent, "greeting": "Hello from Deploy"}
    assert params == {"message": sent}


@pytest.mark.asyncio
async def test_resolve_step_templates_ignores_params_absent_from_resolved_inputs(monkeypatch):
    """Params the API resolver deliberately omitted must not reach ``inputs``.

    The contract resolver skips hidden/disabled fields. Backfilling them from
    the raw submitted params would let a tampered client inject values for
    fields the form never showed, so referencing one fails loudly instead.
    """

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    with pytest.raises(Exception) as excinfo:
        await resolve_step_templates(
            {"target": "{{ inputs.ipv4_address }}"},
            # vlan_id arrives only in raw params (e.g. submitted for a field
            # hidden by a visible_when condition) — it must not be visible.
            {"vlan_id": "74"},
            run_id="run-param-injection",
            step_id="step-param-injection",
            resolved_inputs={"ipv4_address": "192.168.{{ inputs['vlan_id'] }}.1"},
        )

    assert getattr(excinfo.value, "template_path", None) == "inputs.ipv4_address"


@pytest.mark.asyncio
async def test_resolve_step_templates_reports_nested_template_path(monkeypatch, caplog):
    """Malformed templates in command scripts report the exact path.

    Regression: worker logs only showed a generic TemplateSyntaxError, which
    made it impossible to identify which config field was malformed.
    """

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    with caplog.at_level(logging.ERROR, logger="apps.worker.template_resolver"):
        with pytest.raises(Exception, match="Unexpected end of template") as exc_info:
            await resolve_step_templates(
                {"commands": ["echo ok", "{% if inputs.hostname %}"]},
                {},
                run_id="run-bad-list",
                step_id="step-bad-list",
                resolved_inputs={"hostname": "switch-01"},
            )

    exc = exc_info.value
    assert getattr(exc, "template_path", None) == "config.commands"
    assert getattr(exc, "template_preview", None) == "echo ok {% if inputs.hostname %}"
    assert "Reference resolution failed (run_id=run-bad-list, step_id=step-bad-list)" in caplog.text


@pytest.mark.asyncio
async def test_resolve_step_templates_renders_multiline_command_block(monkeypatch):
    """`commands` lists are resolved as one multiline script so block-style
    Jinja works across lines.

    This matches how authors write CLI config in the UI textarea before it is
    persisted as a list of command lines.
    """

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, _ = await resolve_step_templates(
        {
            "commands": [
                "configure terminal",
                "vlan {{ inputs['vlan_id'] }}",
                "name {{ inputs['vlan_name'] }}",
                "{% if inputs['layer3_enable'] %}",
                "interface Vlan {{ inputs['vlan_id'] }}",
                "description Testovaci VLAN {{ inputs['vlan_id'] }}",
                "ip address {{ inputs['ipv4_address'] }} {{ inputs['ipv4_netmask'] }}",
                "no shutdown",
                "{% endif %}",
                "end",
                "write memory",
            ]
        },
        {},
        run_id="run-cli-block",
        step_id="step-cli-block",
        resolved_inputs={
            "vlan_id": "123",
            "vlan_name": "Users",
            "layer3_enable": True,
            "ipv4_address": "10.0.123.1",
            "ipv4_netmask": "255.255.255.0",
        },
    )

    assert config["commands"] == [
        "configure terminal",
        "vlan 123",
        "name Users",
        "",
        "interface Vlan 123",
        "description Testovaci VLAN 123",
        "ip address 10.0.123.1 255.255.255.0",
        "no shutdown",
        "",
        "end",
        "write memory",
    ]


_ENDPOINTS_OUTPUT = {"list": {"data": {"endpoints": ["a.example:443", "b.example:443"]}}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("template", "expected"),
    [
        # A double-quoted YAML string turns \n into a real line break inside
        # the string literal (the probe.tls endpoints case).
        (
            "{{ steps.list.data.endpoints | join('\n') }}",
            "a.example:443\nb.example:443",
        ),
        # A line break inside the expression itself.
        (
            "{{ steps.list.data.endpoints\n   | join(',') }}",
            "a.example:443,b.example:443",
        ),
    ],
)
async def test_resolve_step_templates_renders_block_spanning_line_break(
    monkeypatch, template, expected
):
    """Regression: a value whose only block spans a line break reached the
    handler unrendered, because detection stopped at the line break."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, params = await resolve_step_templates(
        {"endpoints": template, "nested": {"items": [template]}},
        {"endpoints": template},
        run_id="run-multiline-block",
        step_id="step-multiline-block",
        step_outputs=_ENDPOINTS_OUTPUT,
    )

    assert config == {"endpoints": expected, "nested": {"items": [expected]}}
    assert params == {"endpoints": expected}


@pytest.mark.asyncio
async def test_resolve_step_templates_native_key_renders_block_spanning_line_break(
    monkeypatch,
):
    """Native config keys keep the value's type when the whole value is one
    block, line breaks included, and render partial templates as text."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, _ = await resolve_step_templates(
        {
            "whole": "{{\n  steps.list.data.endpoints\n}}",
            "partial": "endpoints: {{ steps.list.data.endpoints | join('\n') }}",
        },
        {},
        run_id="run-native-multiline",
        step_id="step-native-multiline",
        step_outputs=_ENDPOINTS_OUTPUT,
        native_config_keys={"whole", "partial"},
    )

    assert config["whole"] == ["a.example:443", "b.example:443"]
    assert config["partial"] == "endpoints: a.example:443\nb.example:443"


@pytest.mark.asyncio
async def test_resolve_step_templates_literal_braces_across_lines(monkeypatch):
    """Text with ``{{`` and a ``}}`` on a later line is a template, as Jinja
    reads it: one that does not render fails loud with its path, and
    ``{% raw %}`` keeps it as written. Text without a closing ``}}`` stays
    literal, as before."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )
    script = "f() {{\n  echo hi\n}}"

    with pytest.raises(Exception) as exc_info:
        await resolve_step_templates(
            {"script": script},
            {},
            run_id="run-literal-braces",
            step_id="step-literal-braces",
        )
    assert getattr(exc_info.value, "template_path", None) == "config.script"

    unclosed = "echo start {{\necho end"
    config, _ = await resolve_step_templates(
        {"script": "{% raw %}" + script + "{% endraw %}", "unclosed": unclosed},
        {},
        run_id="run-raw-braces",
        step_id="step-raw-braces",
    )
    assert config == {"script": script, "unclosed": unclosed}


@pytest.mark.asyncio
async def test_resolve_step_templates_redacts_protected_preview(monkeypatch):
    """Protected helper refs are never echoed back in template previews."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    with pytest.raises(Exception, match="Unexpected end of template") as exc_info:
        await resolve_step_templates(
            {"bad": "{% if secret('vault://team/app/password') %}"},
            {},
            run_id="run-redacted-preview",
            step_id="step-redacted-preview",
        )

    assert getattr(exc_info.value, "template_preview", None) == "[REDACTED TEMPLATE]"


@pytest.mark.asyncio
async def test_step_tags_are_not_shadowable_by_a_same_named_param(monkeypatch):
    """A flow param named ``tags`` must not masquerade as the tag namespace.

    Params are spread last into the template context, so without the explicit
    re-assert a param called ``tags`` would win over the step's own tags.
    """

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, params = await resolve_step_templates(
        {"message": "{{ tags.env }}"},
        {"tags": {"env": "from-param"}},
        run_id="run-tags-shadow",
        step_id="step-tags-shadow",
        tags={"env": "from-step"},
    )

    assert config["message"] == "from-step"
    # The param itself stays reachable under its own namespace.
    assert params["tags"] == {"env": "from-param"}


@pytest.mark.asyncio
async def test_tags_namespace_stays_reserved_when_the_step_has_none(monkeypatch):
    """With no step tags, ``{{ tags.* }}`` fails loud instead of resolving a param."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    with pytest.raises(Exception, match="tags"):
        await resolve_step_templates(
            {"message": "{{ tags.env }}"},
            {"tags": {"env": "from-param"}},
            run_id="run-tags-unset",
            step_id="step-tags-unset",
        )


@pytest.mark.asyncio
async def test_a_param_named_phase_or_kind_is_an_ordinary_param(monkeypatch):
    """There is no ``{{ phase }}`` shorthand.

    The tag is ``{{ tags.phase }}`` and a param called ``phase`` is just a
    param: it renders as itself. Only ``tags`` is re-asserted after the params
    spread.
    """

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    config, params = await resolve_step_templates(
        {"message": "{{ tags.phase }}/{{ tags.kind }} {{ phase }}/{{ kind }}"},
        {"phase": "from-param", "kind": "from-param-too"},
        run_id="run-phase-param",
        step_id="step-phase-param",
        tags={"phase": "VERIFY", "kind": "CHECK"},
    )

    assert config["message"] == "VERIFY/CHECK from-param/from-param-too"
    assert params["phase"] == "from-param"
    assert params["kind"] == "from-param-too"


@pytest.mark.asyncio
async def test_tags_phase_fails_loud_when_the_step_has_no_such_tag(monkeypatch):
    """``{{ tags.phase }}`` on a step without that tag is StrictUndefined; the
    bare name ``phase`` is not reserved and resolves to a same-named param."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )

    with pytest.raises(Exception, match="phase"):
        await resolve_step_templates(
            {"message": "{{ tags.phase }}"},
            {},
            run_id="run-phase-unset",
            step_id="step-phase-unset",
            tags={"env": "prod"},
        )

    config, _params = await resolve_step_templates(
        {"message": "{{ phase }}"},
        {"phase": "from-param"},
        run_id="run-phase-plain",
        step_id="step-phase-plain",
        tags={"env": "prod"},
    )
    assert config["message"] == "from-param"


@pytest.mark.asyncio
async def test_quoted_values_stay_one_command_line(monkeypatch):
    """``commands`` are split into lines after rendering, so ``| quote`` must
    keep each value on its line: a value with a line break fails the step
    instead of running its second half as a command of its own."""

    async def _fake_get_template_resolver(**_kwargs):
        return TemplateResolver(backends={})

    monkeypatch.setattr(
        "apps.worker.template_resolver.get_template_resolver",
        _fake_get_template_resolver,
    )
    commands = ["echo {{ inputs.x | quote }}", "true"]

    config, _params = await resolve_step_templates(
        {"commands": commands},
        {},
        run_id="run-quote",
        step_id="step-quote",
        resolved_inputs={"x": "a; id #"},
    )
    assert config["commands"] == ["echo 'a; id #'", "true"]

    with pytest.raises(Exception, match="line break"):
        await resolve_step_templates(
            {"commands": commands},
            {},
            run_id="run-quote-newline",
            step_id="step-quote-newline",
            resolved_inputs={"x": "ok\nid #"},
        )
