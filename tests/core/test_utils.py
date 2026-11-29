# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for API utility functions.

Tests cover:
- generate_unique_name function
"""

import re

from apps.api.utils import generate_unique_name


class TestGenerateUniqueName:
    """Tests for generate_unique_name function."""

    def test_default_prefix(self):
        """Test generate_unique_name with default prefix."""
        name = generate_unique_name()

        assert name.startswith("item-")

    def test_custom_prefix(self):
        """Test generate_unique_name with custom prefix."""
        name = generate_unique_name(prefix="run")

        assert name.startswith("run-")

    def test_format_pattern(self):
        """Test that name matches expected format."""
        name = generate_unique_name(prefix="flow")

        # Pattern: prefix-YYYYMMDD-HHMMSS-XXXXXXXX
        pattern = r"^flow-\d{8}-\d{6}-[A-Z0-9]{8}$"
        assert re.match(pattern, name), f"Name '{name}' doesn't match pattern"

    def test_uniqueness(self):
        """Test that generated names are unique."""
        names = [generate_unique_name() for _ in range(100)]

        # All names should be unique
        assert len(names) == len(set(names))

    def test_various_prefixes(self):
        """Test with various prefix values."""
        prefixes = ["run", "flow", "device", "site", "test-with-dash"]

        for prefix in prefixes:
            name = generate_unique_name(prefix=prefix)
            assert name.startswith(f"{prefix}-")

    def test_timestamp_part(self):
        """Test that timestamp part is valid date format."""
        name = generate_unique_name(prefix="test")

        # Extract timestamp part
        parts = name.split("-")
        date_part = parts[1]  # YYYYMMDD
        time_part = parts[2]  # HHMMSS

        # Validate date format
        assert len(date_part) == 8
        assert date_part.isdigit()

        # Validate time format
        assert len(time_part) == 6
        assert time_part.isdigit()

    def test_random_suffix_alphanumeric(self):
        """Test that random suffix is uppercase alphanumeric."""
        name = generate_unique_name(prefix="test")

        # Extract random suffix (last part)
        suffix = name.split("-")[-1]

        assert len(suffix) == 8
        assert suffix.isupper() or suffix.isdigit()
        assert all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" for c in suffix)
