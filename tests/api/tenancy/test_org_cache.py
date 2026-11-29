# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The in-process org caches are bounded, not monotonically growing.

Distinct bad ``X-Org-Id`` values (negative cache) and distinct principal
subs (provisioning throttle) must not accumulate forever. The interval-gated
sweep drops expired entries on the write path.
"""

from uuid import uuid4

from apps.api.auth import org_cache


def test_sweep_drops_expired_entries():
    org_cache.reset_org_caches_for_tests()

    fake_now = 1000.0
    # Seed one expired and one live entry in each TTL cache.
    org_cache._org_cache["stale"] = (fake_now - 1, None)
    org_cache._org_cache["fresh"] = (fake_now + 100, None)
    key_stale = ("sub-stale", uuid4())
    key_fresh = ("sub-fresh", uuid4())
    org_cache._membership_cache[key_stale] = (fake_now - 1, None)
    org_cache._membership_cache[key_fresh] = (fake_now + 100, "viewer")
    # A throttle entry older than the window, and a recent one.
    org_cache._provision_throttle["old"] = fake_now - org_cache.USER_PROVISION_THROTTLE_SECONDS - 1
    org_cache._provision_throttle["recent"] = fake_now

    # Interval-gated: _last_sweep is 0 after reset, so this runs.
    org_cache._sweep_expired(fake_now)

    assert "stale" not in org_cache._org_cache
    assert "fresh" in org_cache._org_cache
    assert key_stale not in org_cache._membership_cache
    assert key_fresh in org_cache._membership_cache
    assert "old" not in org_cache._provision_throttle
    assert "recent" in org_cache._provision_throttle

    org_cache.reset_org_caches_for_tests()


def test_sweep_is_interval_gated():
    org_cache.reset_org_caches_for_tests()
    now = 5000.0
    org_cache._sweep_expired(now)  # runs (last_sweep == 0)

    # A stale entry added just after should survive a too-soon second call.
    org_cache._org_cache["stale"] = (now - 1, None)
    org_cache._sweep_expired(now + 1)  # within the interval → no-op
    assert "stale" in org_cache._org_cache

    org_cache._sweep_expired(now + org_cache._CACHE_SWEEP_INTERVAL_SECONDS + 1)
    assert "stale" not in org_cache._org_cache

    org_cache.reset_org_caches_for_tests()
