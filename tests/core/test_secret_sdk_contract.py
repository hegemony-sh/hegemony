# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Contract tests binding the host to the secret-backend SDK ABI.

Mirrors ``tests/notifications/test_sdk_contract.py``: the host's SDK-free registry facade
must satisfy the SDK Protocol, the ABI versions and entry-point group must agree, and the
SDK must stay dependency-light. Secret backends are leaf components, so (unlike
notifications) there is no services Protocol to verify.
"""

import inspect
import subprocess
import sys

from hegemony_secret_sdk import (
    SDK_ABI_VERSION,
    SECRET_BACKEND_ENTRY_POINT_GROUP,
    SecretBackend as SDKSecretBackend,
    SecretBackendRegistry as SDKRegistry,
)

from packages.core.secret_backends.registry import (
    SECRET_BACKEND_API_VERSION as HOST_ABI,
    SECRET_BACKEND_ENTRY_POINT_GROUP as HOST_GROUP,
    SecretBackendRegistry as HostRegistry,
)


def test_host_facade_satisfies_sdk_registry_protocol():
    assert isinstance(HostRegistry(), SDKRegistry)


def test_host_facade_signature_matches_sdk_protocol():
    assert inspect.signature(HostRegistry.register_backend_type) == inspect.signature(
        SDKRegistry.register_backend_type
    )


def test_abi_version_agrees_with_sdk():
    assert HOST_ABI == SDK_ABI_VERSION


def test_entry_point_group_matches_sdk():
    assert HOST_GROUP == SECRET_BACKEND_ENTRY_POINT_GROUP == "hegemony.secret_backends"


def test_vault_backend_satisfies_sdk_backend_protocol():
    """The auto-installed Vault client implements read/write/test per the SDK Protocol."""
    from hegemony_secret_vault.vault_client import VaultSecretsBackend

    assert issubclass(VaultSecretsBackend, SDKSecretBackend)


def test_sdk_imports_nothing_heavy():
    """Importing the SDK must not pull FastAPI, SQLAlchemy, Temporal, hvac, or the platform."""
    code = (
        "import sys, hegemony_secret_sdk\n"
        "heavy = {'fastapi', 'sqlalchemy', 'temporalio', 'hvac', 'apps', 'packages'}\n"
        "leaked = heavy & set(sys.modules)\n"
        "assert not leaked, leaked\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
