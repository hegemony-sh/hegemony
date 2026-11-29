# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Read a step's sampled egress denials out of the sidecar's NFLOG stream.

The counters answer *how many* packets each rule dropped; this answers
*where they were going*. The egress-nflog sidecar (ulogd2 sharing the sandbox
daemon's netns) writes one JSON object per sampled packet, and each policied
step's accounting mirror stamps its samples with a per-step prefix
(``egress_enforcement.nflog_prefix``) — so attribution here needs no address
bookkeeping, no clock coordination beyond a coarse since-filter, and no
reverse channel from the daemon.

Everything is best-effort by design. The stream is written by a sidecar that
may not be deployed, on a file that may not be mounted, sampled through a
rate limit that deliberately undercounts floods — so nothing here may ever
fail a step, and the numbers are labelled as sampled wherever they surface.
The counters remain the exact record; these lines are the names behind them.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from packages.core.settings import get_settings

logger = logging.getLogger(__name__)

# Read at most this much of the stream's tail. The file grows for the
# sidecar's lifetime (the sidecar truncates it above its own cap), and a
# step's own lines are at the end — its samples were written while it ran.
_TAIL_BYTES = 8 * 1024 * 1024

# An aggregation cap, not a display nicety: a step spraying a /16 would
# otherwise turn the report's attrs into thousands of single-packet entries.
_MAX_DESTINATIONS = 20

_PROTO_NAMES = {6: "tcp", 17: "udp", 1: "icmp", 58: "icmpv6"}


def read_step_denied_destinations(prefix: str, since_epoch: int) -> list[dict[str, Any]] | None:
    """Aggregate the step's sampled denials as ``[{destination, port, proto, packets}]``.

    ``prefix`` is the step's own NFLOG tag; ``since_epoch`` bounds the search
    to this launch (an activity retry reuses the MAC, and yesterday's lines
    must not resurface in today's report). Returns None when the stream is
    not configured or not readable — the caller reports counters only, which
    is the pre-feature behavior in full.
    """
    path = (get_settings().container_egress_nflog_file or "").strip()
    if not path:
        return None
    try:
        with open(path, "rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - _TAIL_BYTES))
            tail = stream.read()
    except OSError as exc:
        logger.debug("Egress NFLOG stream not readable at %s: %s", path, exc)
        return None

    counts: dict[tuple[str, int, str], int] = {}
    sampled = 0
    # A partial first line (mid-file seek) and a partial last line (the
    # sidecar mid-write) both fail json.loads and are skipped — losing one
    # sampled packet to a torn line is within the sampling error already
    # declared.
    for raw in tail.split(b"\n"):
        if not raw:
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if entry.get("oob.prefix") != prefix:
            continue
        if int(entry.get("oob.time.sec") or 0) < since_epoch:
            continue
        destination = entry.get("dest_ip")
        if not isinstance(destination, str) or not destination:
            continue
        proto_number = entry.get("ip.protocol")
        proto = _PROTO_NAMES.get(proto_number, str(proto_number or ""))
        port = entry.get("dest_port")
        key = (destination, int(port) if isinstance(port, int) else 0, proto)
        counts[key] = counts.get(key, 0) + 1
        sampled += 1

    if not sampled:
        # A configured stream with no lines for this step is a real answer
        # (nothing was sampled), distinct from "no stream to read".
        return []
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [
        {"destination": destination, "port": port, "proto": proto, "packets": packets}
        for (destination, port, proto), packets in ranked[:_MAX_DESTINATIONS]
    ]


def format_denied_destinations(denied: list[dict[str, Any]]) -> str:
    """The sampled denials as one prose clause for the report line."""
    parts = []
    for entry in denied:
        target = entry["destination"]
        if entry["port"]:
            target = f"{target}:{entry['port']}"
        if entry["proto"]:
            target = f"{target}/{entry['proto']}"
        parts.append(f"{target} x{entry['packets']}")
    return ", ".join(parts)
