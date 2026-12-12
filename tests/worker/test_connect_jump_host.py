# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""services.connect() resolves the bastion block into the SDK spec.

The transport wheels receive only resolved values (container-sandbox.md#bastion-access-to-lab-devices): the host
resolves ``access_config.jump_host`` refs exactly like the ssh section and
hands the transport a ``JumpHostSpec`` — or ``None`` for a direct device.
"""

from __future__ import annotations

import pytest

_RESOLVED = {
    "device-user-ref": "admin",
    "device-pass-ref": "device-pw",
    "jump-user-ref": "jump",
    "jump-pass-ref": "bastion-pw",
    "jump-key-ref": "-----BEGIN KEY-----",
    "short-ref": "q7Z",
}


class _FakeTransport:
    # connect() refuses a transport that cannot check SSH host keys.
    supports_host_key_verifier = True
    captured: list = []

    def __init__(self, spec, **kwargs):
        type(self).captured.append(spec)


@pytest.fixture(autouse=True)
def connect_env(monkeypatch: pytest.MonkeyPatch, host_key_api):
    _FakeTransport.captured = []
    monkeypatch.setattr(
        "packages.core.transports.get_transport_class", lambda transport_id: _FakeTransport
    )
    monkeypatch.setattr(
        "apps.worker.template_resolver.get_run_org_context", lambda: ("org", "slug", "")
    )
    monkeypatch.setattr(
        "apps.worker.template_resolver.resolve_template_ref_sync",
        lambda ref, **kwargs: _RESOLVED.get(ref, ""),
    )


def _device(jump_host: dict | None = None) -> dict:
    access_config: dict = {
        "ssh": {
            "username_ref": "device-user-ref",
            "password_ref": "device-pass-ref",
            # A transport from another plugin; the fake says it checks host keys.
            "transport": "fake",
        }
    }
    if jump_host is not None:
        access_config["jump_host"] = jump_host
    return {"id": "lab-1", "mgmt_host": "172.20.30.11", "access_config": access_config}


def test_connect_builds_jump_host_spec() -> None:
    from apps.worker.step_handlers.services import WorkerHandlerServices

    WorkerHandlerServices().connect(
        _device(
            {
                "host": "dind",
                "port": 2222,
                "username_ref": "jump-user-ref",
                "password_ref": "jump-pass-ref",
            }
        )
    )

    spec = _FakeTransport.captured[0]
    assert spec.username == "admin"
    assert spec.password == "device-pw"
    assert spec.jump_host is not None
    assert spec.jump_host.host == "dind"
    assert spec.jump_host.port == 2222
    assert spec.jump_host.username == "jump"
    assert spec.jump_host.password == "bastion-pw"
    # Credential isolation starts at the spec: bastion and device credentials
    # live in separate fields, never merged.
    assert spec.jump_host.password != spec.password


def test_connect_without_jump_block_stays_direct() -> None:
    from apps.worker.step_handlers.services import WorkerHandlerServices

    WorkerHandlerServices().connect(_device())

    assert _FakeTransport.captured[0].jump_host is None


def test_connect_rejects_malformed_jump_block() -> None:
    from apps.worker.step_handlers.services import WorkerHandlerServices

    with pytest.raises(ValueError, match="jump_host requires a 'host'"):
        WorkerHandlerServices().connect(_device({"username": "jump", "password_ref": "x"}))


def test_connect_refuses_a_bastion_whose_username_resolves_to_nothing() -> None:
    """An unresolvable ref is a broken credential, not an absent one.

    The transport wheels read an empty JumpHostSpec field as "unset" and fall
    back on the worker's own environment — its local username, its ssh-agent —
    so the hop would authenticate as an account nobody configured for this
    device. Same guard shell_transport.open_shell_transport applies.
    """
    from apps.worker.step_handlers.services import WorkerHandlerServices

    with pytest.raises(ValueError, match="no resolvable username"):
        WorkerHandlerServices().connect(
            _device({"host": "dind", "username_ref": "missing", "password_ref": "jump-pass-ref"})
        )
    assert _FakeTransport.captured == []


def test_connect_refuses_a_bastion_with_no_resolvable_secret() -> None:
    from apps.worker.step_handlers.services import WorkerHandlerServices

    with pytest.raises(ValueError, match="neither a resolvable password nor"):
        WorkerHandlerServices().connect(
            _device(
                {
                    "host": "dind",
                    "username_ref": "jump-user-ref",
                    "password_ref": "missing",
                    "private_key_ref": "also-missing",
                }
            )
        )
    assert _FakeTransport.captured == []


def test_connect_accepts_a_private_key_only_bastion() -> None:
    """A key is a secret: the password_ref may legitimately be absent."""
    from apps.worker.step_handlers.services import WorkerHandlerServices

    WorkerHandlerServices().connect(
        _device(
            {
                "host": "dind",
                "username_ref": "jump-user-ref",
                "private_key_ref": "jump-key-ref",
            }
        )
    )

    jump = _FakeTransport.captured[0].jump_host
    assert jump.private_key == "-----BEGIN KEY-----"
    assert jump.password == ""


def test_connect_warns_that_a_device_private_key_ref_is_ignored(caplog) -> None:
    """The network-CLI transports authenticate with the password only.

    A key ref on the device is honoured by the shell transport alone, so a
    device that carries one still gets a password spec here — with a warning,
    so the operator is not left believing key login is in effect.
    """
    import logging

    from apps.worker.step_handlers.services import WorkerHandlerServices

    device = _device()
    device["access_config"]["ssh"]["private_key_ref"] = "jump-key-ref"

    with caplog.at_level(logging.WARNING, logger="apps.worker.step_handlers.services"):
        WorkerHandlerServices().connect(device)

    spec = _FakeTransport.captured[0]
    assert spec.password == "device-pw"
    assert "private_key_ref" in caplog.text


def test_connect_keeps_secret_stored_usernames_unregistered(monkeypatch) -> None:
    """Usernames resolved from secret() refs never join the redaction registry."""
    from apps.worker.secret_registry import (
        bind_step_secrets,
        current_step_secrets,
        install_resolver_observer,
        reset_step_secrets,
    )
    from apps.worker.step_handlers.services import WorkerHandlerServices
    from packages.core.templates import set_secret_observer
    from packages.core.templates.resolver import _notify_secret_resolved

    def fake_resolve(ref, **kwargs):
        # Every ref is a secret() lookup: the helper notifies the observer.
        value = _RESOLVED.get(ref, "")
        _notify_secret_resolved(value)
        return value

    monkeypatch.setattr("apps.worker.template_resolver.resolve_template_ref_sync", fake_resolve)
    install_resolver_observer()
    token = bind_step_secrets()
    try:
        WorkerHandlerServices().connect(
            _device(
                {
                    "host": "dind",
                    "username_ref": "jump-user-ref",
                    "password_ref": "jump-pass-ref",
                }
            )
        )
        registered = set(current_step_secrets() or ())
    finally:
        reset_step_secrets(token)
        set_secret_observer(None)
        install_resolver_observer()

    assert registered == {"device-pw", "bastion-pw"}


@pytest.mark.parametrize(
    ("device_flag", "jump_flag"),
    [(True, None), (None, True), (True, True), (None, None), ("true", "true")],
)
def test_connect_hands_each_hop_its_own_legacy_ssh_flag(device_flag, jump_flag) -> None:
    """The inventory's opt-in reaches the hop it names, and only that hop."""
    from apps.worker.step_handlers.services import WorkerHandlerServices

    jump: dict = {
        "host": "dind",
        "username_ref": "jump-user-ref",
        "password_ref": "jump-pass-ref",
    }
    if jump_flag is not None:
        jump["allow_legacy_ssh"] = jump_flag
    device = _device(jump)
    if device_flag is not None:
        device["access_config"]["ssh"]["allow_legacy_ssh"] = device_flag

    WorkerHandlerServices().connect(device)

    spec = _FakeTransport.captured[0]
    # Only a real boolean counts: text never turns weak SSH on.
    assert spec.allow_legacy_ssh is (device_flag is True)
    assert spec.jump_host.allow_legacy_ssh is (jump_flag is True)


@pytest.mark.parametrize(
    ("ssh", "jump_host", "message"),
    [
        (
            {"password_ref": "short-ref"},
            None,
            "device 172.20.30.11: access_config.ssh.password_ref",
        ),
        (
            {},
            None,
            "device 172.20.30.11: access_config.enable.password_ref",
        ),
        (
            {},
            {"host": "dind", "username_ref": "jump-user-ref", "password_ref": "short-ref"},
            "jump host dind: access_config.jump_host.password_ref",
        ),
    ],
    ids=["device-password", "enable-secret", "jump-password"],
)
def test_connect_refuses_a_credential_below_the_redaction_floor(ssh, jump_host, message) -> None:
    """A credential shorter than the redaction floor would stream in clear.

    connect() refuses it before the transport, the secret registry or the
    output sink sees it, and the error names the field, never the value.
    """
    from apps.worker.secret_registry import (
        bind_step_secrets,
        current_step_secrets,
        reset_step_secrets,
    )
    from apps.worker.step_handlers.services import WorkerHandlerServices

    device = _device(jump_host)
    device["access_config"]["ssh"].update(ssh)
    if not ssh:
        device["access_config"]["enable"] = {"password_ref": "short-ref"}
    token = bind_step_secrets()
    try:
        with pytest.raises(ValueError, match=message) as caught:
            WorkerHandlerServices().connect(device)
        registered = set(current_step_secrets() or ())
    finally:
        reset_step_secrets(token)

    assert "q7Z" not in str(caught.value)
    assert _FakeTransport.captured == []
    assert "q7Z" not in registered
