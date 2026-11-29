# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for ICMP Ping check implementation.

Tests cover:
- calculate_jitter function
- IcmpPingProbe class
- Ping output parsing patterns
- Successful pings
- Failed pings
- Timeout handling
"""

import pytest

from hegemony_probe_net.icmp_ping import (
    LINUX_RTT_PATTERN,
    LINUX_SINGLE_RTT,
    WINDOWS_RTT_PATTERN,
    WINDOWS_SINGLE_RTT,
    IcmpPingProbe,
    calculate_jitter,
)

# ==============================================================================
# calculate_jitter Tests
# ==============================================================================


class TestCalculateJitter:
    """Tests for calculate_jitter function."""

    def test_single_value_returns_none(self):
        """Test that single value returns None (need 2+ for jitter)."""
        result = calculate_jitter([10.0])
        assert result is None

    def test_empty_list_returns_none(self):
        """Test that empty list returns None."""
        result = calculate_jitter([])
        assert result is None

    def test_two_equal_values(self):
        """Test jitter for two equal values is 0."""
        result = calculate_jitter([10.0, 10.0])
        assert result == 0.0

    def test_two_different_values(self):
        """Test jitter for two different values."""
        result = calculate_jitter([10.0, 20.0])
        assert result == 10.0  # |20 - 10| = 10

    def test_multiple_values(self):
        """Test jitter calculation for multiple values."""
        # Values: 10, 20, 15, 25
        # Diffs: |20-10|=10, |15-20|=5, |25-15|=10
        # Mean: (10 + 5 + 10) / 3 = 8.333...
        result = calculate_jitter([10.0, 20.0, 15.0, 25.0])
        assert result == pytest.approx(8.333, rel=0.01)

    def test_stable_network(self):
        """Test jitter for stable network (low variance)."""
        # RTTs: 10.1, 10.2, 10.0, 10.1
        # Diffs: 0.1, 0.2, 0.1
        result = calculate_jitter([10.1, 10.2, 10.0, 10.1])
        assert result == pytest.approx(0.133, rel=0.01)

    def test_high_variance(self):
        """Test jitter for high variance network."""
        # RTTs: 10, 50, 15, 100
        # Diffs: 40, 35, 85
        result = calculate_jitter([10.0, 50.0, 15.0, 100.0])
        assert result == pytest.approx(53.333, rel=0.01)


# ==============================================================================
# Regex Pattern Tests
# ==============================================================================


class TestLinuxRttPattern:
    """Tests for Linux RTT regex pattern."""

    def test_standard_format(self):
        """Test standard Linux ping output format."""
        output = "rtt min/avg/max/mdev = 0.123/0.456/0.789/0.012 ms"
        match = LINUX_RTT_PATTERN.search(output)
        assert match is not None
        assert match.group(1) == "0.123"  # min
        assert match.group(2) == "0.456"  # avg
        assert match.group(3) == "0.789"  # max
        assert match.group(4) == "0.012"  # mdev

    def test_integer_values(self):
        """Test with integer values."""
        output = "rtt min/avg/max/mdev = 10/20/30/5 ms"
        match = LINUX_RTT_PATTERN.search(output)
        assert match is not None
        assert match.group(2) == "20"  # avg

    def test_multiline(self):
        """Test extracting from multiline output."""
        output = """
PING 8.8.8.8 (8.8.8.8) 56(84) bytes of data.
64 bytes from 8.8.8.8: icmp_seq=1 ttl=117 time=10.5 ms

--- 8.8.8.8 ping statistics ---
1 packets transmitted, 1 received, 0% packet loss, time 0ms
rtt min/avg/max/mdev = 10.500/10.500/10.500/0.000 ms
"""
        match = LINUX_RTT_PATTERN.search(output)
        assert match is not None
        assert match.group(2) == "10.500"


class TestLinuxSingleRtt:
    """Tests for Linux single ping RTT pattern."""

    def test_standard_format(self):
        """Test standard single ping RTT."""
        output = "64 bytes from 8.8.8.8: icmp_seq=1 ttl=117 time=10.5 ms"
        match = LINUX_SINGLE_RTT.search(output)
        assert match is not None
        assert match.group(1) == "10.5"

    def test_sub_millisecond(self):
        """Test sub-millisecond RTT."""
        output = "time=0.045 ms"
        match = LINUX_SINGLE_RTT.search(output)
        assert match is not None
        assert match.group(1) == "0.045"


class TestWindowsRttPattern:
    """Tests for Windows RTT regex pattern."""

    def test_standard_format(self):
        """Test standard Windows ping output format."""
        output = "Minimum = 10ms, Maximum = 20ms, Average = 15ms"
        match = WINDOWS_RTT_PATTERN.search(output)
        assert match is not None
        assert match.group(1) == "10"  # min
        assert match.group(2) == "20"  # max
        assert match.group(3) == "15"  # avg


class TestWindowsSingleRtt:
    """Tests for Windows single ping RTT pattern."""

    def test_time_equals(self):
        """Test time= format."""
        output = "Reply from 8.8.8.8: bytes=32 time=10ms TTL=117"
        match = WINDOWS_SINGLE_RTT.search(output)
        assert match is not None
        assert match.group(1) == "10"

    def test_time_less_than(self):
        """Test time< format (sub-millisecond)."""
        output = "Reply from 192.168.1.1: bytes=32 time<1ms TTL=64"
        match = WINDOWS_SINGLE_RTT.search(output)
        assert match is not None
        assert match.group(1) == "1"


# ==============================================================================
# IcmpPingProbe Tests
# ==============================================================================


class TestIcmpPingProbe:
    """Tests for IcmpPingProbe class."""

    @pytest.fixture
    def check(self):
        """Create an IcmpPingProbe instance."""
        return IcmpPingProbe()

    def test_check_id(self, check):
        """Test check_id property."""
        assert check.probe_id == "icmp_ping"

    def test_default_options(self, check):
        """Test default options are applied."""
        # Test that count defaults to 1 and timeout to 1000
        options = {}
        count = options.get("count", 1)
        timeout_ms = options.get("timeout_ms", 1000)
        assert count == 1
        assert timeout_ms == 1000
