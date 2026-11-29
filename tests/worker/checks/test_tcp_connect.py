# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for TCP Connect check implementation.

Tests cover:
- TcpConnectProbe class
- Successful connections
- Timeout handling
- Connection refused
- Network errors
- Missing port configuration
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hegemony_probe_net.tcp_connect import TcpConnectProbe

# ==============================================================================
# TcpConnectProbe Tests
# ==============================================================================


class TestTcpConnectProbe:
    """Tests for TcpConnectProbe class."""

    @pytest.fixture
    def check(self):
        """Create a TcpConnectProbe instance."""
        return TcpConnectProbe()

    def test_check_id(self, check):
        """Test check_id property."""
        assert check.probe_id == "tcp_connect"

    @pytest.mark.asyncio
    async def test_missing_port_returns_error(self, check):
        """Test that missing port returns config error."""
        result = await check.execute("192.168.1.1", {})

        assert result.ok is False
        assert result.error_kind == "config_error"
        assert "port is required" in result.error_detail

    @pytest.mark.asyncio
    async def test_successful_connection(self, check):
        """Test successful TCP connection."""
        mock_reader = MagicMock()
        mock_writer = MagicMock()
        mock_writer.close = MagicMock()
        mock_writer.wait_closed = AsyncMock()

        with patch("asyncio.wait_for") as mock_wait_for:
            mock_wait_for.return_value = (mock_reader, mock_writer)

            result = await check.execute("192.168.1.1", {"port": 22})

        assert result.ok is True
        assert "connect_ms" in result.metrics
        assert result.metrics["port"] == 22
        mock_writer.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_connection_timeout(self, check):
        """Test connection timeout handling."""
        with patch("asyncio.wait_for") as mock_wait_for:
            mock_wait_for.side_effect = TimeoutError()

            result = await check.execute("192.168.1.1", {"port": 22, "timeout_ms": 3000})

        assert result.ok is False
        assert result.error_kind == "timeout"
        assert "3000ms" in result.error_detail
        assert result.metrics["port"] == 22

    @pytest.mark.asyncio
    async def test_connection_refused(self, check):
        """Test connection refused handling."""
        with patch("asyncio.wait_for") as mock_wait_for:
            mock_wait_for.side_effect = ConnectionRefusedError()

            result = await check.execute("192.168.1.1", {"port": 8080})

        assert result.ok is False
        assert result.error_kind == "connection_refused"
        assert "8080" in result.error_detail

    @pytest.mark.asyncio
    async def test_network_unreachable(self, check):
        """Test network unreachable handling."""
        with patch("asyncio.wait_for") as mock_wait_for:
            mock_wait_for.side_effect = OSError("Network is unreachable")

            result = await check.execute("10.0.0.1", {"port": 22})

        assert result.ok is False
        assert result.error_kind == "network_unreachable"

    @pytest.mark.asyncio
    async def test_no_route_to_host(self, check):
        """Test no route to host handling."""
        with patch("asyncio.wait_for") as mock_wait_for:
            mock_wait_for.side_effect = OSError("No route to host")

            result = await check.execute("10.0.0.1", {"port": 22})

        assert result.ok is False
        assert result.error_kind == "no_route"

    @pytest.mark.asyncio
    async def test_host_is_down(self, check):
        """Test host is down handling."""
        with patch("asyncio.wait_for") as mock_wait_for:
            mock_wait_for.side_effect = OSError("Host is down")

            result = await check.execute("10.0.0.1", {"port": 22})

        assert result.ok is False
        assert result.error_kind == "host_down"

    @pytest.mark.asyncio
    async def test_dns_resolution_failure(self, check):
        """Test DNS resolution failure handling (falls through to network_error)."""
        with patch("asyncio.wait_for") as mock_wait_for:
            mock_wait_for.side_effect = OSError("Name or service not known")

            result = await check.execute("invalid.hostname.local", {"port": 22})

        assert result.ok is False
        assert result.error_kind == "network_error"  # No specific DNS handling

    @pytest.mark.asyncio
    async def test_generic_os_error(self, check):
        """Test generic OS error handling."""
        with patch("asyncio.wait_for") as mock_wait_for:
            mock_wait_for.side_effect = OSError("Some other error")

            result = await check.execute("10.0.0.1", {"port": 22})

        assert result.ok is False
        assert result.error_kind == "network_error"

    @pytest.mark.asyncio
    async def test_custom_timeout(self, check):
        """Test custom timeout is applied."""
        mock_reader = MagicMock()
        mock_writer = MagicMock()
        mock_writer.close = MagicMock()
        mock_writer.wait_closed = AsyncMock()

        with patch("asyncio.wait_for") as mock_wait_for:
            mock_wait_for.return_value = (mock_reader, mock_writer)

            await check.execute("192.168.1.1", {"port": 22, "timeout_ms": 10000})

            # Check that wait_for was called with 10 second timeout
            call_args = mock_wait_for.call_args
            assert call_args[1]["timeout"] == 10.0  # 10000ms = 10s

    @pytest.mark.asyncio
    async def test_default_timeout(self, check):
        """Test default timeout is 5000ms."""
        mock_reader = MagicMock()
        mock_writer = MagicMock()
        mock_writer.close = MagicMock()
        mock_writer.wait_closed = AsyncMock()

        with patch("asyncio.wait_for") as mock_wait_for:
            mock_wait_for.return_value = (mock_reader, mock_writer)

            await check.execute("192.168.1.1", {"port": 22})

            call_args = mock_wait_for.call_args
            assert call_args[1]["timeout"] == 5.0  # default 5000ms = 5s

    @pytest.mark.asyncio
    async def test_metrics_include_connect_time(self, check):
        """Test that metrics include connection time."""
        mock_reader = MagicMock()
        mock_writer = MagicMock()
        mock_writer.close = MagicMock()
        mock_writer.wait_closed = AsyncMock()

        with patch("asyncio.wait_for") as mock_wait_for:
            mock_wait_for.return_value = (mock_reader, mock_writer)

            result = await check.execute("192.168.1.1", {"port": 443})

        assert result.ok is True
        assert "connect_ms" in result.metrics
        assert isinstance(result.metrics["connect_ms"], float)
        assert result.metrics["connect_ms"] >= 0
