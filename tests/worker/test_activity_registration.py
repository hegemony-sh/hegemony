# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every registered worker activity must satisfy Temporal's definition check.

Regression guard: a helper function inserted between ``@activity.defn`` and
an activity's ``def`` moves the decorator onto the helper — the module still
imports and unit tests calling the activity directly still pass, but the
worker crashes at startup when ``Worker(...)`` validates registrations.
"""

import pytest

from apps.worker.run import WORKER_ACTIVITIES


def _activity_definition(fn):
    """Resolve Temporal's decorator marker for ``fn``.

    The SDK exposes no public "is this an activity" API, so this leans on the
    internal ``_Definition``. Imported lazily and skipped (not failed) if a
    future SDK release renames it — the worker's own startup validation is
    the authoritative check; this test just moves the crash into CI.
    """
    try:
        from temporalio.activity import _Definition
    except ImportError:  # pragma: no cover - SDK internals changed
        pytest.skip("temporalio.activity._Definition is gone; update this guard for the new SDK")
    return _Definition.must_from_callable(fn)  # raises if undecorated


def test_all_registered_activities_are_decorated():
    assert WORKER_ACTIVITIES, "activity registration list must not be empty"
    for fn in WORKER_ACTIVITIES:
        defn = _activity_definition(fn)
        assert defn.name == fn.__name__
