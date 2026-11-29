# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Flow Interface Builder service package.

Exports the singleton registry pre-populated with all built-in field types
and option sources.  External Python packages can extend the registry via
the ``hegemony.flow_interface`` entry-point group (see ``register()`` below).
"""

from .compiler import compile_interface_graph
from .registry import FlowInterfaceRegistry, get_registry

__all__ = [
    "FlowInterfaceRegistry",
    "compile_interface_graph",
    "get_registry",
]
