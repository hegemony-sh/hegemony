#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fuzz bounded YAML loading: :func:`apps.api.services.sync._shared.yaml_safe.load_bounded`.

Input: a YAML file read from a Git repository (``flow.yaml`` of an exploded
flow, a Platform Sync ``manifest.yaml``) or an uploaded import bundle. Whoever
can push to a synced repository or upload a bundle writes it. The input is
loaded both as bytes (what the exploded layout and the bundle import pass)
and as text (what the manifest reader passes).

Oracle:

* Only the documented errors may escape: :class:`YamlLimitError` (too large,
  too deep, or aliases that expand too far) and ``yaml.YAMLError`` (not valid
  YAML). The callers catch exactly these.
* A loaded document holds only the plain types a safe loader builds.
* It finishes within the libFuzzer ``-timeout`` and ``-rss_limit_mb``: an
  alias bomb must be refused before it is expanded.
"""

import datetime
import sys
from pathlib import Path
from typing import Any

import atheris

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

with atheris.instrument_imports(include=["apps.api.services.sync._shared.yaml_safe"]):
    import yaml

    from apps.api.services.sync._shared.yaml_safe import YamlLimitError, load_bounded

#: The callers' caps are 1-16 MiB; libFuzzer inputs stay far below them, so
#: a small cap here also exercises the size refusal.
MAX_BYTES = 8192
PLAIN_TYPES = (
    str,
    int,
    float,
    bool,
    bytes,
    datetime.date,
    datetime.datetime,
    type(None),
)


def _check_plain(value: Any) -> None:
    stack = [value]
    seen: set[int] = set()
    while stack:
        item = stack.pop()
        # Tuples come from the safe !!omap and !!pairs tags.
        if isinstance(item, (dict, list, tuple, set)):
            if id(item) in seen:
                continue
            seen.add(id(item))
            if isinstance(item, dict):
                stack.extend(item.keys())
                stack.extend(item.values())
            else:
                stack.extend(item)
        else:
            assert isinstance(item, PLAIN_TYPES), f"loaded a {type(item).__name__}"


@atheris.instrument_func
def test_one_input(data: bytes) -> None:
    """Run one input against the oracle in the module docstring."""
    for content in (data, data.decode("utf-8", errors="replace")):
        try:
            loaded = load_bounded(content, max_bytes=MAX_BYTES)
        except (YamlLimitError, yaml.YAMLError):
            continue
        _check_plain(loaded)


if __name__ == "__main__":
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
