# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every Settings field must carry a description.

``Field(description=...)`` is user-facing documentation twice over: it renders
into the generated environment-variable reference and, via JSON Schema, as
in-app help text (``SchemaForm`` shows schema descriptions under form fields).
A new setting without a description is undocumented configuration.
"""

from __future__ import annotations


def test_every_settings_field_has_a_description() -> None:
    """All Settings fields document themselves via Field(description=...)."""
    from packages.core.settings import Settings

    missing = sorted(
        name
        for name, field in Settings.model_fields.items()
        if not (field.description or "").strip()
    )
    assert not missing, (
        f"Settings fields missing Field(description=...): {missing} - the description "
        "becomes the environment-variable reference entry and in-app help text."
    )
