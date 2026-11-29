# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Emit the environment-variable reference.

The platform's variables come from :class:`packages.core.settings.Settings`;
each installed extension that declares its own settings class gets a section
of its own, read from that class.
"""

from __future__ import annotations

from typing import Any

from packages.core.settings_catalog import env_var_names, render_annotation, render_constraints
from scripts.docs_gen.common import code_span, escape_markup, finalize, page_header, table

OUTPUT = "docs/reference/environment-variables.md"
SOURCES = [
    "packages/core/settings.py",
    # Extensions shipped with the platform that declare their own settings.
    "extensions/registry/src/hegemony_registry/settings.py",
]


def _render_default(field: Any) -> str:
    """Render a field default as it would appear in an env file."""
    from pydantic_core import PydanticUndefined

    if field.default_factory is not None:
        return "(computed)"
    if field.default is PydanticUndefined:
        return "(required)"
    if field.default is None:
        return "(unset)"
    if isinstance(field.default, bool):
        return code_span("true" if field.default else "false")
    if isinstance(field.default, str):
        return code_span(field.default) if field.default else "(empty)"
    return code_span(str(field.default))


def _rows(settings_class: Any) -> list[tuple[str, str, str, str]]:
    """One table row per field of a settings class, under the variable it reads."""
    return [
        (
            code_span(env_var_names(settings_class, name)[0]),
            render_annotation(field.annotation) + render_constraints(field),
            _render_default(field),
            field.description or "",
        )
        for name, field in settings_class.model_fields.items()
    ]


def _extension_sections() -> str:
    """A section per installed extension with settings of its own, by extension id."""
    from packages.core.extensions import installed_extensions

    sections = []
    for installed in sorted(installed_extensions(), key=lambda item: item.id):
        settings_class = installed.extension.settings
        if settings_class is None:
            continue
        sections.append(
            f"### {escape_markup(installed.extension.name)} ({code_span(installed.id)})\n"
            "\n" + table(("Variable", "Type", "Default", "Description"), _rows(settings_class))
        )
    if not sections:
        return ""
    return (
        "\n## Extensions\n"
        "\n"
        "An extension reads its own variables, checked when the platform discovers it: "
        "values that do not validate keep it out of service, with the reason under "
        "Settings → Extensions. They apply only to the API, where extensions run.\n"
        "\n" + "\n".join(sections)
    )


def render() -> str:
    """Render the environment-variable reference page."""
    from packages.core.settings import Settings

    prefix = Settings.model_config.get("env_prefix", "")
    rows = _rows(Settings)

    body = (
        "# Environment Variables\n"
        "\n"
        "All Hegemony configuration comes from environment variables with the "
        f"{code_span(prefix + '*')} prefix (tracing keeps the standard "
        f"{code_span('OTEL_*')} names), validated by the "
        f"{code_span('Settings')} model in {code_span('packages/core/settings.py')}. "
        "A platform admin can change the editable ones under Settings → Platform "
        "Configuration; a value stored there wins over the environment variable "
        "(see [Platform Configuration](../features/platform-configuration.md)).\n"
        "\n"
        "Example env files live in "
        f"{code_span('deploy/compose/.env.dev.example')} and "
        f"{code_span('deploy/compose/.env.prod.example')}.\n"
        "\n" + table(("Variable", "Type", "Default", "Description"), rows) + _extension_sections()
    )
    return finalize(page_header(SOURCES) + "\n" + body)
