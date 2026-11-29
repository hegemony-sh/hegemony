# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Device-transport registry with entry-point plugin loading.

A *transport* is the concrete device-connection library (netmiko today) behind
the SDK ``Transport`` I/O surface. Transports are pluggable — out-of-tree
wheels register under the ``hegemony.device_transports`` entry-point group. The
host stays the factory (``WorkerHandlerServices.connect``): it resolves
credentials into a ``DeviceConnectionSpec``, selects a transport class by id
from this registry, and constructs it, injecting the worker's connection
registry for cancellation. Transport classes are duck-typed (``transport_id``
+ the ``Transport`` methods) — this module never imports the plugin SDK.
"""

from .registry import (
    TRANSPORT_ENTRY_POINT_GROUP,
    TransportRegistry,
    ensure_transports_loaded,
    get_transport_class,
    has_transport,
    list_transport_ids,
    register_transport_class,
)

__all__ = [
    "TRANSPORT_ENTRY_POINT_GROUP",
    "TransportRegistry",
    "ensure_transports_loaded",
    "get_transport_class",
    "has_transport",
    "list_transport_ids",
    "register_transport_class",
]
