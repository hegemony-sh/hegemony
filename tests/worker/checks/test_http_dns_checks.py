# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the HTTP health and DNS resolve probes (from the installed wheel)."""

from hegemony_probe_net.dns_resolve import DnsResolveProbe
from hegemony_probe_net.http_health import HttpHealthProbe


async def test_dns_resolve_localhost_succeeds():
    result = await DnsResolveProbe().execute("localhost", {"timeout_ms": 3000})
    assert result.ok is True
    assert result.metrics["addresses"] >= 1
    assert result.metrics["resolve_ms"] >= 0


async def test_dns_resolve_reports_failure_for_invalid_name():
    result = await DnsResolveProbe().execute(
        "definitely-not-a-real-host.invalid", {"timeout_ms": 3000}
    )
    assert result.ok is False
    assert result.error_kind in {"resolution_failed", "timeout", "no_answers"}


async def test_dns_resolve_prefers_hostname_option():
    result = await DnsResolveProbe().execute(
        "192.0.2.1", {"hostname": "localhost", "timeout_ms": 3000}
    )
    assert result.ok is True


async def test_http_health_reports_connection_error():
    # Port 1 on localhost is almost certainly closed: fast refusal.
    result = await HttpHealthProbe().execute(
        "127.0.0.1", {"port": 1, "timeout_ms": 2000, "url_path": "/health"}
    )
    assert result.ok is False
    assert result.error_kind in {"http_error", "timeout"}
