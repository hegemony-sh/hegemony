# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""File-based secret resolver.

Backs the Jinja ``{{ file('filename') }}`` helper.
Reads secrets from the Docker secrets directory (default ``/run/secrets/``).
"""

from __future__ import annotations

import re
from pathlib import Path

from .base import BaseResolver

# Default Docker secrets directory
DEFAULT_SECRETS_DIR = "/run/secrets"

# Allowed characters in a secrets filename
_FILENAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class FileResolver(BaseResolver):
    """Resolver for Docker secrets files.

    Usage in templates::

        {{ file('db_password') }}
        {{ file('vault_token') }}
    """

    def __init__(self, secrets_dir: str | None = None):
        """Initialize the file resolver.

        Args:
            secrets_dir: Directory containing secret files.
                        Defaults to /run/secrets.
        """
        self._secrets_dir = secrets_dir or DEFAULT_SECRETS_DIR

    def resolve(self, key: str) -> str:
        """Read a secrets file by name.

        Args:
            key: Filename within the secrets directory

        Returns:
            The file contents exactly as stored on disk

        Raises:
            ValueError: If the filename is invalid, the file does not exist,
                        or the path escapes the secrets directory
        """
        if not isinstance(key, str):
            raise ValueError(f"Filename must be a string, got {type(key).__name__}")
        if not _FILENAME_RE.match(key):
            raise ValueError(
                "Invalid filename. Only letters, digits, underscores, dashes, and dots are allowed."
            )

        # Defense-in-depth: "/" is already rejected by _FILENAME_RE above,
        # but we keep this check as an extra safeguard.
        if ".." in key or "/" in key:
            raise ValueError("Path traversal not allowed.")

        file_path = Path(self._secrets_dir) / key

        # Security: ensure resolved path stays within secrets_dir
        try:
            resolved = file_path.resolve()
            secrets_dir_resolved = Path(self._secrets_dir).resolve()
            if not resolved.is_relative_to(secrets_dir_resolved):
                raise ValueError(f"File reference '{key}' resolves outside secrets directory")
        except OSError as e:
            raise ValueError(f"Cannot resolve file path '{file_path}': {e}") from e

        if not resolved.exists():
            raise ValueError(f"Secret file '{key}' not found in {self._secrets_dir}")

        try:
            content = resolved.read_text()
            return content
        except OSError as e:
            raise ValueError(f"Cannot read secret file '{key}': {e}") from e
