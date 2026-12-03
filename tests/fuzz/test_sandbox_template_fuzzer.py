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


def test_one_input_cannot_change_the_context_of_the_next(
    harness: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A template may call ``list.append``; every execution still starts from the seed values."""
    supplied: list[dict[str, Any]] = []

    def recording_context() -> dict[str, Any]:
        context = fresh()
        supplied.append(context)
        return context

    fresh = harness._context
    monkeypatch.setattr(harness, "_context", recording_context)
    # test_one_input hands one source to both paths; each path gets the
    # syntax it compiles, twice, so a context kept between calls would show.
    for env in harness.ENVIRONMENTS:
        for _ in range(2):
            harness._render(env, "{{ items.append('x' * 1000) }}{{ mapping.update(b=None) }}")
            harness._evaluate(env, "items.append('x' * 1000) or mapping.update(b=None)")

    assert len(supplied) == 2 * 2 * len(harness.ENVIRONMENTS)
    assert len({id(context) for context in supplied}) == len(supplied)
    assert len({id(context["items"]) for context in supplied}) == len(supplied)
    # Each execution appended to its own list, once, and changed its own mapping.
    assert all(len(context["items"]) == 6 for context in supplied)
    assert all(context["mapping"]["b"] is None for context in supplied)
