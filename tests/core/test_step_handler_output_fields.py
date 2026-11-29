# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The handler registry reads a handler's declared output fields (``output_fields``)."""

from __future__ import annotations

from dataclasses import dataclass

from packages.core.step_handlers.registry import _type_info_from_class


@dataclass(frozen=True)
class OutputField:
    """Shaped like the step SDK's ``OutputField``: the registry duck-types it."""

    name: str
    description: str = ""
    type: str = ""


class _Declares:
    handler_id = "vendor.declares"
    output_fields = (
        OutputField("size_bytes", "Size in bytes", "int"),
        {"name": "file.path", "description": "Nested key"},
        OutputField("size_bytes", "A repeat is dropped"),
        OutputField("bad name"),
        OutputField("{{ x }}"),
        OutputField(""),
        "not a field",
    )


class _Predates:
    handler_id = "vendor.predates"


class _Malformed:
    handler_id = "vendor.malformed"
    output_fields = "size_bytes"


def test_declared_output_fields_are_read_and_malformed_ones_skipped():
    info = _type_info_from_class(_Declares)

    assert [dict(item) for item in info.output_fields] == [
        {"name": "size_bytes", "description": "Size in bytes", "type": "int"},
        {"name": "file.path", "description": "Nested key", "type": ""},
    ]


def test_a_handler_without_a_list_declares_none():
    assert _type_info_from_class(_Predates).output_fields == ()
    assert _type_info_from_class(_Malformed).output_fields == ()
