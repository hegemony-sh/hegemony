# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the bounded YAML loader used on repository and bundle files."""

from __future__ import annotations

import pytest
import yaml

from apps.api.services.sync._shared.yaml_safe import YamlLimitError, load_bounded
from apps.api.services.sync.serialization.layouts import single_yaml


def test_loads_plain_documents_like_safe_load():
    text = yaml.safe_dump({"nodes": [{"id": "a", "tags": {"phase": "x"}}], "n": 3})

    assert load_bounded(text, max_bytes=1024) == yaml.safe_load(text)


def test_allows_a_few_anchors():
    data = load_bounded("base: &b {x: 1}\nuse: [*b, *b]\n", max_bytes=1024)

    assert data["use"] == [{"x": 1}, {"x": 1}]


@pytest.mark.parametrize(
    "text",
    [
        # Nested lists of aliases.
        "a0: &a0 [x, x, x, x, x, x, x, x, x, x]\n"
        + "".join(f"a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * 10)}]\n" for i in range(1, 9)),
        # Nested merge keys.
        "a0: &a0 {k: v}\n"
        + "".join(f"a{i}: &a{i} {{<<: [*a{i - 1}, *a{i - 1}]}}\n" for i in range(1, 31)),
    ],
)
def test_refuses_alias_expansion(text: str):
    with pytest.raises(YamlLimitError, match="aliases"):
        load_bounded(text, max_bytes=1 << 20)


def test_refuses_a_document_that_refers_to_itself():
    with pytest.raises(YamlLimitError, match="itself"):
        load_bounded("&a [*a]\n", max_bytes=1024)


def test_refuses_oversized_and_deeply_nested_input():
    with pytest.raises(YamlLimitError, match="larger than"):
        load_bounded("x" * 11, max_bytes=10)
    with pytest.raises(YamlLimitError, match="nested"):
        load_bounded("[" * 100_000, max_bytes=1 << 20)


@pytest.mark.parametrize(
    "text",
    [
        "d: 2026-02-30\n",
        "n: " + "9" * 5000 + "\n",
        "n: !!int abc\n",
        "n: !!float ''\n",
        "b: !!bool abc\n",
        "d: !!timestamp abc\n",
        "d: !!timestamp ''\n",
        "d: !!timestamp 2026-01-01 99:99\n",
    ],
)
def test_a_scalar_python_cannot_convert_is_a_yaml_error(text: str):
    with pytest.raises(yaml.MarkedYAMLError, match="can't be read as") as raised:
        load_bounded(text, max_bytes=1 << 20)
    assert raised.value.problem_mark is not None
    assert raised.value.problem_mark.line == 0


def test_single_yaml_bundle_refuses_alias_expansion():
    text = "schema_version: 2\na0: &a0 {k: v}\n" + "".join(
        f"a{i}: &a{i} {{<<: [*a{i - 1}, *a{i - 1}]}}\n" for i in range(1, 31)
    )

    with pytest.raises(ValueError, match="aliases"):
        single_yaml.parse_bundle(text.encode())


def test_doubling_anchor_chain_is_refused_with_bounded_bookkeeping():
    import tracemalloc

    from apps.api.services.sync._shared.yaml_safe import _check_expansion

    lines = ["a0: &a0 [x]"] + [f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]" for i in range(1, 40_000)]
    node = yaml.compose("\n".join(lines))
    tracemalloc.start()
    try:
        with pytest.raises(YamlLimitError):
            _check_expansion(node)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # Without a ceiling on the counts this check alone peaks above 100 MiB.
    assert peak < 40 * 1024 * 1024
