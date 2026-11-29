# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Base resolver interface for Jinja secret helpers.

Each resolver backs a Jinja helper function (``env()``, ``file()``).
Resolution is only performed by Worker — the API never resolves secrets.
"""

from __future__ import annotations

from abc import ABC, abstractmethod


class BaseResolver(ABC):
    """Abstract base class for secret resolvers.

    Each subclass backs one of the Jinja template helpers:

    - ``{{ env('VAR_NAME') }}`` → :class:`EnvResolver`
    - ``{{ file('filename') }}`` → :class:`FileResolver`
    """

    @abstractmethod
    def resolve(self, key: str) -> str:
        """Resolve a reference to its actual value.

        Args:
            key: The reference key (variable name, filename, etc.)

        Returns:
            The resolved value

        Raises:
            ValueError: If the reference cannot be resolved
        """
        ...
