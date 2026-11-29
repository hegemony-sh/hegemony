# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""``{{ tags.* }}`` exists only on steps that set tags.

Tags are optional. The template context follows the resolver's rule for
anything that does not apply to the step at hand: the name is simply not
defined, so a reference to it fails loudly under StrictUndefined instead of
resolving to an invented value. ``phase`` and ``kind`` are conventional keys
of the map, read as ``{{ tags.phase }}`` / ``{{ tags.kind }}``; the context
defines no name of its own for them.
"""

import jinja2
import pytest

from packages.core.templates.resolver import StepTemplateContext


def _strict() -> jinja2.Environment:
    return jinja2.Environment(undefined=jinja2.StrictUndefined, autoescape=False)


def test_phase_and_kind_are_reached_through_tags_only() -> None:
    ctx = StepTemplateContext(step_id="check", tags={"phase": "VERIFY", "kind": "CHECK"}).to_dict()

    assert ctx["tags"].phase == "VERIFY"
    assert ctx["tags"].kind == "CHECK"
    # No top-level name, even when the tags are set.
    assert "phase" not in ctx
    assert "kind" not in ctx


def test_a_bare_phase_is_undefined_in_a_template() -> None:
    ctx = StepTemplateContext(step_id="check", tags={"phase": "VERIFY", "kind": "CHECK"}).to_dict()
    env = _strict()

    assert env.from_string("{{ tags.phase }}/{{ tags.kind }}").render(**ctx) == "VERIFY/CHECK"
    with pytest.raises(jinja2.UndefinedError):
        env.from_string("{{ phase }}").render(**ctx)
    with pytest.raises(jinja2.UndefinedError):
        env.from_string("{{ kind }}").render(**ctx)


def test_free_form_tags_reach_the_template_context() -> None:
    ctx = StepTemplateContext(step_id="deploy", tags={"env": "prod"}).to_dict()

    assert ctx["tags"].env == "prod"
    assert ctx["tags"]["env"] == "prod"


def test_tags_namespace_renders_in_a_template() -> None:
    ctx = StepTemplateContext(step_id="deploy", tags={"env": "prod"}).to_dict()

    assert _strict().from_string("{{ tags.env }}").render(**ctx) == "prod"


def test_the_tags_namespace_is_undefined_when_the_step_has_none() -> None:
    assert "tags" not in StepTemplateContext(step_id="deploy").to_dict()


def test_a_missing_conventional_tag_fails_loud() -> None:
    """A step without a ``phase`` tag has no ``tags.phase``; nothing invents one."""
    ctx = StepTemplateContext(step_id="check", tags={"env": "prod"}).to_dict()

    with pytest.raises(jinja2.UndefinedError):
        _strict().from_string("{{ tags.phase }}").render(**ctx)


def test_nothing_about_tags_is_defined_when_the_step_has_none() -> None:
    ctx = StepTemplateContext(step_id="check").to_dict()

    # The step itself is still identified — only the tags are absent.
    assert ctx["step_id"] == "check"

    env = _strict()
    with pytest.raises(jinja2.UndefinedError):
        env.from_string("{{ tags.phase }}").render(**ctx)
    with pytest.raises(jinja2.UndefinedError):
        env.from_string("{{ tags.env }}").render(**ctx)


def test_a_tag_named_after_a_dict_method_still_resolves() -> None:
    ctx = StepTemplateContext(step_id="check", tags={"items": "three"}).to_dict()

    assert _strict().from_string("{{ tags.items }}").render(**ctx) == "three"
