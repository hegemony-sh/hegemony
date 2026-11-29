# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Is a worker in step with this API?

The API and the workers are separate images. During an upgrade, or after one
that reached only some hosts, they can be different builds: the editor then
offers a step the worker cannot run, or the worker runs a step the way an
older release did. Each worker reports its build and its step handlers in its
heartbeat, and this module compares them with the API's own.

Two things are compared, and they answer different questions:

- **The build**: the release number, and the commit when both sides know
  theirs. Two images of one release built from different commits are
  different builds (every image of the main branch says the same release).
  A commit of ``unknown``, which a process outside a published image
  reports, is not compared.
- **The step handlers**: the handlers the API offers that the worker did not
  report. The other direction is not a fault: a worker may carry a wheel the
  API lacks, and nothing can ask for a step the editor never offers.

A worker that reported nothing (one from before it could) is neither in step
nor out of it: both answers are ``None``, and callers count that as not known
to match.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from packages.core.step_handlers.registry import list_handler_types
from packages.core.version import UNKNOWN, BuildInfo, get_build_info

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkerBuildStatus:
    """How one worker's last heartbeat compares with this API."""

    #: True: same build. False: another build. None: the worker has not said.
    build_matches: bool | None
    #: Handlers the API offers and the worker lacks, sorted. None: not said.
    missing_handlers: list[str] | None

    @property
    def in_step(self) -> bool:
        """True only when the worker is known to match on both counts."""
        return self.build_matches is True and self.missing_handlers == []


def api_handler_ids() -> frozenset[str]:
    """The step handlers this API offers to flow authors."""
    return frozenset(info.handler_id for info in list_handler_types())


def _known(value: str | None) -> str | None:
    text = (value or "").strip()
    return text if text and text != UNKNOWN else None


def build_matches(
    version: str | None, commit: str | None, *, api: BuildInfo | None = None
) -> bool | None:
    """Compare a worker's reported build with the API's. None: not reported."""
    reported = _known(version)
    if reported is None:
        return None
    own = api or get_build_info()
    if reported != own.version:
        return False
    worker_commit, api_commit = _known(commit), _known(own.commit)
    if worker_commit is None or api_commit is None:
        return True
    return worker_commit == api_commit


def missing_handlers(
    reported: Iterable[str] | None, *, offered: Iterable[str] | None = None
) -> list[str] | None:
    """Handlers the API offers that the worker did not report. None: not reported."""
    if reported is None:
        return None
    wanted = api_handler_ids() if offered is None else frozenset(offered)
    return sorted(wanted - frozenset(reported))


def worker_build_status(
    version: str | None,
    commit: str | None,
    handlers: Iterable[str] | None,
    *,
    api: BuildInfo | None = None,
    offered: Iterable[str] | None = None,
) -> WorkerBuildStatus:
    """Both comparisons for one worker row."""
    return WorkerBuildStatus(
        build_matches=build_matches(version, commit, api=api),
        missing_handlers=missing_handlers(handlers, offered=offered),
    )


#: What this process last compared for each worker: the worker's report, and
#: the API's own build and handlers it was compared with.
_LAST_COMPARED: dict[str, tuple[Any, ...]] = {}

#: A bound on the memory above. A worker id is whatever a caller of the
#: internal heartbeat route sends; a fleet has a handful.
_MAX_REMEMBERED_WORKERS = 4096


def note_worker_build(
    worker_id: str,
    version: str | None,
    commit: str | None,
    handlers: list[str] | None,
) -> WorkerBuildStatus:
    """Compare one heartbeat with this API, and log a worker that is out of step.

    Logged once per change, not once per heartbeat: a worker that is out of
    step stays so for every beat until someone upgrades it.

    "Change" covers both sides of the comparison. What is remembered is kept
    in this process, so an API that was just upgraded has remembered nothing
    and logs each worker still on the old build at its first heartbeat, though
    that worker reports exactly what it reported before. The database row
    cannot serve here: it holds the worker's side only, and it was written by
    the previous API as readily as by this one.

    With several API replicas each logs a given worker once.
    """
    api = get_build_info()
    offered = api_handler_ids()
    compared = (version, commit, tuple(handlers) if handlers is not None else None, api, offered)
    status = worker_build_status(version, commit, handlers, api=api, offered=offered)
    if _LAST_COMPARED.get(worker_id) == compared:
        return status
    if worker_id not in _LAST_COMPARED and len(_LAST_COMPARED) >= _MAX_REMEMBERED_WORKERS:
        _LAST_COMPARED.clear()
    _LAST_COMPARED[worker_id] = compared
    if not status.in_step:
        logger.warning(
            "Worker is not in step with this API: another build, a missing "
            "step handler, or a worker that reports neither",
            extra={
                "action": "worker_out_of_step",
                "worker_id": worker_id,
                "worker_version": version,
                "worker_build_commit": commit,
                "api_version": api.version,
                "api_build_commit": api.commit,
                **log_fields(status),
            },
        )
    return status


def forget_worker_builds() -> None:
    """Drop what this process remembers. For tests, which share the process."""
    _LAST_COMPARED.clear()


def log_fields(status: WorkerBuildStatus) -> Mapping[str, Any]:
    """Structured-log fields describing ``status``."""
    return {
        "build_matches": status.build_matches,
        "missing_handlers": status.missing_handlers,
    }
