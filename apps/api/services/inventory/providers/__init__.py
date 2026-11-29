# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""In-core inventory provider registrations.

Only ``local`` ships in core. The netbox and git providers are separate
out-of-tree wheels loaded via the ``hegemony.inventory_plugins`` entry-point group.
"""

from . import local  # noqa: F401

__all__ = ["local"]
