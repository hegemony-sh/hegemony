# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Emitters that compile ``docs/reference/`` pages from machine-readable sources.

Each ``emit_<name>`` module exposes three things:

- ``OUTPUT``: repo-relative path of the generated Markdown page
- ``SOURCES``: repo-relative paths of the sources of truth it reads
- ``render()``: returns the full page content as a string

The CLI in :mod:`scripts.docs_gen.cli` (invoked through
``scripts/generate-docs.py`` / ``task docs:generate``) writes the rendered
pages; ``tests/docs/test_reference_sync.py`` asserts the committed pages match
a fresh render. See ``docs/development/documentation-system.md`` for the
determinism contract generated output must follow.
"""

from __future__ import annotations

# Order matters: help_content embeds pages emitted by rbac and
# maintenance_jobs, so it must run last for a single pass to be a fixed point.
EMITTER_NAMES: tuple[str, ...] = (
    "audit_events",
    "commands",
    "config_exchange",
    "cryptography",
    "docs_index",
    "env_vars",
    "legacy_ssh",
    "maintenance_jobs",
    "rbac",
    "step_handlers",
    "vocabulary",
    "help_content",
)
