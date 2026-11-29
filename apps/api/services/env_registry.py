# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""In-memory registry of environment variable *names* discovered at runtime.

This module exposes the names (never the values) of environment variables
visible to each Hegemony process so the UI variable picker can guide
users to existing variables.

- API process snapshots its own ``os.environ`` keys at startup.
- Worker processes POST their keys on startup and on every API down -> up
  reconnect, and DELETE on graceful shutdown.

The registry is intentionally in-memory: env vars do not change at runtime,
and on API restart the API re-snapshots its own keys immediately while
workers re-register on their next reconnect detection.
"""

from __future__ import annotations

import logging
import os
import threading
from collections import OrderedDict

from ..schemas import EnvironmentVariableEntry, EnvScopeLiteral as EnvScope

__all__ = [
    "EnvScope",
    "EnvironmentVariableEntry",
    "snapshot_api_keys",
    "record_worker_report",
    "forget_worker",
    "merged_entries",
    "get_api_keys",
    "get_worker_reports",
    "reset_for_tests",
]

logger = logging.getLogger(__name__)

# Cap the number of distinct worker IDs we remember. Worker IDs are derived
# from `host:pid`, so churn is normally bounded; the cap is defense-in-depth
# against pid reuse / restart loops.
_MAX_WORKERS = 256

_lock = threading.Lock()
_api_keys: frozenset[str] = frozenset()
# OrderedDict acts as an LRU: most-recently-reported worker is moved to end.
_worker_keys: OrderedDict[str, frozenset[str]] = OrderedDict()


def snapshot_api_keys() -> int:
    """Snapshot the current process's ``os.environ`` keys as the API set.

    Called once at API startup. Returns the number of keys recorded.
    """
    global _api_keys
    keys = frozenset(os.environ.keys())  # noqa: TID251 - variable names flows may reference, not settings
    with _lock:
        _api_keys = keys
    logger.info(
        "Snapshotted %d API environment variable names",
        len(keys),
        extra={"action": "env_registry_api_snapshot", "count": len(keys)},
    )
    return len(keys)


def record_worker_report(worker_id: str, keys: list[str]) -> None:
    """Idempotently store the env keys reported by a worker.

    Bounded by ``_MAX_WORKERS`` via LRU eviction of the oldest entry.
    """
    if not worker_id:
        raise ValueError("worker_id must be a non-empty string")
    snapshot = frozenset(keys)
    evicted: str | None = None
    with _lock:
        if worker_id in _worker_keys:
            _worker_keys.move_to_end(worker_id)
        _worker_keys[worker_id] = snapshot
        if len(_worker_keys) > _MAX_WORKERS:
            evicted, _ = _worker_keys.popitem(last=False)
    if evicted is not None:
        logger.warning(
            "Evicted oldest worker env-key entry %s (cap=%d)",
            evicted,
            _MAX_WORKERS,
            extra={
                "action": "env_registry_worker_evicted",
                "worker_id": evicted,
                "max_workers": _MAX_WORKERS,
            },
        )
    logger.info(
        "Recorded %d env var names from worker %s",
        len(snapshot),
        worker_id,
        extra={
            "action": "env_registry_worker_report",
            "worker_id": worker_id,
            "count": len(snapshot),
        },
    )


def forget_worker(worker_id: str) -> bool:
    """Remove a worker's env keys. Returns True if an entry was removed."""
    with _lock:
        existed = _worker_keys.pop(worker_id, None) is not None
    if existed:
        logger.info(
            "Forgot env var names for worker %s",
            worker_id,
            extra={"action": "env_registry_worker_forget", "worker_id": worker_id},
        )
    return existed


def merged_entries() -> list[EnvironmentVariableEntry]:
    """Return the union of API and worker keys, tagged with scope."""
    with _lock:
        api = _api_keys
        worker_union: set[str] = set()
        for keys in _worker_keys.values():
            worker_union.update(keys)
    entries: list[EnvironmentVariableEntry] = []
    for name in sorted(api | worker_union):
        in_api = name in api
        in_worker = name in worker_union
        scope: EnvScope
        if in_api and in_worker:
            scope = "both"
        elif in_api:
            scope = "api"
        else:
            scope = "worker"
        entries.append(EnvironmentVariableEntry(name=name, scope=scope))
    return entries


def get_api_keys() -> list[str]:
    """Return a sorted list of API-process env var names."""
    with _lock:
        return sorted(_api_keys)


def get_worker_reports() -> list[tuple[str, list[str]]]:
    """Return a list of (worker_id, sorted_keys) tuples."""
    with _lock:
        snapshot = [(worker_id, sorted(keys)) for worker_id, keys in _worker_keys.items()]
    snapshot.sort(key=lambda item: item[0])
    return snapshot


def reset_for_tests() -> None:
    """Clear all state. Test-only helper."""
    global _api_keys
    with _lock:
        _api_keys = frozenset()
        _worker_keys.clear()
