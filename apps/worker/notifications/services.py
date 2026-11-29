# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Host implementation of ``hegemony_notification_sdk.NotificationServices``.

Out-of-tree transports (the auto-installed core transports and any third-party plugin)
receive this object in their :class:`NotificationSendContext` and call it to resolve
secret references and render templates — so they never import the worker's template
resolver, formatter, or settings. Resolution stays just-in-time in the worker.
"""

from __future__ import annotations

from typing import Any


class WorkerNotificationServices:
    """Binds the SDK's ``NotificationServices`` contract to the worker's facilities."""

    async def resolve_secret_ref(self, ref: str | None, *, source: str) -> str | None:
        """Resolve a secret reference via :func:`resolve_template_ref`.

        A ``None`` ref passes through unresolved; a non-template string is
        returned as a literal. ``source`` only labels the resolution in logs.
        """
        from apps.worker.template_resolver import resolve_template_ref

        if ref is None:
            return None
        return await resolve_template_ref(ref, source=source)

    def validate_secret_ref(
        self, ref: Any, *, field_name: str, required: bool = False
    ) -> str | None:
        """Validate a secret-reference field via :func:`validate_template_ref`.

        Returns the value unchanged, or ``None`` when optional and unset;
        raises ``ValueError`` for a missing required value, a value using
        ``env()``/``file()``, or a Jinja value that references neither
        ``secret()`` nor ``vars``.
        """
        from apps.worker.template_resolver import validate_template_ref

        return validate_template_ref(ref, field_name=field_name, required=required)

    def render_message(
        self, template: str, *, title: str, body: str, escape_json_strings: bool = False
    ) -> str:
        """Splice ``title`` and ``body`` into a destination message template.

        Delegates to :func:`splice_destination_message`;
        ``escape_json_strings`` makes the spliced values safe inside JSON
        string literals (webhook-style payload templates).
        """
        from apps.worker.notifications.format import splice_destination_message

        return splice_destination_message(
            template, title=title, body=body, escape_json_strings=escape_json_strings
        )

    async def render_template(self, template: str) -> str:
        """Render ``template`` with the run-org-scoped :func:`get_template_resolver`."""
        from apps.worker.template_resolver import get_template_resolver

        resolver = await get_template_resolver()
        return resolver.resolve_string(template)

    def contains_template(self, value: str) -> bool:
        """Return whether ``value`` contains Jinja template syntax (:func:`contains_jinja`)."""
        from packages.core.templates import contains_jinja

        return contains_jinja(value)
