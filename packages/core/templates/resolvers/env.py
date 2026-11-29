# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Environment variable resolver.

Backs the Jinja ``{{ env('VAR_NAME') }}`` helper.
"""

from __future__ import annotations

import os

from .base import BaseResolver


class EnvResolver(BaseResolver):
    """Resolver for environment variables.

    Usage in templates::

        {{ env('DATABASE_URL') }}
        {{ env('OPTIONAL_VAR', 'fallback') }}

    Note: The fallback parameter is handled by
    :meth:`TemplateResolver.resolve_env`, not by this resolver directly.
    """

    def resolve(self, key: str) -> str:
        """Resolve an environment variable by name.

        Args:
            key: Environment variable name

        Returns:
            The environment variable value

        Raises:
            ValueError: If the variable is not set
        """
        value = os.environ.get(key)  # noqa: TID251 - a flow's own env reference, not a setting
        if value is not None:
            return value
        raise ValueError(f"Environment variable '{key}' is not set")
