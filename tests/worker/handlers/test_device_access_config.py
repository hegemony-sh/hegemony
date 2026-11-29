# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Worker device access-config helper tests."""

import pytest

from apps.worker.step_handlers.credentials import _resolve_device_credentials


def test_resolve_device_credentials_reads_nested_access_config() -> None:
    """SSH handlers resolve refs from device.access_config, not device root fields."""
    device = {
        "id": "device-1",
        "name": "edge-1",
        "access_config": {
            "ssh": {
                "username_ref": "{{ secret('vault://edge/user') }}",
                "password_ref": "{{ secret('vault://edge/pass') }}",
            },
            "enable": {
                "password_ref": "{{ secret('vault://edge/enable') }}",
            },
        },
    }

    assert _resolve_device_credentials(device) == (
        "{{ secret('vault://edge/user') }}",
        "{{ secret('vault://edge/pass') }}",
        "{{ secret('vault://edge/enable') }}",
    )


def test_resolve_device_credentials_rejects_legacy_flat_root_refs() -> None:
    """Legacy root credential fields are not a supported worker contract."""
    device = {
        "id": "device-1",
        "ssh_username_ref": "{{ secret('vault://edge/user') }}",
        "ssh_password_ref": "{{ secret('vault://edge/pass') }}",
    }

    with pytest.raises(ValueError, match=r"access_config\.ssh\.username_ref"):
        _resolve_device_credentials(device)


def test_resolve_device_credentials_allows_missing_enable_ref() -> None:
    """Enable access is optional and remains protocol/platform-specific."""
    device = {
        "access_config": {
            "ssh": {
                "username_ref": "{{ secret('vault://edge/user') }}",
                "password_ref": "{{ secret('vault://edge/pass') }}",
            }
        }
    }

    assert _resolve_device_credentials(device) == (
        "{{ secret('vault://edge/user') }}",
        "{{ secret('vault://edge/pass') }}",
        None,
    )


def test_resolve_device_credentials_refuses_env_and_file_refs() -> None:
    """Device refs are org content: env()/file() fail with a clear message."""
    for ref in ("{{ env('SSH_USER') }}", "{{ file('ssh_user') }}"):
        device = {
            "access_config": {
                "ssh": {
                    "username_ref": ref,
                    "password_ref": "{{ secret('vault://edge/pass') }}",
                }
            }
        }

        with pytest.raises(ValueError, match=r"only available in platform configuration"):
            _resolve_device_credentials(device)


# ── Jump host (bastion) block ────────────────────────────────────────────────


def test_resolve_jump_host_refs_absent_means_direct() -> None:
    from apps.worker.step_handlers.credentials import _resolve_jump_host_refs

    assert _resolve_jump_host_refs({"access_config": {"ssh": {}}}) is None
    assert _resolve_jump_host_refs({}) is None


def test_resolve_jump_host_refs_reads_full_block() -> None:
    from apps.worker.step_handlers.credentials import _resolve_jump_host_refs

    refs = _resolve_jump_host_refs(
        {
            "access_config": {
                "jump_host": {
                    "host": "dind",
                    "port": 2222,
                    "username_ref": "{{ secret('vault://lab/bastion/username') }}",
                    "password_ref": "{{ secret('vault://lab/bastion/password') }}",
                }
            }
        }
    )

    assert refs is not None
    assert refs.host == "dind"
    assert refs.port == 2222
    assert refs.username_ref == "{{ secret('vault://lab/bastion/username') }}"
    assert refs.password_ref == "{{ secret('vault://lab/bastion/password') }}"
    assert refs.private_key_ref is None


def test_resolve_jump_host_refs_accepts_plain_username_and_default_port() -> None:
    from apps.worker.step_handlers.credentials import _resolve_jump_host_refs

    refs = _resolve_jump_host_refs(
        {
            "access_config": {
                "jump_host": {
                    "host": "bastion.example.net",
                    "username": "jump",
                    "private_key_ref": "{{ secret('vault://lab/bastion/key') }}",
                }
            }
        }
    )

    assert refs is not None
    assert refs.port == 22
    assert refs.username_ref == "jump"
    assert refs.password_ref is None
    assert refs.private_key_ref == "{{ secret('vault://lab/bastion/key') }}"


def test_resolve_jump_host_refs_rejects_malformed_blocks() -> None:
    """A declared-but-broken bastion must fail, never silently connect direct."""
    from apps.worker.step_handlers.credentials import _resolve_jump_host_refs

    with pytest.raises(ValueError, match="requires a 'host'"):
        _resolve_jump_host_refs({"access_config": {"jump_host": {"port": 22}}})
    # bool is an int subclass, so without its own guard `port: true` would
    # resolve to port 1 and this suite would stay green; 0 and 65536 pin the
    # range check the same way.
    for bad_port in ("22", True, 0, 65536):
        with pytest.raises(ValueError, match="port"):
            _resolve_jump_host_refs(
                {"access_config": {"jump_host": {"host": "h", "port": bad_port, "username": "j"}}}
            )
    with pytest.raises(ValueError, match="must be an object"):
        _resolve_jump_host_refs({"access_config": {"jump_host": "dind"}})
    with pytest.raises(ValueError, match="password_ref' or 'private_key_ref"):
        _resolve_jump_host_refs(
            {"access_config": {"jump_host": {"host": "dind", "username": "jump"}}}
        )
