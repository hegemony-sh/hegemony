# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Templates refuse to build oversized values, and template text is scanned in linear time.

Every check below must fail fast and without allocating the value it refuses:
each runs under a time limit and a ``tracemalloc`` peak far below the size the
template asks for.
"""

from __future__ import annotations

import re
import time
import tracemalloc
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from jinja2 import StrictUndefined
from jinja2.exceptions import SecurityError, TemplateSyntaxError
from jinja2.sandbox import SandboxedEnvironment
from markupsafe import Markup

from packages.core.templates import (
    TemplateResolver,
    contains_jinja,
    create_jinja_env,
    iter_jinja_blocks,
    uses_env_or_file,
)
from packages.core.templates.filters import CUSTOM_FILTERS, REGEX_MAX_SUBJECT_LENGTH
from packages.core.templates.sandbox import (
    MAX_TEMPLATE_VALUE_LENGTH,
    BoundedSandboxedEnvironment,
)

_PEAK_LIMIT = 64 * 1024 * 1024
_TIME_LIMIT = 2.0


@contextmanager
def _bounded() -> Iterator[None]:
    """Fail when the block takes long or allocates far more than a normal render."""
    tracemalloc.start()
    started = time.monotonic()
    try:
        yield
    finally:
        elapsed = time.monotonic() - started
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    assert elapsed < _TIME_LIMIT, f"took {elapsed:.2f} s"
    assert peak < _PEAK_LIMIT, f"allocated {peak} bytes"


def _render(template: str, **context: object) -> str:
    return (
        BoundedSandboxedEnvironment(undefined=StrictUndefined)
        .from_string(template)
        .render(**context)
    )


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("{{ '-' * 40 }}", "-" * 40),
        ("{{ [1, 2] * 2 }}", "[1, 2, 1, 2]"),
        ("{{ 2 ** 10 }}", "1024"),
        ("{{ '%05d' % 42 }}", "00042"),
        ("{{ 7 % 3 }}", "1"),
        ("{{ 'ab' + 'cd' }}|{{ 'a' ~ 'b' }}", "abcd|ab"),
        ("{{ 'x' | center(5) }}|{{ 'x'.ljust(3) }}|", "  x  |x  |"),
        ("{{ '{:>4}'.format('y') }}|{{ '%s-%s' | format(1, 2) }}", "   y|1-2"),
        ("{{ 'abc' | replace('b', 'xx') }}|{{ 'abc'.replace('b', 'yy') }}", "axxc|ayyc"),
        ("{{ 'a\nb' | indent(2) }}", "a\n  b"),
        ("{{ [1, 2, 3] | batch(2) | list }}", "[[1, 2], [3]]"),
        ("{{ '%*s|' % (-3, 'x') }}", "x  |"),
        ("{{ '%3s'.encode() % 'x'.encode() }}", "b'  x'"),
        ("{{ '%(a)s-%(a)s' % {'a': 'y'} }}", "y-y"),
        (
            "{{ '{:>{w}}'.format('x', w='3') }}|{{ '{:>{d[w]}}'.format('x', d={'w': 3}) }}",
            "  x|  x",
        ),
        ("{{ '{0}-{0}'.format('ab') }}|{{ '{:.2}'.format('abc') }}", "ab-ab|ab"),
        ("{{ [1, 2] | join(', ') }}|{{ [{'n': 'a'}, {'n': 'b'}] | join('', 'n') }}", "1, 2|ab"),
        ("{{ 'a\tb'.expandtabs(4) }}|{{ 'a\\r\\nb\\x0bc' | indent(1) }}", "a   b|a\n b\n c"),
        ("{{ 12 | replace(1, 'x') }}|{{ 1 ~ 'a' ~ none }}", "x2|1aNone"),
    ],
)
def test_normal_templates_render_unchanged(template: str, expected: str) -> None:
    assert _render(template) == expected


@pytest.mark.parametrize(
    "template",
    [
        "{{ 'a' * 10**10 }}",
        "{{ [0] * 10**10 }}",
        "{{ x * n }}",
        "{{ ['x' * 4000000] * 4000000 }}",
        "{{ 2 ** (10**7) }}",
        "{{ 10**5000 * 10**5000 * 10**5000 * 10**5000 }}",
        "{{ '%10000000000s' % 'x' }}",
        "{{ '%*s' % (10**10, 'x') }}",
        "{{ '%10000000000s' | format('x') }}",
        "{{ '{:>10000000000}'.format('y') }}",
        "{{ '{:>{w}}'.format('y', w=10**10) }}",
        "{{ '{:>{}}'.format('y', 10**10) }}",
        "{{ '{0:>{1}}'.format('y', 10**10) }}",
        "{{ '%(k)10000000000s' % {'k': 'x'} }}",
        "{{ '%(a(b))10000000000s' % {'a(b)': 'x'} }}",
        "{{ '%s%*s' % ('a', 10**10, 'x') }}",
        "{{ 'x' | center(10**10) }}",
        "{{ 'x'.ljust(10**10) }}",
        "{{ 'x' | indent(10**10) }}",
        "{{ [1] | batch(10**10) | list }}",
        "{{ ('a' * 4000000) | replace('a', 'bb') }}",
        "{{ ('a' * 4000000).replace('a', 'bb') }}",
        "{{ ('a' * 3000000) + ('a' * 3000000) }}",
        "{% set ns = namespace(s='x' * 3000000) %}{% set ns.s = ns.s ~ ns.s %}",
    ],
)
def test_oversized_values_are_refused_without_being_built(template: str) -> None:
    with _bounded(), pytest.raises(SecurityError, match="template size limit"):
        _render(template, x="a", n=10**10)


# Each case asks for well over the peak allowed by _bounded() (or for a single
# value just over the limit), so code that built the value before checking it
# fails the test.
@pytest.mark.parametrize(
    "template",
    [
        "{{ '%4194305s'.encode() % 'x'.encode() }}",
        "{{ ('%(x)4194304s' * 20).encode() % {'x': 'y'.encode()} }}",
        "{{ '%*s' % (-4194305, 'x') }}",
        "{{ '{:{w}}'.format(1, w=-4194305) }}",
        "{{ ('%(x)4194304s' * 20) % {'x': 'y'} }}",
        "{{ ('%(x)4194304s' * 20) | format(x='y') }}",
        "{{ ('%(x)s' * 30) % {'x': 'a' * 3000000} }}",
        "{{ ('{0:4194304}' * 20).format('y') }}",
        "{{ ('{0}' * 30).format('a' * 3000000) }}",
        "{{ '{:>{w}}'.format('x', w='4194305') }}",
        "{{ '{:>{d[w]}}'.format('x', d={'w': '4194305'}) }}",
        "{{ '{:>{d[w]}}'.format('x', d={'w': 4194305}) }}",
        "{% set s = 'x' * 3000000 %}{{ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s ~ s }}",
        "{{ range(20) | map('string') | map('center', 4000000) | join }}",
        "{{ ('\t' * 1000).expandtabs(70000) }}",
        "{{ ('\t' * 1000).encode().expandtabs(70000) }}",
        "{{ 'x'.encode().center(4194305) }}",
        "{{ ('a\\r' * 50000) | indent(100) }}",
        "{{ ([1] * 200000) | replace(1, 'x' * 30) }}",
        "{{ ('a' * 3000000).encode().replace('a'.encode(), 'bb'.encode()) }}",
        "{{ '%.3000000f%.3000000f' % (1, 2) }}",
        "{{ '{:.3000000f}{:.3000000f}'.format(1, 2) }}",
        "{% set s = '\\U000e0001' * 100000 %}{{ ('%(s).1000000r' * 40) % {'s': s} }}",
        "{% set s = '\\U000e0001' * 100000 %}{{ ('{0!r:.1000000}' * 40).format(s) }}",
    ],
    ids=[
        "bytes-width",
        "bytes-total-width",
        "negative-star-width",
        "negative-nested-width",
        "total-width",
        "format-filter-total-width",
        "repeated-mapping-value",
        "str-format-total-width",
        "str-format-repeated-value",
        "nested-width-as-text",
        "nested-width-by-item-as-text",
        "nested-width-by-item",
        "many-concat-operands",
        "join",
        "expandtabs",
        "bytes-expandtabs",
        "bytes-center",
        "indent-carriage-returns",
        "replace-filter-non-text",
        "bytes-replace",
        "numeric-precisions",
        "str-format-numeric-precisions",
        "repr-precisions",
        "str-format-repr-precisions",
    ],
)
def test_combined_and_indirect_sizes_are_refused(template: str) -> None:
    with _bounded(), pytest.raises(SecurityError, match="template size limit"):
        _render(template)


@pytest.mark.parametrize(
    "template",
    [
        "{{ '<' ~ 'a' ~ m }}",
        "{{ ['<', m] | join('&') }}",
        "{{ [m, 'x'] | join(m) }}",
        "{{ '<a>' | replace('a', '<') }}",
        "{{ m | replace('b', '<') }}",
        "{{ 3 | replace(3, m) }}",
        "{{ '{}<'.format(m) }}",
    ],
)
@pytest.mark.parametrize("autoescape", [False, True])
def test_bounded_concat_join_and_replace_escape_like_jinja(template: str, autoescape: bool) -> None:
    context = {"m": Markup("<i>b</i>")}
    for source in (template, "{% autoescape true %}" + template + "{% endautoescape %}"):
        expected = SandboxedEnvironment(autoescape=autoescape).from_string(source).render(context)
        actual = BoundedSandboxedEnvironment(autoescape=autoescape).from_string(source)
        assert actual.render(context) == expected


def test_compiling_does_not_fold_an_oversized_constant() -> None:
    env = BoundedSandboxedEnvironment()
    with _bounded():
        env.compile("{{ 'a' * 10**10 }}")
        compiled = env.compile_expression("[0] * 10**10")
    with pytest.raises(SecurityError):
        compiled()


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("{{ [1e999, -1e999, 1e999 - 1e999] }}", "[inf, -inf, nan]"),
        ("{{ [99e991] | first > 5 }}", "True"),
        ("{{ (-1e999) | string }}", "-inf"),
        # A folded list, tuple or dict looked up with a runtime key.
        ("{{ [0, 1e999][i] }}", "inf"),
        ("{{ (1e999, [-1e999])[i] }}", "[-inf]"),
        ("{{ {'a': 1e999 - 1e999}[k] }}", "nan"),
    ],
)
def test_non_finite_float_constants_render(template: str, expected: str) -> None:
    """Jinja writes an overflowing float as the bare name ``inf``; it must still render."""
    env = BoundedSandboxedEnvironment()
    assert env.from_string(template).render(i=1, k="a") == expected
    assert env.compile_expression("1e999")() == float("inf")
    with pytest.raises(TypeError):
        env.from_string("{{ range(99e991, 40) }}").render()


def test_code_jinja_cannot_compile_is_a_template_syntax_error() -> None:
    """``x[1, :]`` parses but compiles to invalid Python; it is reported on its template line."""
    env = BoundedSandboxedEnvironment()
    with pytest.raises(TemplateSyntaxError) as excinfo:
        env.from_string("{{ a }}\n{{ x[1, :] }}")
    assert excinfo.value.lineno == 2
    assert isinstance(excinfo.value.__cause__, SyntaxError)
    with pytest.raises(TemplateSyntaxError):
        env.compile_expression("x[1, :]")


def test_step_templates_use_the_bounded_environment() -> None:
    assert isinstance(create_jinja_env(), BoundedSandboxedEnvironment)
    resolver = TemplateResolver()
    assert resolver.resolve_string("{{ '-' * 3 }}") == "---"
    with _bounded(), pytest.raises(SecurityError):
        resolver.resolve_string("{{ 'a' * 10**10 }}")


def test_the_limit_itself_is_allowed() -> None:
    assert len(_render(f"{{{{ 'a' * {MAX_TEMPLATE_VALUE_LENGTH} }}}}")) == MAX_TEMPLATE_VALUE_LENGTH


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("{{ '{:>{w}}'.format(123456789012, w=14) }}", "  123456789012"),
        ("{{ '{:>{}}'.format(123456789012, 14) }}", "  123456789012"),
        ("{{ '{0:>{1}}'.format(123456789012, 14) }}", "  123456789012"),
        ("{{ '%*d' % (14, 123456789012) }}", "  123456789012"),
        ("{{ '%d %*d' % (123456789012, 3, 7) }}", "123456789012   7"),
        ("{{ '%%%d' % 123456789012 }}", "%123456789012"),
        ("{{ '%%99999999999d' % () }}", "%99999999999d"),
    ],
)
def test_large_values_with_small_widths_are_formatted(template: str, expected: str) -> None:
    assert _render(template) == expected


@pytest.mark.parametrize(
    "template",
    [
        "{{ '%.3000000s%.3000000s' % ('a', 'b') }}",
        "{{ '%(x).3000000s%(y).3000000s' % {'x': 'a', 'y': 'b'} }}",
        "{{ '{:.3000000}{:.3000000}'.format('a', 'b') }}",
        "{{ '{!s:.3000000}{!s:.3000000}'.format(1, 'b') }}",
    ],
    ids=["percent", "percent-mapping", "str-format", "str-format-converted"],
)
def test_text_precisions_cap_the_value_without_adding_length(template: str) -> None:
    assert _render(template) in {"ab", "1b"}


@pytest.mark.parametrize(
    "fmt",
    ["%(" * 40_000, "%(%(" * 20_000 + "%s"],
    ids=["unclosed-keys", "unclosed-keys-then-spec"],
)
def test_percent_formats_are_scanned_in_linear_time(fmt: str) -> None:
    started = time.monotonic()
    with pytest.raises(ValueError):
        _render("{{ fmt % {} }}", fmt=fmt)
    assert time.monotonic() - started < 0.5


# -- regex filters -----------------------------------------------------------------


def _filter(template: str, **context: object) -> str:
    env = BoundedSandboxedEnvironment(undefined=StrictUndefined)
    env.filters.update(CUSTOM_FILTERS)
    return env.from_string(template).render(**context)


def test_regex_filters_keep_their_results() -> None:
    assert _filter("{{ 'abc 123' | regex_search('\\\\d+') }}") == "123"
    assert _filter("{{ 'abc' | regex_search('z') }}") == ""
    assert _filter("{{ 'john smith' | regex_replace('(\\\\w+) (\\\\w+)', '\\\\2, \\\\1') }}") == (
        "smith, john"
    )
    assert _filter("{{ 'a-b-c' | regex_replace('-', '_') }}") == "a_b_c"
    assert _filter("{{ 'abc' | regex_replace('', '-') }}") == "-a-b-c-"


@pytest.mark.parametrize("filter_name", ["regex_search", "regex_replace"])
def test_regex_filters_match_in_linear_time(filter_name: str) -> None:
    args = "'(a|aa)+$'" if filter_name == "regex_search" else "'(a|aa)+$', 'x'"
    with _bounded():
        result = _filter(f"{{{{ s | {filter_name}({args}) }}}}", s="a" * 200_000 + "!")
    assert result == ("" if filter_name == "regex_search" else "a" * 200_000 + "!")


@pytest.mark.parametrize(
    ("pattern", "subject", "message"),
    [
        ("a(?=b)", "ab", "unsupported or invalid pattern"),
        ("(a)\\1", "aa", "unsupported or invalid pattern"),
        ("a" * 3000, "a", "pattern is longer"),
        ("a", "a" * (REGEX_MAX_SUBJECT_LENGTH + 1), "value is longer"),
    ],
    # Short ids: by default pytest names a case after its values, and a
    # megabyte-long test name stalls the CI log.
    ids=["lookahead", "backreference", "long-pattern", "long-value"],
)
def test_regex_filters_refuse_unsupported_or_oversized_input(
    pattern: str, subject: str, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _filter("{{ s | regex_search(p) }}", s=subject, p=pattern)


def test_regex_replace_refuses_an_oversized_result() -> None:
    with _bounded(), pytest.raises(ValueError, match="result is longer"):
        _filter("{{ s | regex_replace('', r) }}", s="a" * 1_000_000, r="b" * 2000)


def test_regex_replace_sizes_one_expansion_before_building_it() -> None:
    # One match whose replacement repeats a megabyte-long group 100 times.
    with _bounded(), pytest.raises(ValueError, match="result is longer"):
        _filter("{{ s | regex_replace('(a+)', r) }}", s="a" * 1_000_000, r="\\1" * 100)
    assert _filter("{{ s | regex_replace('(a+)', r) }}", s="aa", r="\\1" * 3) == "a" * 6
    assert (
        _filter("{{ 'ab' | regex_replace('(?P<x>a)(z)?', r) }}", r="[\\g<x>\\2\\\\1]") == "[a\\1]b"
    )


# -- template detection ------------------------------------------------------------

_OLD_BLOCK_PATTERN = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.DOTALL)


@pytest.mark.parametrize(
    "text",
    [
        "plain",
        "{{ x }}",
        "a {% if x %}b{% endif %}",
        "{{ items | join('\n') }}",
        "{{ a {% b %}",
        "{{ x }} {% y",
        "{%}",
        "{{}}}{%%}",
        "}} {{ {% %} }}",
    ],
)
def test_block_scan_matches_jinja_delimiters(text: str) -> None:
    assert list(iter_jinja_blocks(text)) == _OLD_BLOCK_PATTERN.findall(text)
    assert contains_jinja(text) is bool(_OLD_BLOCK_PATTERN.search(text))


@pytest.mark.parametrize("opener", ["{{", "{%"])
def test_unclosed_delimiters_are_scanned_in_linear_time(opener: str) -> None:
    text = opener * 200_000
    started = time.monotonic()
    assert contains_jinja(text) is False
    assert uses_env_or_file(text + " env('X')") is False
    assert time.monotonic() - started < 0.5
