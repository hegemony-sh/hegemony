# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Probe registry with entry-point plugin loading.

A *probe* implements one ``check_type`` (``tcp_connect``, ``icmp_ping``,
``http_health``, ``dns_resolve``, …): given an address and options it reports
reachability plus metrics without authenticating into the target. Probes are
pluggable — out-of-tree wheels register under the ``hegemony.probes``
entry-point group via a ``register(registry)`` callable.

The host consumes probes through two surfaces backed by this one registry: the
background ``MonitorManager`` tick loop (``apps/worker/checks``) and the
one-shot ``probe.*`` step handlers (``HandlerServices.run_probe``). This module
never imports the plugin SDK — probe classes are duck-typed (``probe_id`` +
``async execute(address, options)``).
"""

from .registry import (
    PROBE_ENTRY_POINT_GROUP,
    ProbeRegistry,
    ensure_probes_loaded,
    get_probe,
    has_probe,
    list_probe_ids,
    register_probe_class,
    run_probe,
)

__all__ = [
    "PROBE_ENTRY_POINT_GROUP",
    "ProbeRegistry",
    "ensure_probes_loaded",
    "get_probe",
    "has_probe",
    "list_probe_ids",
    "register_probe_class",
    "run_probe",
]
