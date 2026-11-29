# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Hold the generated Configuration Exchange template to the import schema.

``YAML_SCHEMA_TEMPLATE`` is what the **Load Template** button puts in the
editor, so for most users it *is* the documentation of the import format. It
is assembled by :mod:`apps.api.services.config_exchange_template`: section
set, order, defaults, and missing-field stubs are derived from the envelope
contract, while each section's example block stays authored (the generator
raises at build time when the specs and the envelope disagree).

What is left for tests is what generation cannot prove about itself:

- the rendered template must be a bundle the importer accepts (the bundle
  models forbid extra keys, so a renamed field or a rejected example value
  fails here);
- every envelope section appears, and every field of every section's model
  appears in that section - shown by the authored example or by the
  generator's commented stub - so nothing ships undocumented;
- every bundle model field carries a ``description``, because the stubs and
  the configuration-exchange reference page draw their text from it;
- the template presents resource sections in the importer's real apply
  order, so the document teaches the order that actually runs.
"""

from __future__ import annotations

import re
import typing

import pytest
import yaml
from pydantic import BaseModel, Field

from apps.api.routers.config_exchange import YAML_SCHEMA_TEMPLATE
from apps.api.schemas_config_exchange import ImportBundle
from apps.api.services.config_exchange_template import (
    _SECTION_BY_FAMILY,
    _sections,
    _stub_lines,
    field_shown_pattern,
)
from apps.api.services.sync.serialization.layouts.single_yaml import _SINGLE_YAML_APPLY_ORDER

#: Root fields a user must never write, documented in a comment instead.
WRITTEN_BY_THE_PLATFORM = frozenset({"exported_at"})

FIX_HINT = (
    "Update the section specs in apps/api/services/config_exchange_template.py - "
    "the template is what the Load Template button shows, so an undocumented "
    "field is an undocumented format."
)


def _item_model(annotation: object) -> type[BaseModel] | None:
    """Return the pydantic model inside ``list[Model] | None`` and friends."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for arg in typing.get_args(annotation):
        found = _item_model(arg)
        if found is not None:
            return found
    return None


def _section_slices() -> dict[str, str]:
    """Split the template into the raw text belonging to each top-level key."""
    starts = [
        (match.group(1), match.start())
        for match in re.finditer(r"^([a-z_]+):", YAML_SCHEMA_TEMPLATE, re.MULTILINE)
    ]
    assert starts, (
        "No top-level keys parsed from YAML_SCHEMA_TEMPLATE - the template "
        "format changed; update _section_slices in this test."
    )
    slices: dict[str, str] = {}
    for index, (name, start) in enumerate(starts):
        end = starts[index + 1][1] if index + 1 < len(starts) else len(YAML_SCHEMA_TEMPLATE)
        slices[name] = YAML_SCHEMA_TEMPLATE[start:end]
    return slices


SECTIONS = _section_slices()
LIST_SECTIONS = sorted(
    name
    for name, field in ImportBundle.model_fields.items()
    if _item_model(field.annotation) is not None
)


def test_template_validates_against_the_import_schema() -> None:
    """The template must be a bundle the importer accepts, not just valid YAML."""
    parsed = yaml.safe_load(YAML_SCHEMA_TEMPLATE)
    assert isinstance(parsed, dict), "the template must parse to a mapping"
    ImportBundle.model_validate(parsed)


def test_every_import_section_is_documented() -> None:
    """A section the importer accepts but the template omits is invisible."""
    missing = sorted(
        name
        for name in ImportBundle.model_fields
        if name not in SECTIONS and name not in WRITTEN_BY_THE_PLATFORM
    )
    assert not missing, (
        f"Sections accepted by the importer but absent from the template: "
        f"{', '.join(missing)}. {FIX_HINT}"
    )


@pytest.mark.parametrize("section", LIST_SECTIONS)
def test_every_field_of_a_section_is_documented(section: str) -> None:
    """Fields may appear as keys, commented keys, or generated stubs - but must appear."""
    model = _item_model(ImportBundle.model_fields[section].annotation)
    assert model is not None
    body = SECTIONS[section]
    missing = [
        name
        for name in model.model_fields
        if not re.search(field_shown_pattern(name), body, re.MULTILINE)
    ]
    assert not missing, (
        f"{model.__name__} fields missing from the template's '{section}' "
        f"section: {', '.join(missing)}. {FIX_HINT}"
    )


@pytest.mark.parametrize("section", LIST_SECTIONS)
def test_every_bundle_field_has_a_description(section: str) -> None:
    """Stub comments and the reference page render from ``Field(description=...)``."""
    model = _item_model(ImportBundle.model_fields[section].annotation)
    assert model is not None
    missing = [name for name, field in model.model_fields.items() if not field.description]
    assert not missing, (
        f"{model.__name__} fields without a description: {', '.join(missing)}. "
        "Add description= in apps/api/schemas_config_exchange.py - the template "
        "generator and the configuration-exchange reference read it."
    )


def test_sections_are_presented_in_apply_order() -> None:
    """The document must teach the order the importer actually applies."""
    spec_family_sequence = [
        section.key
        for section in _sections()
        if section.key in set(_SECTION_BY_FAMILY.values()) and section.key != "flow_attachments"
    ]
    apply_sequence = [_SECTION_BY_FAMILY[family.value] for family in _SINGLE_YAML_APPLY_ORDER]
    assert spec_family_sequence == apply_sequence, (
        "Reorder _sections() in apps/api/services/config_exchange_template.py to "
        "match _SINGLE_YAML_APPLY_ORDER (flow_attachments rides with flows)."
    )


def test_stub_lines_ignores_nested_keys() -> None:
    """A nested key must not mark a top-level field as documented.

    The generator's field-presence match is bounded to item level; without that
    bound an example nesting ``enabled:`` under another mapping would suppress
    the stub for a section's own ``enabled`` field, and the field would ship
    undocumented.
    """

    class _Item(BaseModel):
        shown: str = Field("x", description="Shown at item level")
        commented: str = Field("x", description="Shown as a commented key")
        enabled: bool = Field(True, description="Only ever appears nested")

    example = "\n".join(
        [
            "example:",
            "  - shown: yes",
            "    # commented: yes",
            "    notifications:",
            "      - enabled: true",
        ]
    )
    stubs = _stub_lines(_Item, example)
    rendered = "\n".join(stubs)
    assert "enabled: ..." in rendered, "a nested key must not suppress the stub"
    assert "shown: ..." not in rendered
    assert "commented: ..." not in rendered
    assert rendered.startswith("#   Also accepted:")


def test_stub_lines_are_empty_when_every_field_is_shown() -> None:
    """No stub block is emitted when the example already covers the model."""

    class _Item(BaseModel):
        name: str = Field("x", description="The name")

    assert _stub_lines(_Item, "example:\n  - name: value") == []
