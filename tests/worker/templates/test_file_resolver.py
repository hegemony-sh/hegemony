# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for file-based template resolution."""

from pathlib import Path

from packages.core.templates.resolvers.file import FileResolver


def test_file_resolver_preserves_trailing_newline(tmp_path: Path):
    secret_file = tmp_path / "token"
    secret_file.write_text("line-with-newline\n")

    resolver = FileResolver(secrets_dir=str(tmp_path))

    assert resolver.resolve("token") == "line-with-newline\n"


def test_file_resolver_preserves_trailing_spaces(tmp_path: Path):
    secret_file = tmp_path / "token"
    secret_file.write_text("value-with-space   ")

    resolver = FileResolver(secrets_dir=str(tmp_path))

    assert resolver.resolve("token") == "value-with-space   "
