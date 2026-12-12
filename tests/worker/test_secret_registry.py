# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Step-scoped secret registry: registration, redaction, and resolver feed.

Pins the flow-wide redaction contract: every secret the platform resolves
during a step (device/enable/bastion credentials, ``secret()``/``file()``
template resolutions) registers in a per-step set, and the redaction
helpers strip those values from progress messages, attrs, and evidence
artifacts. Only used secrets are covered — operator-typed literals are out
of scope by design.
"""

import asyncio
import json
import logging
import sys
from typing import Any, cast

import pytest

from apps.worker.secret_registry import (
    CREDENTIAL_MIN_CHARS,
    REDACT_MIN_CHARS,
    REDACTED,
    bind_step_secrets,
    current_step_secrets,
    install_log_redaction,
    install_resolver_observer,
    redact_artifact,
    redact_json,
    redact_text,
    register_step_secrets,
    require_credential_length,
    reset_step_secrets,
    secret_paths,
)


class TestRegistryLifecycle:
    def test_register_outside_binding_is_a_noop(self):
        assert current_step_secrets() is None
        register_step_secrets("hunter2")  # must not raise
        assert current_step_secrets() is None

    def test_bind_register_reset(self):
        token = bind_step_secrets()
        try:
            register_step_secrets("hunter2", "s3cretkey", None, "")
            assert current_step_secrets() == {"hunter2", "s3cretkey"}
        finally:
            reset_step_secrets(token)
        assert current_step_secrets() is None

    def test_short_values_dropped_with_warning(self, caplog):
        token = bind_step_secrets()
        try:
            with caplog.at_level(logging.WARNING, logger="apps.worker.secret_registry"):
                register_step_secrets("ab")
            assert current_step_secrets() == set()
            assert any("will not be redacted" in r.getMessage() for r in caplog.records)
        finally:
            reset_step_secrets(token)

    async def test_concurrent_steps_keep_separate_sets(self):
        async def _step(value: str) -> set:
            token = bind_step_secrets()
            try:
                register_step_secrets(value)
                await asyncio.sleep(0)
                return set(current_step_secrets() or ())
            finally:
                reset_step_secrets(token)

        first, second = await asyncio.gather(_step("aaaa-secret"), _step("bbbb-secret"))
        assert first == {"aaaa-secret"}
        assert second == {"bbbb-secret"}

    async def test_to_thread_registers_into_the_step_set(self):
        token = bind_step_secrets()
        try:
            await asyncio.to_thread(register_step_secrets, "thread-secret")
            assert current_step_secrets() == {"thread-secret"}
        finally:
            reset_step_secrets(token)


class TestCredentialLength:
    """Connection credentials never fall below the redaction floor (issue #12)."""

    def test_the_credential_minimum_is_the_redaction_floor(self):
        assert CREDENTIAL_MIN_CHARS == REDACT_MIN_CHARS

    def test_a_credential_at_the_minimum_and_unset_ones_pass(self):
        require_credential_length(
            "device r1",
            {
                "access_config.ssh.password_ref": "x" * CREDENTIAL_MIN_CHARS,
                "access_config.enable.password_ref": "",
                "access_config.ssh.private_key_ref": None,
            },
        )

    def test_a_short_credential_is_refused_without_its_value(self):
        with pytest.raises(ValueError) as caught:
            require_credential_length(
                "jump host bastion",
                {
                    "access_config.jump_host.password_ref": "q7Z",
                    "access_config.jump_host.private_key_ref": "long-enough-key",
                },
            )
        message = str(caught.value)
        assert message.startswith("jump host bastion: access_config.jump_host.password_ref ")
        assert "private_key_ref" not in message
        assert "q7Z" not in message


class TestRedactionHelpers:
    def test_redact_text_longest_first(self):
        secrets = {"hunter2", "hunter2-extended"}
        assert (
            redact_text("a hunter2-extended and hunter2 end", secrets)
            == f"a {REDACTED} and {REDACTED} end"
        )

    def test_redact_text_empty_inputs(self):
        assert redact_text("", {"hunter2"}) == ""
        assert redact_text("text", set()) == "text"

    def test_redact_json_recurses(self):
        value = {
            "output": "pw hunter2",
            "nested": {"lines": ["ok", "echo hunter2"]},
            "count": 3,
        }
        redacted = redact_json(value, {"hunter2"})
        assert redacted == {
            "output": f"pw {REDACTED}",
            "nested": {"lines": ["ok", f"echo {REDACTED}"]},
            "count": 3,
        }

    def test_secret_paths_name_where_redaction_applies(self):
        value = {
            "stdout": "pw hunter2",
            "clean": "ok",
            "items": [{"v": "ok"}, {"v": "hunter2!"}],
            "hunter2": 1,
            "n": 3,
        }
        assert secret_paths(value, {"hunter2"}, "output") == [
            "output.stdout",
            "output.items[1].v",
            f"output.{REDACTED}",
        ]
        assert secret_paths("hunter2", {"hunter2"}, "summary") == ["summary"]
        assert secret_paths(value, set(), "output") == []
        assert secret_paths(None, {"hunter2"}, "error") == []

    def test_redact_json_redacts_keys(self):
        value = {"tokens": {"hunter2": "ok", "key-hunter2-x": 1, 7: "hunter2"}}
        assert redact_json(value, {"hunter2"}) == {
            "tokens": {REDACTED: "ok", f"key-{REDACTED}-x": 1, 7: REDACTED}
        }

    def test_redact_json_merges_keys_that_redact_alike(self):
        """Losing an entry beats showing the secret: the later value wins."""
        value = {"hunter2": "first", "s3cret": "second"}
        assert redact_json(value, {"hunter2", "s3cret"}) == {REDACTED: "second"}

    def test_redact_artifact_covers_name_text_and_json(self):
        artifact = {
            "kind": "cli_output",
            "name": "Install: hunter2-host",
            "content_text": "password hunter2\nok",
            "content_json": {"transcript": "hunter2", "success": True},
            "device_id": "d-1",
        }
        redacted = redact_artifact(artifact, {"hunter2"})
        assert redacted["name"] == f"Install: {REDACTED}-host"
        assert redacted["content_text"] == f"password {REDACTED}\nok"
        assert redacted["content_json"] == {"transcript": REDACTED, "success": True}
        assert redacted["device_id"] == "d-1"
        # The original artifact is untouched.
        assert artifact["content_text"] == "password hunter2\nok"

    def test_redact_artifact_without_secrets_returns_artifact(self):
        artifact = {"content_text": "anything"}
        assert redact_artifact(artifact, set()) is artifact


@pytest.fixture
def log_redaction():
    from packages.core import logging_setup

    previous = logging_setup._payload_redactor
    install_log_redaction()
    yield
    logging_setup.set_log_redactor(previous)


def _formatted(name: str, msg: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
    from packages.core.logging_setup import ContextInjectingJsonFormatter

    record = logging.getLogger(name).makeRecord(
        name,
        logging.INFO,
        __file__,
        1,
        msg,
        args,
        kwargs.get("exc_info"),
        extra=kwargs.get("extra"),
    )
    return json.loads(ContextInjectingJsonFormatter().format(record))


@pytest.mark.usefixtures("log_redaction")
class TestLogRedaction:
    """The worker's log masks the executing step's resolved secrets, whoever logs them."""

    def test_library_command_lines_reaching_the_worker_log_are_masked(self, capsys):
        # scrapli and asyncssh log each command they send at INFO.
        from packages.core.logging_setup import setup_logging

        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        token = bind_step_secrets()
        try:
            setup_logging("INFO")
            register_step_secrets("Hunter2-secret")
            logging.getLogger("scrapli.channel").info(
                "sending channel input: %s", "username admin secret 0 Hunter2-secret"
            )
            logging.getLogger("asyncssh").info("  Command: %s", "echo Hunter2-secret")
        finally:
            reset_step_secrets(token)
            root.handlers = handlers
            root.setLevel(level)

        err = capsys.readouterr().err
        assert "Hunter2-secret" not in err
        assert err.count(REDACTED) == 2

    def test_extra_fields_and_exception_text_are_masked(self):
        token = bind_step_secrets()
        try:
            register_step_secrets("s3cr3t-value")
            try:
                raise RuntimeError("login failed for s3cr3t-value")
            except RuntimeError:
                payload = _formatted(
                    "apps.worker",
                    "failed",
                    exc_info=sys.exc_info(),
                    extra={"line": "x s3cr3t-value"},
                )
        finally:
            reset_step_secrets(token)
        assert "s3cr3t-value" not in json.dumps(payload)
        assert payload["line"] == f"x {REDACTED}"
        assert REDACTED in payload["exc_info"]

    def test_scrapli_writing_a_secret_with_a_backslash_is_masked(self, capsys):
        # scrapli's channel logs "write: %r": repr() doubles the backslash, so
        # the logged text is not the secret as registered.
        from unittest.mock import MagicMock

        from scrapli.channel.base_channel import BaseChannelArgs
        from scrapli.channel.sync_channel import Channel

        from packages.core.logging_setup import setup_logging

        transport = MagicMock()
        transport._base_transport_args.host = "192.0.2.1"
        transport._base_transport_args.port = 22
        transport._base_transport_args.logging_uid = ""
        channel = Channel(transport, BaseChannelArgs())
        secret = r"review\secret-value"
        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        token = bind_step_secrets()
        try:
            setup_logging("DEBUG")
            # setup_logging keeps the SSH libraries at INFO; masking is the net
            # for whoever turns one back to DEBUG.
            logging.getLogger("scrapli").setLevel(logging.DEBUG)
            register_step_secrets(secret)
            channel.write(f"enable secret {secret}")
        finally:
            reset_step_secrets(token)
            root.handlers = handlers
            root.setLevel(level)
            logging.getLogger("scrapli").setLevel(logging.NOTSET)

        [line] = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
        assert line["logger"] == "scrapli.channel"
        assert line["msg"] == f"write: 'enable secret {REDACTED}'"
        transport.write.assert_called_once_with(channel_input=f"enable secret {secret}".encode())

    @pytest.mark.parametrize(
        "quote",
        [repr, json.dumps, lambda value: repr(value.encode())],
        ids=["repr", "json", "bytes"],
    )
    def test_a_secret_quoted_in_exception_text_is_masked(self, quote):
        secret = 'pa"ss\\wörd'
        token = bind_step_secrets()
        try:
            register_step_secrets(secret)
            try:
                raise RuntimeError(f"device said {quote(secret)}")
            except RuntimeError:
                payload = _formatted("netmiko", "failed", exc_info=sys.exc_info())
        finally:
            reset_step_secrets(token)
        assert REDACTED in payload["exc_info"]
        for escaped in (secret, repr(secret)[1:-1], json.dumps(secret)[1:-1]):
            assert escaped not in payload["exc_info"]

    def test_a_secret_in_bytes_arguments_is_masked(self):
        token = bind_step_secrets()
        try:
            register_step_secrets("Hunter2-secret")
            payload = _formatted("paramiko", "sent %r", b"enable Hunter2-secret\n")
        finally:
            reset_step_secrets(token)
        assert payload["msg"] == f"sent b'enable {REDACTED}\\n'"

    def test_a_literal_the_platform_did_not_resolve_stays(self):
        # Only used secrets are covered: a password typed into a command is text.
        token = bind_step_secrets()
        try:
            register_step_secrets("resolved-pass")
            payload = _formatted("scrapli.channel", "input: %s", "secret 0 typed-in-clear")
        finally:
            reset_step_secrets(token)
        assert payload["msg"] == "input: secret 0 typed-in-clear"

    def test_records_outside_a_step_are_untouched(self):
        payload = _formatted("apps.worker", "starting with %s", "Hunter2-secret")
        assert payload["msg"] == "starting with Hunter2-secret"


class TestResolverObserver:
    def test_secret_and_file_resolutions_register(self):
        """The core template helpers feed resolved values into the registry."""
        from apps.worker.secret_registry import install_resolver_observer
        from packages.core.templates import create_jinja_env, set_secret_observer

        class _Resolver:
            variables: dict = {}

            def resolve_dynamic(self, backend_tag, path, key):
                return "vault-secret-value"

            def resolve_file(self, filename):
                return "file-secret-value"

            def resolve_env(self, var_name, default=None):
                return "env-config-value"

        install_resolver_observer()
        token = bind_step_secrets()
        try:
            env = create_jinja_env(cast(Any, _Resolver()))
            env.from_string("{{ secret('vault://orgs/default/secrets/db/pw') }}").render()
            env.from_string("{{ file('vault_token') }}").render()
            env.from_string("{{ env('SOME_VAR') }}").render()
            registered = set(current_step_secrets() or ())
        finally:
            reset_step_secrets(token)
            set_secret_observer(None)

        assert registered == {"vault-secret-value", "file-secret-value"}
        # env() is infrastructure configuration, never registered.
        assert "env-config-value" not in registered

    def test_suppressed_resolutions_do_not_register(self):
        """A value resolved under secret_observer_suppressed() stays out of the set."""
        from packages.core.templates import (
            create_jinja_env,
            secret_observer_suppressed,
            set_secret_observer,
        )

        class _Resolver:
            variables: dict = {}

            def resolve_dynamic(self, backend_tag, path, key):
                return f"value-of-{key}"

        install_resolver_observer()
        token = bind_step_secrets()
        try:
            env = create_jinja_env(cast(Any, _Resolver()))
            with secret_observer_suppressed():
                rendered = env.from_string(
                    "{{ secret('vault://orgs/default/secrets/lab/user') }}"
                ).render()
            env.from_string("{{ secret('vault://orgs/default/secrets/lab/pass') }}").render()
            registered = set(current_step_secrets() or ())
        finally:
            reset_step_secrets(token)
            set_secret_observer(None)

        assert rendered == "value-of-user"
        # Suppression ends with the block: the next resolution registers.
        assert registered == {"value-of-pass"}

    def test_observer_failure_never_breaks_resolution(self):
        from packages.core.templates import create_jinja_env, set_secret_observer

        class _Resolver:
            variables: dict = {}

            def resolve_dynamic(self, backend_tag, path, key):
                return "the-value"

        def _boom(value):
            raise RuntimeError("observer broken")

        set_secret_observer(_boom)
        try:
            env = create_jinja_env(cast(Any, _Resolver()))
            rendered = env.from_string("{{ secret('vault://orgs/default/secrets/x/y') }}").render()
        finally:
            set_secret_observer(None)
        assert rendered == "the-value"


class TestSinkRegistryMerge:
    async def test_sink_redacts_registry_values(self):
        """build_output_sink folds registry secrets into its redact set."""
        from apps.worker.output_sink import (
            build_output_sink,
            reset_step_emit_progress,
            set_step_emit_progress,
        )

        events: list[str] = []

        async def _record(message, device_id, attrs):
            events.append(message)
            return True

        emit_tokens = set_step_emit_progress(_record)
        secrets_token = bind_step_secrets()
        try:
            register_step_secrets("template-secret")
            sink = build_output_sink(device_name="sw1")
            assert sink is not None
            await sink.push("value is template-secret here")
            await sink.flush()
        finally:
            reset_step_secrets(secrets_token)
            reset_step_emit_progress(emit_tokens)

        assert events == [f"value is {REDACTED} here"]

    def test_floor_constant_shared_with_sink(self):
        from apps.worker.output_sink import REDACT_MIN_CHARS as SINK_FLOOR

        assert SINK_FLOOR == REDACT_MIN_CHARS


class TestConfigResolutionRegistersSecrets:
    """Secrets resolved from step config run on the blocking pool and must still register.

    ``resolve_step_templates`` offloads any value carrying ``secret()``
    to a dedicated executor. The step's registry is a contextvar, so the thread
    only sees it when the caller's context is copied across; without that copy
    every config-resolved secret would reach the Logs tab and evidence unredacted.
    """

    async def test_secret_from_step_config_lands_in_the_step_set(self, monkeypatch):
        from apps.worker import template_resolver
        from packages.core.templates import set_secret_observer
        from packages.core.templates.resolver import TemplateResolver

        class _Backend:
            def read(self, path):
                return {"pass": "config-secret-value"} if path == "orgs/acme/db" else None

        async def _fake_get_template_resolver(**_kwargs):
            return TemplateResolver(backends={"fake": _Backend()})

        monkeypatch.setattr(
            "apps.worker.template_resolver.get_template_resolver", _fake_get_template_resolver
        )
        install_resolver_observer()

        token = bind_step_secrets()
        try:
            config, _ = await template_resolver.resolve_step_templates(
                {"env": {"PGPASSWORD": "{{ secret('fake://orgs/acme/db/pass') }}"}},
                {},
                run_id="run-1",
                step_id="step-1",
            )
            assert config["env"]["PGPASSWORD"] == "config-secret-value"
            assert current_step_secrets() == {"config-secret-value"}
        finally:
            reset_step_secrets(token)
            set_secret_observer(None)


@pytest.mark.usefixtures("log_redaction")
class TestExecutorThreads:
    """A library logging from the loop's default executor is masked like the step itself."""

    def test_netmiko_reading_a_secret_back_in_its_executor_thread_is_masked(
        self, capsys, monkeypatch
    ):
        # netmiko's transport offloads with loop.run_in_executor(None, ...),
        # and BaseConnection.read_channel logs what it read at DEBUG.
        from functools import partial
        from unittest.mock import MagicMock

        from netmiko.base_connection import BaseConnection

        from apps.worker.secret_registry import StepContextExecutor
        from hegemony_step_sdk.transports import DeviceConnectionSpec
        from hegemony_transport_netmiko.transport import SSHTransport
        from packages.core.logging_setup import setup_logging

        secret = "Hunter2-enable"
        connection = MagicMock()
        connection.channel.read_channel.return_value = f"enable secret {secret}"
        connection.disable_lf_normalization = True
        connection.ansi_escape_codes = False
        connection.session_log = None
        connection._read_buffer = ""
        connection.read_channel = partial(BaseConnection.read_channel, connection)
        transport = SSHTransport(DeviceConnectionSpec(host="192.0.2.1", username="admin"))
        # Only the device I/O is stood in.
        monkeypatch.setattr(transport, "_connect_device", lambda: connection)

        async def step():
            asyncio.get_running_loop().set_default_executor(StepContextExecutor())
            token = bind_step_secrets()
            try:
                register_step_secrets(secret)
                return await transport.execute_commands([""])
            finally:
                reset_step_secrets(token)

        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        try:
            setup_logging("DEBUG")
            # setup_logging keeps the SSH libraries at INFO; masking is the net
            # for whoever turns one back to DEBUG.
            logging.getLogger("netmiko").setLevel(logging.DEBUG)
            [result] = asyncio.run(step())
        finally:
            root.handlers = handlers
            root.setLevel(level)
            logging.getLogger("netmiko").setLevel(logging.NOTSET)

        assert result.output == f"enable secret {secret}"
        lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
        [read] = [line for line in lines if line["logger"] == "netmiko"]
        assert read["msg"] == f"read_channel: enable secret {REDACTED}"
        assert secret not in json.dumps(lines)

    def test_the_worker_loop_runs_offloaded_calls_in_the_callers_context(self, monkeypatch):
        import contextvars

        import apps.worker.run as worker_run

        marker: contextvars.ContextVar[str | None] = contextvars.ContextVar("marker", default=None)
        seen: list[str | None] = []

        async def run_worker():
            marker.set("step-1")
            seen.append(await asyncio.get_running_loop().run_in_executor(None, marker.get))

        monkeypatch.setattr(worker_run, "run_worker", run_worker)

        asyncio.run(worker_run.run_with_signal_handling())

        assert seen == ["step-1"]


class TestMultiLineSecrets:
    """A multi-line secret also masks line by line: output does not always
    hold it whole (a step cuts long output at a line end, a device echoes it
    with other line endings or indentation)."""

    # Split so the source holds no PEM key block for secret scanners to flag;
    # the body is random base64, not a key.
    PEM = (
        "-----BEGIN OPENSSH " + "PRIVATE KEY-----\n"
        "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW\n"
        "QyNTUxOQAAACDx2wHZsCgaFBsPq1IuqWbS5xAT8qvJb1j3vJm0b5ZB1QAAAJjQzXW00M11\n"
        "Qw==\n"
        "-----END OPENSSH " + "PRIVATE KEY-----\n"
    )

    def test_each_long_line_registers_on_its_own(self):
        token = bind_step_secrets()
        try:
            register_step_secrets(self.PEM)
            registered = current_step_secrets() or set()
        finally:
            reset_step_secrets(token)
        lines = [line for line in self.PEM.splitlines() if len(line) >= 8]
        assert registered == {self.PEM, *lines}
        # A line below the floor (the key's short last line) is not masked
        # everywhere it appears.
        assert "Qw==" not in registered

    def test_output_cut_between_lines_is_still_masked(self):
        token = bind_step_secrets()
        try:
            register_step_secrets(self.PEM)
            secrets = set(current_step_secrets() or ())
        finally:
            reset_step_secrets(token)
        # The first two lines of the key, as a step that cut its output at a
        # line end would hand them over.
        cut = "key:\n" + "".join(self.PEM.splitlines(keepends=True)[:2])
        redacted = redact_text(cut, secrets)
        assert "b3BlbnNzaC1rZXktdjEAAAAABG5vbmU" not in redacted
        # The whole value still redacts as one marker.
        assert redact_text(f"x {self.PEM} y", secrets) == f"x {REDACTED} y"

    def test_other_line_endings_and_indentation_are_masked(self):
        token = bind_step_secrets()
        try:
            register_step_secrets(
                '{\n  "type": "service_account",\n  "private_key": "abc123xyz"\n}'
            )
            secrets = set(current_step_secrets() or ())
        finally:
            reset_step_secrets(token)
        echoed = '{\r\n    "type": "service_account",\r\n    "private_key": "abc123xyz"\r\n}'
        redacted = redact_text(echoed, secrets)
        assert "abc123xyz" not in redacted
        # Lines below the floor ("{", "}") stay as they were.
        assert redacted.startswith("{") and redacted.endswith("}")

    def test_single_line_values_register_only_whole(self):
        token = bind_step_secrets()
        try:
            register_step_secrets("hunter2-extended")
            assert current_step_secrets() == {"hunter2-extended"}
        finally:
            reset_step_secrets(token)
