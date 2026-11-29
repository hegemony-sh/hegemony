# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Emit the maintenance-job reference from the maintenance registry.

Intervals are rendered from **default** settings (``Settings.model_construct()``
ignores the local environment entirely) so output is deterministic on any
machine.
"""

from __future__ import annotations

from scripts.docs_gen.common import code_span, finalize, page_header, table

OUTPUT = "docs/reference/maintenance-jobs.md"
SOURCES = ["apps/api/services/maintenance/__init__.py", "packages/core/settings.py"]


def render() -> str:
    """Render the maintenance-jobs reference page."""
    from apps.api.services.maintenance import build_default_registry
    from packages.core.settings import Settings

    defaults = Settings.model_construct()
    registry = build_default_registry(defaults)

    rows = [
        (
            code_span(spec.name),
            f"{spec.interval_seconds} s",
            spec.description,
        )
        for spec in registry.values()
    ]

    body = (
        "# Maintenance Jobs\n"
        "\n"
        "Background jobs registered in "
        f"{code_span('apps/api/services/maintenance/')} and executed by the "
        "API on its maintenance tick; the scheduler service polls the tick "
        "endpoint on the configured interval. Live state is available under "
        "**Settings → Maintenance** in the UI.\n"
        "\n"
        "Intervals below are the defaults; each is configurable through its "
        f"{code_span('HEGEMONY_MAINTENANCE_*')} environment variable (see the "
        "[environment variable reference](environment-variables.md)), and an "
        "interval of 0 disables the job (negative values are rejected by "
        "settings validation). Every job run takes a lease of "
        f"{defaults.maintenance_job_lease_seconds} s (default) so exactly one "
        "instance runs at a time.\n"
        "\n" + table(("Job", "Default interval", "What it does"), rows)
    )
    return finalize(page_header(SOURCES) + "\n" + body)
