# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Utility helpers used by handlers in this package.

Contains device access reference helpers.
"""

from dataclasses import dataclass
from typing import Any

from ..template_resolver import validate_template_ref


def _access_config_ref(device: dict[str, Any], scope: str, field: str) -> str | None:
    """Return one string ref from ``device.access_config``.

    Device access details are protocol-specific and therefore live under the
    nested ``access_config`` object, for example
    ``access_config.ssh.username_ref``. Handlers must not read legacy flat
    credential fields from the device root.
    """
    access_config = device.get("access_config")
    if not isinstance(access_config, dict):
        return None

    scoped_config = access_config.get(scope)
    if not isinstance(scoped_config, dict):
        return None

    value = scoped_config.get(field)
    return value if isinstance(value, str) else None


def _resolve_device_credentials(device: dict[str, Any]) -> tuple[str, str, str | None]:
    """Resolve SSH access references from ``device.access_config``.

    Device dict must provide canonical nested access refs.
    This function validates and returns secret references; resolution is
    delegated to shared worker template_resolver logic inside SSHTransport.

    Args:
        device: Device dict with ``access_config.ssh.username_ref``,
            ``access_config.ssh.password_ref``, and optional
            ``access_config.enable.password_ref``.

    Returns:
        Tuple of (username_ref, password_ref, enable_password_ref)

    Raises:
        ValueError: If required username/password refs are missing
    """
    username_ref = validate_template_ref(
        _access_config_ref(device, "ssh", "username_ref"),
        field_name="access_config.ssh.username_ref",
        required=True,
    )
    password_ref = validate_template_ref(
        _access_config_ref(device, "ssh", "password_ref"),
        field_name="access_config.ssh.password_ref",
        required=True,
    )
    enable_ref = validate_template_ref(
        _access_config_ref(device, "enable", "password_ref"),
        field_name="access_config.enable.password_ref",
        required=False,
    )

    # username_ref/password_ref are required=True above
    assert username_ref is not None
    assert password_ref is not None
    return username_ref, password_ref, enable_ref


def _device_private_key_ref(device: dict[str, Any]) -> str | None:
    """Return the validated ``access_config.ssh.private_key_ref`` (``None`` = no key)."""
    return validate_template_ref(
        _access_config_ref(device, "ssh", "private_key_ref"),
        field_name="access_config.ssh.private_key_ref",
        required=False,
    )


def _resolve_shell_credentials(
    device: dict[str, Any],
) -> tuple[str, str | None, str | None, str | None]:
    """Resolve SSH access references for the shell transport.

    The network-CLI transports behind :func:`_resolve_device_credentials`
    authenticate with a password only. The shell transport (asyncssh) also takes
    a private key, so ``password_ref`` is required only when no
    ``private_key_ref`` is set — a key-only Linux host is a valid device.

    Returns:
        Tuple of (username_ref, password_ref, enable_password_ref, private_key_ref)

    Raises:
        ValueError: If the username ref is missing, or neither a password nor a
            private-key ref is set.
    """
    username_ref = validate_template_ref(
        _access_config_ref(device, "ssh", "username_ref"),
        field_name="access_config.ssh.username_ref",
        required=True,
    )
    private_key_ref = _device_private_key_ref(device)
    password_ref = validate_template_ref(
        _access_config_ref(device, "ssh", "password_ref"),
        field_name="access_config.ssh.password_ref",
        required=private_key_ref is None,
    )
    enable_ref = validate_template_ref(
        _access_config_ref(device, "enable", "password_ref"),
        field_name="access_config.enable.password_ref",
        required=False,
    )

    assert username_ref is not None
    return username_ref, password_ref, enable_ref, private_key_ref


@dataclass(frozen=True, slots=True)
class JumpHostRefs:
    """Validated (unresolved) bastion access references from a device.

    Mirrors ``access_config.jump_host`` (docs/architecture/container-sandbox.md); the
    caller resolves the refs and builds the SDK ``JumpHostSpec``.
    """

    host: str
    port: int
    username_ref: str
    password_ref: str | None
    private_key_ref: str | None
    #: ``access_config.jump_host.allow_legacy_ssh``: the bastion's own opt-in.
    allow_legacy_ssh: bool = False


def _inventory_allows_legacy_ssh(device: dict[str, Any], scope: str) -> bool:
    """Whether the inventory allows legacy SSH for one hop of ``device``.

    ``scope`` is ``ssh`` for the device itself and ``jump_host`` for its
    bastion: ``access_config.<scope>.allow_legacy_ssh``. Each hop has its own
    flag, so an old device does not weaken its bastion. Only a real ``True``
    counts; anything else leaves the hop secure.
    """
    access_config = device.get("access_config")
    block = access_config.get(scope) if isinstance(access_config, dict) else None
    return isinstance(block, dict) and block.get("allow_legacy_ssh") is True


def _resolve_jump_host_refs(device: dict[str, Any]) -> JumpHostRefs | None:
    """Validate ``access_config.jump_host`` and return its refs (None = direct).

    Raises:
        ValueError: the block exists but is malformed — connecting directly
            when a bastion was declared would bypass the intended path, so a
            broken block fails the connection instead of being ignored.
    """
    access_config = device.get("access_config")
    block = access_config.get("jump_host") if isinstance(access_config, dict) else None
    if block is None:
        return None
    if not isinstance(block, dict):
        raise ValueError("access_config.jump_host must be an object")

    host = block.get("host")
    if not isinstance(host, str) or not host.strip():
        raise ValueError("access_config.jump_host requires a 'host'")
    port = block.get("port", 22)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError("access_config.jump_host.port must be a port number (1-65535)")

    # A plain 'username' is accepted alongside 'username_ref' — the resolver
    # passes non-template strings through, so both forms land in one field.
    username_ref = validate_template_ref(
        block.get("username_ref") or block.get("username"),
        field_name="access_config.jump_host.username_ref",
        required=True,
    )
    password_ref = validate_template_ref(
        block.get("password_ref"),
        field_name="access_config.jump_host.password_ref",
        required=False,
    )
    private_key_ref = validate_template_ref(
        block.get("private_key_ref"),
        field_name="access_config.jump_host.private_key_ref",
        required=False,
    )
    if not password_ref and not private_key_ref:
        raise ValueError(
            "access_config.jump_host requires 'password_ref' or 'private_key_ref' "
            "(the bastion always authenticates)"
        )

    assert username_ref is not None
    return JumpHostRefs(
        host=host.strip(),
        port=port,
        username_ref=username_ref,
        password_ref=password_ref,
        private_key_ref=private_key_ref,
        allow_legacy_ssh=_inventory_allows_legacy_ssh(device, "jump_host"),
    )
