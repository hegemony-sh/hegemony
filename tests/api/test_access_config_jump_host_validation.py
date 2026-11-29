# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Inventory access-config validation preserves the jump_host (bastion) scope.

Regression guard for the cross-boundary gap that broke lab device access:
providers merge a default ``jump_host`` block into every device, but the
platform validator dropped every key it did not know about, so the stored
device carried no bastion hop and the worker connected directly to lab
addresses it can no longer route to (docs/architecture/container-sandbox.md).
"""

from __future__ import annotations

import pytest

from apps.api.services.inventory.errors import InventoryProviderError
from apps.api.services.inventory.validation import (
    merge_access_config,
    validate_access_config,
)


def _validate(access_config: dict, *, allow_raw_literals: bool = False) -> dict:
    return validate_access_config(
        access_config,
        provider_id="p1",
        provider_type="git",
        operation="query_devices",
        allow_raw_literals=allow_raw_literals,
    )


_JUMP_HOST = {
    "host": "dind",
    "port": 2222,
    "username_ref": "{{ secret('vault://orgs/default/secrets/meridian/lab/bastion/username') }}",
    "password_ref": "{{ secret('vault://orgs/default/secrets/meridian/lab/bastion/password') }}",
}


def test_validate_preserves_jump_host_refs_and_literals() -> None:
    out = _validate(
        {
            "ssh": {
                "username_ref": "{{ secret('vault://x/u') }}",
                "password_ref": "{{ secret('vault://x/p') }}",
            },
            "jump_host": _JUMP_HOST,
        },
    )
    assert out["ssh"]["username_ref"] == "{{ secret('vault://x/u') }}"
    # The whole bastion block survives — refs and the host/port literals.
    assert out["jump_host"]["host"] == "dind"
    assert out["jump_host"]["port"] == 2222
    assert out["jump_host"]["username_ref"] == _JUMP_HOST["username_ref"]
    assert out["jump_host"]["password_ref"] == _JUMP_HOST["password_ref"]


def test_jump_host_private_key_ref_is_preserved() -> None:
    out = _validate(
        {
            "jump_host": {
                "host": "bastion.example",
                "username_ref": "{{ secret('vault://x/ju') }}",
                "private_key_ref": "{{ secret('vault://x/jk') }}",
            }
        },
    )
    assert out["jump_host"]["private_key_ref"] == "{{ secret('vault://x/jk') }}"
    assert "password_ref" not in out["jump_host"]


def test_jump_host_ref_must_be_a_protected_template() -> None:
    # A raw literal credential in a bastion ref fails closed, exactly like ssh.
    with pytest.raises(InventoryProviderError, match="jump_host.username_ref"):
        _validate({"jump_host": {"host": "dind", "username_ref": "plain-user"}})


def test_a_numeric_string_port_is_carried_as_an_int() -> None:
    # These blocks come from YAML provider descriptors and JSON request
    # bodies, where `port: "2222"` is a natural thing to write. Dropping it
    # silently left the hop on the default 22 — the connection then fails, or
    # worse succeeds against an unintended service, with nothing anywhere
    # naming the port as the cause.
    out = _validate(
        {
            "jump_host": {
                "host": "dind",
                "port": "2222",  # string, not an int
                "username_ref": "{{ secret('vault://x/ju') }}",
                "password_ref": "{{ secret('vault://x/jp') }}",
            }
        },
    )
    assert out["jump_host"]["host"] == "dind"
    assert out["jump_host"]["port"] == 2222
    assert isinstance(out["jump_host"]["port"], int)


@pytest.mark.parametrize("port", ["", "  ", "ssh", "22.5", 0, -1, 65536, 99999, True, False, None])
def test_an_unusable_port_is_dropped_not_carried(port: object) -> None:
    # Anything that is not a port in range falls back to the default rather
    # than reaching the worker as nonsense. `True` is excluded explicitly:
    # bool is an int subclass, and `port: true` must not become port 1.
    out = _validate(
        {
            "jump_host": {
                "host": "dind",
                "port": port,
                "username_ref": "{{ secret('vault://x/ju') }}",
                "password_ref": "{{ secret('vault://x/jp') }}",
            }
        },
    )
    assert out["jump_host"]["host"] == "dind"
    assert "port" not in out["jump_host"]


def test_boundary_ports_are_accepted() -> None:
    for value in (1, 65535, "1", "65535", " 2222 "):
        out = _validate(
            {
                "jump_host": {
                    "host": "dind",
                    "port": value,
                    "username_ref": "{{ secret('vault://x/ju') }}",
                }
            },
        )
        assert out["jump_host"]["port"] == int(str(value).strip()), value


def test_default_jump_host_survives_the_merge() -> None:
    # The demo shape: device file carries only ssh; the provider default
    # supplies the shared bastion. The merged result must keep jump_host.
    merged = merge_access_config(
        {"ssh": {"username_ref": "{{ secret('vault://d/u') }}"}},
        None,
        {
            "ssh": {"password_ref": "{{ secret('vault://x/p') }}"},
            "jump_host": _JUMP_HOST,
        },
        provider_id="p1",
        provider_type="git",
        operation="query_devices",
        identity_allows_raw=False,
    )
    assert merged["jump_host"]["host"] == "dind"
    assert merged["jump_host"]["port"] == 2222
    assert merged["jump_host"]["username_ref"] == _JUMP_HOST["username_ref"]


_SSH_REFS = {
    "username_ref": "{{ secret('vault://x/u') }}",
    "password_ref": "{{ secret('vault://x/p') }}",
}


@pytest.mark.parametrize("flag", [True, False])
def test_validate_preserves_the_legacy_ssh_flag_of_each_hop(flag: bool) -> None:
    out = _validate(
        {
            "ssh": {**_SSH_REFS, "allow_legacy_ssh": flag},
            "jump_host": {**_JUMP_HOST, "allow_legacy_ssh": not flag},
        }
    )
    assert out["ssh"]["allow_legacy_ssh"] is flag
    assert out["jump_host"]["allow_legacy_ssh"] is (not flag)


def test_validate_leaves_an_unset_legacy_ssh_flag_out() -> None:
    out = _validate({"ssh": _SSH_REFS, "jump_host": _JUMP_HOST})
    assert "allow_legacy_ssh" not in out["ssh"]
    assert "allow_legacy_ssh" not in out["jump_host"]


@pytest.mark.parametrize("scope", ["ssh", "jump_host"])
@pytest.mark.parametrize("value", ["true", "false", 1, 0, "yes"])
def test_validate_rejects_a_legacy_ssh_flag_that_is_not_a_boolean(scope: str, value) -> None:
    """Text is never read as a flag: "false" must not turn weak SSH on."""
    config = {"ssh": dict(_SSH_REFS), "jump_host": dict(_JUMP_HOST)}
    config[scope]["allow_legacy_ssh"] = value
    with pytest.raises(InventoryProviderError):
        _validate(config)


def test_merge_lets_an_explicit_false_override_a_default_true() -> None:
    """A device that says no is not opted in again by its provider's defaults."""
    merged = merge_access_config(
        {"ssh": {"allow_legacy_ssh": False}},
        None,
        {
            "ssh": {**_SSH_REFS, "allow_legacy_ssh": True},
            "jump_host": {**_JUMP_HOST, "allow_legacy_ssh": True},
        },
        provider_id="p1",
        provider_type="git",
        operation="query_devices",
        identity_allows_raw=False,
    )
    assert merged["ssh"]["allow_legacy_ssh"] is False
    # Nothing above the defaults spoke for the jump host, so its default stands.
    assert merged["jump_host"]["allow_legacy_ssh"] is True
