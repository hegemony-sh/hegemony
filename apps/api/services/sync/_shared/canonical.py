# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import hashlib
import json
import math
from datetime import date, datetime, time
from enum import Enum
from typing import Any

import yaml

from .yaml_safe import YAML_NO_WRAP


def _normalize_canonical(value: Any) -> Any:
    if isinstance(value, Enum):
        return _normalize_canonical(value.value)
    if value is None or isinstance(value, str | bool | int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise TypeError("Non-finite floats are not supported in canonical payloads")
        return value
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _normalize_canonical(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_normalize_canonical(item) for item in value]
    raise TypeError(f"Unsupported value for canonical serialization: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    normalized = _normalize_canonical(value)
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_json_bytes(value: Any) -> bytes:
    return canonical_json(value).encode("utf-8")


class _CanonicalDumper(yaml.SafeDumper):
    """SafeDumper that renders multiline strings as literal block scalars.

    The default PyYAML style for multiline strings is single-quoted, which doubles
    every newline into a blank line and produces noisy diffs for multiline values
    (e.g. flow file attachments). Literal block style keeps the content readable and
    diff-friendly; PyYAML automatically falls back to a quoted style when block
    style cannot represent the value (trailing whitespace, carriage returns).
    """


def _represent_str(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_CanonicalDumper.add_representer(str, _represent_str)


def canonical_yaml_bytes(value: Any) -> bytes:
    rendered = yaml.dump(
        _normalize_canonical(value),
        Dumper=_CanonicalDumper,
        sort_keys=True,
        allow_unicode=True,
        width=YAML_NO_WRAP,
    )
    if not rendered.endswith("\n"):
        rendered += "\n"
    return rendered.encode("utf-8")


def stable_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()
