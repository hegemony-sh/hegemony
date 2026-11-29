# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for structured logging setup.

Tests cover:
- ContextInjectingJsonFormatter
- JSON output format
- Context injection from logging_ctx
"""

import json
import logging
from datetime import datetime

import pytest

from packages.core import logging_setup
from packages.core.logging_ctx import bind_log_context
from packages.core.logging_setup import (
    ContextInjectingJsonFormatter,
    set_log_redactor,
    setup_logging,
)

# ==============================================================================
# ContextInjectingJsonFormatter Tests
# ==============================================================================


class TestLogRedactor:
    """The installed redactor sees every payload; a failing one hides the text."""

    @pytest.fixture(autouse=True)
    def _restore(self):
        previous = logging_setup._payload_redactor
        yield
        set_log_redactor(previous)

    @staticmethod
    def _record(msg: str) -> logging.LogRecord:
        return logging.LogRecord("lib", logging.INFO, "x.py", 1, msg, None, None)

    def test_the_redactor_rewrites_the_payload(self):
        set_log_redactor(lambda payload: {**payload, "msg": payload["msg"].replace("pw", "**")})
        out = json.loads(ContextInjectingJsonFormatter().format(self._record("user pw")))
        assert out["msg"] == "user **"

    def test_a_failing_redactor_withholds_the_text(self):
        def broken(payload):
            raise ValueError("boom")

        set_log_redactor(broken)
        out = json.loads(ContextInjectingJsonFormatter().format(self._record("user pw")))
        assert out["msg"] == "log record withheld: redacting it failed"
        assert "pw" not in json.dumps(out)
        assert out["level"] == "INFO"

    @pytest.mark.parametrize(
        ("msg", "args", "expected"),
        [
            ("write: %r, cut %.4s", ("s3cret", "s3cret"), "write: '***', cut ***"),
            ("write: %(pw)r", ({"pw": "s3cret"},), "write: '***'"),
        ],
    )
    def test_arguments_are_redacted_before_they_are_formatted(self, msg, args, expected):
        """The format cannot escape or cut a value past the redactor."""
        set_log_redactor(lambda value: "***" if value == "s3cret" else value)
        record = logging.LogRecord("lib", logging.INFO, "x.py", 1, msg, args, None)

        out = json.loads(ContextInjectingJsonFormatter().format(record))

        assert out["msg"] == expected

    def test_a_redactor_failing_on_an_argument_withholds_the_text(self):
        def broken(value):
            raise ValueError("boom")

        set_log_redactor(broken)
        record = logging.LogRecord("lib", logging.INFO, "x.py", 1, "pw %s", ("s3cret",), None)

        out = json.loads(ContextInjectingJsonFormatter().format(record))

        assert out["msg"] == "log record withheld: redacting it failed"
        assert "s3cret" not in json.dumps(out)

    def test_without_a_redactor_the_payload_is_written_as_is(self):
        set_log_redactor(None)
        out = json.loads(ContextInjectingJsonFormatter().format(self._record("user pw")))
        assert out["msg"] == "user pw"


class TestContextInjectingJsonFormatter:
    """Tests for ContextInjectingJsonFormatter."""

    @pytest.fixture
    def formatter(self):
        """Create a formatter instance."""
        return ContextInjectingJsonFormatter()

    @pytest.fixture
    def log_record(self):
        """Create a basic log record."""
        return logging.LogRecord(
            name="test.logger",
            level=logging.INFO,
            pathname="test.py",
            lineno=42,
            msg="Test message",
            args=(),
            exc_info=None,
        )

    def test_format_returns_json(self, formatter, log_record):
        """Test that format returns valid JSON."""
        output = formatter.format(log_record)

        # Should be valid JSON
        payload = json.loads(output)
        assert isinstance(payload, dict)

    def test_format_includes_basic_fields(self, formatter, log_record):
        """Test that basic fields are included in output."""
        output = formatter.format(log_record)
        payload = json.loads(output)

        assert payload["level"] == "INFO"
        assert payload["logger"] == "test.logger"
        assert payload["msg"] == "Test message"
        assert "ts" in payload

    def test_format_timestamp_is_iso(self, formatter, log_record):
        """Test that timestamp is ISO format."""
        output = formatter.format(log_record)
        payload = json.loads(output)

        # Should be parseable as datetime
        ts = payload["ts"]
        datetime.fromisoformat(ts)  # Will raise if invalid

    def test_format_without_context(self, formatter, log_record):
        """Test that None context values are excluded."""
        output = formatter.format(log_record)
        payload = json.loads(output)

        # Context fields should not be present when None
        assert "run_id" not in payload
        assert "step_id" not in payload
        assert "step_run_id" not in payload
        assert "device_id" not in payload

    def test_format_with_context(self, formatter, log_record):
        """Test that context values are included when set."""
        with bind_log_context(run_id="ctx-run", step_id="ctx-step"):
            output = formatter.format(log_record)
            payload = json.loads(output)

        assert payload["run_id"] == "ctx-run"
        assert payload["step_id"] == "ctx-step"
        assert "step_run_id" not in payload  # Not set
        assert "device_id" not in payload  # Not set

    def test_format_with_all_context(self, formatter, log_record):
        """Test format with all context fields set."""
        with bind_log_context(
            run_id="run-1",
            step_id="step-2",
            step_run_id="sr-3",
            device_id="dev-4",
        ):
            output = formatter.format(log_record)
            payload = json.loads(output)

        assert payload["run_id"] == "run-1"
        assert payload["step_id"] == "step-2"
        assert payload["step_run_id"] == "sr-3"
        assert payload["device_id"] == "dev-4"

    def test_format_with_message_args(self, formatter):
        """Test format with message arguments."""
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="test.py",
            lineno=1,
            msg="Value is %d",
            args=(42,),
            exc_info=None,
        )

        output = formatter.format(record)
        payload = json.loads(output)

        assert payload["msg"] == "Value is 42"

    def test_format_with_exception(self, formatter, log_record):
        """Test that exception info is included."""
        try:
            raise ValueError("test error")
        except ValueError:
            import sys

            log_record.exc_info = sys.exc_info()

        output = formatter.format(log_record)
        payload = json.loads(output)

        assert "exc_info" in payload
        assert "ValueError" in payload["exc_info"]
        assert "test error" in payload["exc_info"]

    def test_format_includes_extra_fields(self, formatter, log_record):
        """Test that custom logger extras are preserved in JSON output."""
        recovered_at = datetime(2026, 6, 17, 15, 0, 0)
        log_record.provider_id = "git:demo"
        log_record.error_message = "Provider unavailable"
        log_record.safe_details = {
            "host": "git.example",
            "status_code": 503,
        }
        log_record.recovered_at = recovered_at

        output = formatter.format(log_record)
        payload = json.loads(output)

        assert payload["provider_id"] == "git:demo"
        assert payload["error_message"] == "Provider unavailable"
        assert payload["safe_details"] == {
            "host": "git.example",
            "status_code": 503,
        }
        assert payload["recovered_at"] == recovered_at.isoformat()

    def test_format_context_takes_precedence_over_extra_fields(self, formatter, log_record):
        """Test that bound correlation context wins over conflicting extra fields."""
        log_record.run_id = "extra-run"

        with bind_log_context(run_id="ctx-run"):
            output = formatter.format(log_record)
            payload = json.loads(output)

        assert payload["run_id"] == "ctx-run"

    def test_format_preserves_unicode(self, formatter):
        """Test that unicode characters are preserved."""
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="test.py",
            lineno=1,
            msg="Unicode: 你好 🚀 émojis",
            args=(),
            exc_info=None,
        )

        output = formatter.format(record)
        payload = json.loads(output)

        assert "你好" in payload["msg"]
        assert "🚀" in payload["msg"]

    def test_format_different_log_levels(self, formatter):
        """Test format with different log levels."""
        levels = [
            (logging.DEBUG, "DEBUG"),
            (logging.INFO, "INFO"),
            (logging.WARNING, "WARNING"),
            (logging.ERROR, "ERROR"),
            (logging.CRITICAL, "CRITICAL"),
        ]

        for level_num, level_name in levels:
            record = logging.LogRecord(
                name="test",
                level=level_num,
                pathname="test.py",
                lineno=1,
                msg="test",
                args=(),
                exc_info=None,
            )
            output = formatter.format(record)
            payload = json.loads(output)
            assert payload["level"] == level_name


# ==============================================================================
# setup_logging Tests
# ==============================================================================


class TestSetupLogging:
    """Tests for setup_logging function."""

    def test_setup_logging_configures_root_logger(self):
        """Test that setup_logging configures the root logger."""
        # Get root logger state before
        root = logging.getLogger()
        original_handlers = root.handlers.copy()
        original_level = root.level

        try:
            setup_logging(level="DEBUG")

            assert root.level == logging.DEBUG
            assert len(root.handlers) == 1
            assert isinstance(root.handlers[0], logging.StreamHandler)
            assert isinstance(root.handlers[0].formatter, ContextInjectingJsonFormatter)
        finally:
            # Restore original state
            root.handlers = original_handlers
            root.setLevel(original_level)

    def test_setup_logging_default_level(self):
        """Test that default level is INFO."""
        root = logging.getLogger()
        original_handlers = root.handlers.copy()
        original_level = root.level

        try:
            setup_logging()  # Default level
            assert root.level == logging.INFO
        finally:
            root.handlers = original_handlers
            root.setLevel(original_level)

    def test_setup_logging_reduces_third_party_noise(self):
        """Test that third-party loggers are set to WARNING."""
        root = logging.getLogger()
        original_handlers = root.handlers.copy()
        original_level = root.level

        try:
            setup_logging()

            assert logging.getLogger("httpx").level == logging.WARNING
            assert logging.getLogger("httpcore").level == logging.WARNING
            assert logging.getLogger("temporalio").level == logging.WARNING
            assert logging.getLogger("urllib3").level == logging.WARNING
        finally:
            root.handlers = original_handlers
            root.setLevel(original_level)

    @pytest.mark.parametrize("name", ["scrapli", "netmiko", "paramiko", "asyncssh"])
    def test_ssh_session_payloads_stay_out_of_a_debug_log(self, name, capsys):
        """At DEBUG the SSH libraries log what a session sends: secrets, link tokens."""
        root = logging.getLogger()
        original_handlers = root.handlers.copy()
        original_level = root.level
        child = logging.getLogger(f"{name}.channel")

        try:
            setup_logging(level="DEBUG")
            child.debug("write: 'copy http://h/api/dl/TOKEN/x flash:x'")
            child.info("connected")

            err = capsys.readouterr().err
            assert "TOKEN" not in err
            assert "connected" in err
            # The platform's own loggers still log at DEBUG.
            assert logging.getLogger("apps.worker").isEnabledFor(logging.DEBUG)
        finally:
            root.handlers = original_handlers
            root.setLevel(original_level)
            logging.getLogger(name).setLevel(logging.NOTSET)

    def test_ssh_loggers_follow_a_stricter_configured_level(self, capsys):
        """At ERROR, the SSH libraries' INFO and WARNING lines stay out too."""
        root = logging.getLogger()
        original_handlers = root.handlers.copy()
        original_level = root.level

        try:
            setup_logging(level="ERROR")
            logging.getLogger("netmiko").warning("netmiko warning")
            logging.getLogger("scrapli.channel").info("scrapli info")

            err = capsys.readouterr().err
            assert "netmiko warning" not in err
            assert "scrapli info" not in err
            assert logging.getLogger("asyncssh").level == logging.ERROR
        finally:
            root.handlers = original_handlers
            root.setLevel(original_level)
            for name in ("scrapli", "netmiko", "paramiko", "asyncssh"):
                logging.getLogger(name).setLevel(logging.NOTSET)

    def test_setup_logging_clears_existing_handlers(self):
        """Test that existing handlers are cleared."""
        root = logging.getLogger()
        original_handlers = root.handlers.copy()
        original_level = root.level

        try:
            # Add some dummy handlers
            root.addHandler(logging.NullHandler())
            root.addHandler(logging.NullHandler())
            assert len(root.handlers) >= 2

            setup_logging()

            # Should have exactly one handler after setup
            assert len(root.handlers) == 1
        finally:
            root.handlers = original_handlers
            root.setLevel(original_level)
