# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""YAML the platform writes keeps each long string on one line.

PyYAML folds a quoted string past 80 columns at a space, so an export showed
``{{ secret('vault://...') }}`` split over two lines. The value read back the
same, but the file was hard to read, grep and diff.
"""

from __future__ import annotations

import yaml

from apps.api.services.sync._shared.canonical import canonical_yaml_bytes
from apps.api.services.sync.serialization.layouts.single_yaml import render

LONG_REF = "{{ secret('vault://orgs/default/secrets/cisco-ssh-with-a-long-name/password') }}"
# Single-quoted YAML doubles each quote inside the value.
QUOTED_REF = "'" + LONG_REF.replace("'", "''") + "'"


def _ref_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if "password_ref" in line]


def test_export_layout_keeps_secret_ref_on_one_line() -> None:
    payload = {"devices": [{"access_config": {"ssh": {"password_ref": LONG_REF}}}]}

    text = render(payload).decode("utf-8")

    assert _ref_lines(text) == [f"        password_ref: {QUOTED_REF}"]
    assert yaml.safe_load(text) == payload


def test_canonical_yaml_keeps_long_string_on_one_line() -> None:
    payload = {"password_ref": LONG_REF}

    text = canonical_yaml_bytes(payload).decode("utf-8")

    assert text == f"password_ref: {QUOTED_REF}\n"
