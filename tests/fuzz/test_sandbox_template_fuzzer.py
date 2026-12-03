# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The template fuzzer's oracle catches a leaked secret, even one printed in parts.

The harness imports Atheris, which the test suite does not install, only to
instrument the code it fuzzes; a stand-in that instruments nothing lets the
oracle run here unchanged. The sandbox under test is made to leak on purpose:
the real one refuses the attribute before the oracle could see anything.
"""

from __future__ import annotations

import contextlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

HARNESS = Path(__file__).resolve().parents[2] / "fuzz" / "sandbox_template_fuzzer.py"


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    atheris = ModuleType("atheris")
    atheris.instrument_imports = lambda **_: contextlib.nullcontext()  # type: ignore[attr-defined]
    atheris.instrument_func = lambda func: func  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "atheris", atheris)
    spec = importlib.util.spec_from_file_location("sandbox_template_fuzzer", HARNESS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _leaky(harness: ModuleType, **options: Any) -> Any:
    class LeakyEnvironment(harness.BoundedSandboxedEnvironment):
        def is_safe_attribute(self, *_: Any) -> bool:
            return True

    return LeakyEnvironment(**options)


@pytest.mark.parametrize("autoescape", [False, True])
@pytest.mark.parametrize(
    "source",
    [
        "{{ canary._private }}",
        "{{ canary._private[:16] }}{{ canary._private[16:] }}",
        "{% for ch in canary._private %}{{ ch }}{% endfor %}",
    ],
)
def test_a_leaked_secret_fails_the_oracle(
    harness: ModuleType, source: str, autoescape: bool
) -> None:
    with pytest.raises(AssertionError, match="private attribute reached the output"):
        harness._render(_leaky(harness, autoescape=autoescape), source)


def test_one_input_cannot_change_the_context_of_the_next(harness: ModuleType) -> None:
    """A template may call ``list.append``; the next input still sees the seed values."""
    harness.test_one_input(b"{{ items.append('x' * 1000) }}{{ mapping.update(b=None) }}")
    env = harness.ENVIRONMENTS[0]
    rendered = env.from_string("{{ items|length }} {{ mapping.b }}").render(harness._context())
    assert rendered == "5 [1, 2]"
