# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Sandboxed Jinja environment with a size limit on the values it builds.

Jinja's :class:`~jinja2.sandbox.SandboxedEnvironment` blocks attribute
access but lets ``*``, ``**``, ``%`` and ``+`` build values of any size, and
folds such operations on literals while compiling. A one-line template could
therefore ask for gigabytes before any check on the rendered text ran.

:class:`BoundedSandboxedEnvironment` routes those operators through
:meth:`~BoundedSandboxedEnvironment.call_binop` (which also stops Jinja from
folding them at compile time), checks ``~`` concatenation, the padding,
``expandtabs`` and ``replace`` methods of ``str`` and ``bytes``, ``str.format``
and the ``center``/``indent``/``format``/``batch``/``slice``/``replace``/
``join`` filters, and refuses an operation whose result would exceed
:data:`MAX_TEMPLATE_VALUE_LENGTH` characters or items, or
:data:`MAX_TEMPLATE_INT_BITS` bits for integers. The refusal is a
:class:`~jinja2.exceptions.SecurityError`, so callers report it like any
other template error. Every template or expression that flow authors write
renders through this environment.
"""

from __future__ import annotations

import math
import re
import types
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from jinja2.compiler import CodeGenerator, Frame
from jinja2.exceptions import SecurityError, TemplateSyntaxError
from jinja2.filters import make_attrgetter, sync_do_join
from jinja2.nodes import Concat, Const
from jinja2.runtime import Context, EvalContext
from jinja2.sandbox import SandboxedEnvironment, SandboxedFormatter
from jinja2.utils import pass_eval_context
from markupsafe import Markup, escape, soft_str

#: Most characters (for strings) or items (for lists) one operation may build.
MAX_TEMPLATE_VALUE_LENGTH = 4 * 1024 * 1024

#: Most bits an integer built by ``*`` or ``**`` may have.
MAX_TEMPLATE_INT_BITS = 64 * 1024

_PADDING_METHODS = frozenset({"center", "ljust", "rjust", "zfill"})
_TEXT_TYPES = (str, bytes, bytearray)

# What follows a printf-style "%" and its optional mapping key: flags, width,
# precision, length modifier. Matched at a known position, so it never
# searches ahead.
_PERCENT_TAIL = re.compile(r"[#0\- +]*(\*|\d+)?(?:\.(\*|\d+)?)?[hlL]?")
_DIGITS = re.compile(r"\d+")
_PRECISION = re.compile(r"\.(\d+)")

# The line boundaries str.splitlines() splits at, which the indent filter uses.
_LINE_BREAKS = ("\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ", " ")
_TAB_OR_BREAK = re.compile(r"[\t\n\r]")


def _refuse(what: str) -> SecurityError:
    return SecurityError(
        f"{what} would exceed the template size limit of {MAX_TEMPLATE_VALUE_LENGTH} "
        "characters or items"
    )


def _measure(value: Any, budget: int) -> int:
    """Characters plus items in ``value``, nested containers included.

    Stops counting once the total passes ``budget``, so the walk itself is
    bounded. A container repeated by reference counts each time it appears,
    as it does when the value is printed.
    """
    total = 0
    stack = [value]
    while stack and total <= budget:
        item = stack.pop()
        if isinstance(item, str | bytes | bytearray):
            total += len(item)
        elif isinstance(item, list | tuple | set | frozenset):
            total += len(item)
            stack.extend(item)
        elif isinstance(item, Mapping):
            total += len(item)
            stack.extend(item.keys())
            stack.extend(item.values())
        else:
            total += 1
    return total


def _int_bits(value: Any) -> int:
    return value.bit_length() if isinstance(value, int) else 0


def _is_sequence(value: Any) -> bool:
    return isinstance(value, str | bytes | bytearray | list | tuple)


def _printed_size(value: Any) -> int:
    """A cheap estimate of how many characters printing ``value`` takes."""
    if isinstance(value, str | bytes | bytearray):
        return len(value)
    if isinstance(value, int):
        return _int_bits(value) // 3 + 2  # at least the number of decimal digits
    if isinstance(value, list | tuple | set | frozenset | Mapping):
        return _measure(value, MAX_TEMPLATE_VALUE_LENGTH)
    return 0


def _width(digits: str) -> int:
    """The value of a width or precision written in a format, refused when over the limit."""
    if len(digits) > 12 or int(digits) > MAX_TEMPLATE_VALUE_LENGTH:
        raise _refuse("String formatting")
    return int(digits)


def _width_arg(value: Any) -> int:
    """The width a ``*`` takes from an argument; a negative one pads to the left."""
    width = abs(value) if isinstance(value, int) else 0
    if width > MAX_TEMPLATE_VALUE_LENGTH:
        raise _refuse("String formatting")
    return width


def _skip_mapping_key(fmt: str, start: int) -> int:
    """Return the index just past the ``(key)`` opening at ``start``, or -1.

    Parentheses nest inside a key, as in Python's own parser. -1 means the key
    is never closed, which Python rejects anyway, so scanning can stop there;
    that keeps the whole scan linear.
    """
    depth = 0
    for index in range(start, len(fmt)):
        char = fmt[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index + 1
    return -1


def check_percent_format(fmt: str | bytes | bytearray, args: Any) -> None:
    """Refuse ``fmt % args`` when its output would exceed the limit.

    The output is at least the literal text plus, for each conversion, the
    larger of its width and the printed size of its value (cut to the
    precision for text conversions). One left-to-right pass: every character
    is read a bounded number of times. A ``*`` takes its value from the next
    positional argument, as Python does.
    """
    text = fmt.decode("latin-1") if isinstance(fmt, bytes | bytearray) else fmt
    positional = list(args) if isinstance(args, tuple) else [args]
    mapping = args if isinstance(args, Mapping) else None
    total = len(text)
    arg_index = 0
    position = 0
    while (position := text.find("%", position)) >= 0:
        position += 1
        key = None
        if text.startswith("(", position):
            end = _skip_mapping_key(text, position)
            if end < 0:
                break
            key = text[position + 1 : end - 1]
            position = end
        tail = _PERCENT_TAIL.match(text, position)
        assert tail is not None  # every part of the pattern is optional
        position = tail.end()
        sizes = [0, 0]
        for slot, group in enumerate(tail.groups()):
            if group == "*":
                sizes[slot] = _width_arg(
                    positional[arg_index] if arg_index < len(positional) else 0
                )
                arg_index += 1
            elif group:
                sizes[slot] = _width(group)
        width, precision = sizes
        conversion = text[position : position + 1]
        if not conversion:
            break  # an incomplete format, which Python refuses
        position += 1
        if conversion == "%":
            total += width
        else:
            if key is not None:
                value = mapping.get(key) if mapping is not None else None
            else:
                value = positional[arg_index] if arg_index < len(positional) else None
                arg_index += 1
            size = _printed_size(value)
            if conversion in "sb":
                # A text precision caps the value; it adds no length of its own.
                # Not for %r/%a: the precision cuts the repr, which can be
                # several times longer than the value, so it still counts.
                if tail.group(2) is not None:
                    size = min(size, precision)
                total += max(width, size)
            else:
                total += max(width, precision, size)
        if total > MAX_TEMPLATE_VALUE_LENGTH:
            raise _refuse("String formatting")


def check_str_format(
    formatter: SandboxedFormatter, fmt: str, args: tuple[Any, ...], kwargs: Mapping[str, Any]
) -> None:
    """Refuse ``fmt.format(...)`` when its output would exceed the limit.

    Fields are looked up with the sandbox's own ``formatter``, as the real
    call does, so a width taken from a nested ``{field}`` counts with its
    actual value, whatever its type or however it is reached. The output is
    at least the literal text plus, for each field, the larger of its widest
    width or precision and the printed size of its value.
    """
    total = 0
    auto_index = 0
    for literal, field, spec, conversion in formatter.parse(fmt):
        total += len(literal)
        if field is None:
            continue
        if field == "":
            field = str(auto_index)
            auto_index += 1
        value, _ = formatter.get_field(field, args, kwargs)
        spec = spec or ""
        for digits in _DIGITS.findall(spec):  # widths written into a nested field's spec
            _width(digits)
        effective: list[str] = []
        for inner_literal, inner, inner_spec, inner_conversion in formatter.parse(spec):
            effective.append(inner_literal)
            if inner is None:
                continue
            if inner == "":
                inner = str(auto_index)
                auto_index += 1
            if "{" in (inner_spec or ""):
                raise ValueError("Max string recursion exceeded")
            inner_value, _ = formatter.get_field(inner, args, kwargs)
            inner_value = formatter.convert_field(inner_value, inner_conversion)
            effective.append(str(formatter.format_field(inner_value, inner_spec or "")))
        effective_spec = "".join(effective)
        precision_match = _PRECISION.search(effective_spec)
        precision = _width(precision_match.group(1)) if precision_match else 0
        width_part = (
            effective_spec[: precision_match.start()] if precision_match else effective_spec
        )
        width = max((_width(digits) for digits in _DIGITS.findall(width_part)), default=0)
        size = _printed_size(value)
        if conversion == "s" or (isinstance(value, str) and conversion is None):
            # Text: a precision caps the value and adds no length of its own.
            # Not for !r/!a: the precision cuts the repr, which can be several
            # times longer than the value, so it still counts.
            if precision_match:
                size = min(size, precision)
            total += max(width, size)
        else:
            total += max(width, precision, size)
        if total > MAX_TEMPLATE_VALUE_LENGTH:
            raise _refuse("String formatting")


def check_binop(operator: str, left: Any, right: Any) -> None:
    """Refuse a binary operation whose result would exceed the limits."""
    if operator == "*":
        for seq, count in ((left, right), (right, left)):
            if _is_sequence(seq) and isinstance(count, int) and count > 0:
                if count > MAX_TEMPLATE_VALUE_LENGTH:
                    raise _refuse("Repetition")
                if _measure(seq, MAX_TEMPLATE_VALUE_LENGTH // count) * count > (
                    MAX_TEMPLATE_VALUE_LENGTH
                ):
                    raise _refuse("Repetition")
        if _int_bits(left) + _int_bits(right) > MAX_TEMPLATE_INT_BITS:
            raise _refuse("Multiplication")
    elif operator == "**":
        if (
            isinstance(left, int)
            and isinstance(right, int)
            and right > 0
            and abs(left) > 1
            and (right > MAX_TEMPLATE_INT_BITS or left.bit_length() * right > MAX_TEMPLATE_INT_BITS)
        ):
            raise _refuse("Exponentiation")
    elif operator == "%":
        if isinstance(left, _TEXT_TYPES):
            check_percent_format(left, right)
    elif (
        operator == "+"
        and _is_sequence(left)
        and _is_sequence(right)
        and len(left) + len(right) > MAX_TEMPLATE_VALUE_LENGTH
    ):
        raise _refuse("Concatenation")


def check_length(value: Any, what: str) -> Any:
    """Return ``value``, or refuse it when it is longer than the limit."""
    if _is_sequence(value) and len(value) > MAX_TEMPLATE_VALUE_LENGTH:
        raise _refuse(what)
    return value


class _BoundedCodeGenerator(CodeGenerator):
    """Route ``~`` concatenation through a check, and write non-finite floats as literals."""

    def visit_Concat(self, node: Concat, frame: Frame) -> None:
        # Same join function as Jinja's own code generator picks; the operands
        # are passed separately so their lengths are checked before joining.
        if frame.eval_ctx.volatile:
            func_name = "(markup_join if context.eval_ctx.volatile else str_join)"
        elif frame.eval_ctx.autoescape:
            func_name = "markup_join"
        else:
            func_name = "str_join"
        self.write(f"environment.checked_concat({func_name}, (")
        for arg in node.nodes:
            self.visit(arg, frame)
            self.write(", ")
        self.write("))")

    def visit_Const(self, node: Const, frame: Frame) -> None:
        # Jinja writes a float constant as ``str(value)`` and a folded list,
        # tuple or dict as ``repr(value)``, so a float that overflows
        # (``1e999``) or folds to NaN (``1e999 - 1e999``) becomes the bare
        # name ``inf`` or ``nan`` in the generated module, and rendering it
        # raises ``NameError``. Write a literal Python parses back instead.
        value = node.as_const(frame.eval_ctx)
        if _holds_non_finite_float(value):
            self.write(_python_literal(value))
        else:
            super().visit_Const(node, frame)


def _holds_non_finite_float(value: Any) -> bool:
    """Whether ``value`` is, or a folded list, tuple or dict holds, an infinite or NaN float."""
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, (list, tuple)):
        return any(_holds_non_finite_float(item) for item in value)
    if isinstance(value, dict):
        return any(
            _holds_non_finite_float(k) or _holds_non_finite_float(v) for k, v in value.items()
        )
    return False


def _python_literal(value: Any) -> str:
    """Python source for a folded constant, with non-finite floats as parseable literals."""
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            return "(1e999 - 1e999)"
        return "(-1e999)" if value < 0 else "(1e999)"
    if isinstance(value, list):
        return "[" + ", ".join(_python_literal(item) for item in value) + "]"
    if isinstance(value, tuple):
        return "(" + "".join(f"{_python_literal(item)}, " for item in value) + ")"
    if isinstance(value, dict):
        pairs = (f"{_python_literal(k)}: {_python_literal(v)}" for k, v in value.items())
        return "{" + ", ".join(pairs) + "}"
    return repr(value)


def check_replace(text: Any, old: Any, new: Any, count: Any = None) -> None:
    """Refuse ``text.replace(old, new)`` when the result would exceed the limit."""
    if not (
        all(isinstance(part, str) for part in (text, old, new))
        or all(isinstance(part, bytes | bytearray) for part in (text, old, new))
    ):
        return
    if len(new) <= len(old):
        return
    hits = text.count(old)
    if isinstance(count, int) and count >= 0:
        hits = min(hits, count)
    if len(text) + hits * (len(new) - len(old)) > MAX_TEMPLATE_VALUE_LENGTH:
        raise _refuse("Replacement")


def check_expandtabs(text: str | bytes | bytearray, tabsize: Any = 8) -> None:
    """Refuse ``text.expandtabs(tabsize)`` when the result would exceed the limit.

    Counts the expanded length the way Python expands it (the column restarts
    after each line break) without building the result.
    """
    if not isinstance(tabsize, int):
        return
    if not isinstance(text, str):
        text = bytes(text).decode("latin-1")  # one character per byte
    tabs = text.count("\t")
    if tabs == 0 or tabsize <= 1 or len(text) + tabs * tabsize <= MAX_TEMPLATE_VALUE_LENGTH:
        return
    length = column = last = 0
    for match in _TAB_OR_BREAK.finditer(text):
        segment = match.start() - last
        length += segment
        column += segment
        if match.group() == "\t":
            pad = tabsize - column % tabsize
            length += pad
            column += pad
        else:
            length += 1
            column = 0
        last = match.end()
        if length > MAX_TEMPLATE_VALUE_LENGTH:
            raise _refuse("str.expandtabs()")
    if length + len(text) - last > MAX_TEMPLATE_VALUE_LENGTH:
        raise _refuse("str.expandtabs()")


def _check_width(name: str, width: Any) -> None:
    if isinstance(width, int) and width > MAX_TEMPLATE_VALUE_LENGTH:
        raise _refuse(f"The {name} filter")


def _check_indent(value: Any, width: Any = 4, *_args: Any, **_kwargs: Any) -> None:
    prefix = len(width) if isinstance(width, str) else width if isinstance(width, int) else 0
    if prefix <= 0:
        return
    if prefix > MAX_TEMPLATE_VALUE_LENGTH:
        raise _refuse("The indent filter")
    text = str(value)
    # Line boundaries as str.splitlines() sees them ("\r\n" is one), plus the
    # line the filter appends and a prefix for the first line.
    breaks = sum(text.count(char) for char in _LINE_BREAKS) - text.count("\r\n")
    if len(text) + 1 + prefix * (breaks + 2) > MAX_TEMPLATE_VALUE_LENGTH:
        raise _refuse("The indent filter")


def _check_format(value: Any, *args: Any, **kwargs: Any) -> None:
    check_percent_format(str(value), kwargs or tuple(args))


def _width_checker(name: str, keyword: str) -> Callable[..., None]:
    def check(_value: Any, width: Any = None, *_args: Any, **kwargs: Any) -> None:
        _check_width(name, kwargs.get(keyword, width))

    return check


# Filter name -> check run on the filter's arguments (after the filtered value).
_FILTER_CHECKS: dict[str, Callable[..., None]] = {
    "center": _width_checker("center", "width"),
    "batch": _width_checker("batch", "linecount"),
    "slice": _width_checker("slice", "slices"),
    "indent": _check_indent,
    "format": _check_format,
}


def _bounded_filter(func: Callable[..., Any], check: Callable[..., None]) -> Callable[..., Any]:
    # A filter marked pass_context/pass_eval_context/pass_environment gets
    # that object first; the filtered value follows it.
    skip = 1 if getattr(func, "jinja_pass_arg", None) is not None else 0

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        check(*args[skip:], **kwargs)
        return func(*args, **kwargs)

    wrapper.__dict__.update(func.__dict__)  # keeps the jinja_pass_arg marker
    wrapper.__name__ = getattr(func, "__name__", "filter")
    wrapper.__doc__ = func.__doc__
    return wrapper


@pass_eval_context
def _bounded_replace(
    eval_ctx: EvalContext, s: Any, old: Any, new: Any, count: int | None = None
) -> str:
    """Jinja's ``replace`` filter, refusing a result over the limit before building it."""
    if count is None:
        count = -1
    if not eval_ctx.autoescape:
        text, old, new = str(s), str(old), str(new)
    else:
        # Coerce the way Jinja's filter does; Markup.replace escapes its arguments.
        if hasattr(old, "__html__") or hasattr(new, "__html__") and not hasattr(s, "__html__"):
            text = escape(s)
        else:
            text = soft_str(s)
        old, new = soft_str(old), soft_str(new)
        if isinstance(text, Markup):
            old, new = escape(old), escape(new)
    check_replace(text, old, new, count)
    return text.replace(old, new, count)


@pass_eval_context
def _bounded_join(
    eval_ctx: EvalContext, value: Iterable[Any], d: str = "", attribute: str | int | None = None
) -> str:
    """Jinja's ``join`` filter, counting the length while it reads the items."""
    if attribute is not None:
        value = map(make_attrgetter(eval_ctx.environment, attribute), value)
    separator = len(str(d))
    items: list[Any] = []
    texts: list[str] = []
    total = 0
    for item in value:
        text = str(item)
        total += len(text) + (separator if texts else 0)
        if total > MAX_TEMPLATE_VALUE_LENGTH:
            raise _refuse("The join filter")
        items.append(item)
        texts.append(text)
    if not eval_ctx.autoescape:
        return str(d).join(texts)
    # Escaping can lengthen the text, so the result is measured as well.
    return check_length(sync_do_join(eval_ctx, items, d), "The join filter")


# The line Jinja writes at the end of a generated module, mapping template
# lines to the lines of the code generated for them.
_DEBUG_INFO_RE = re.compile(r"^debug_info = '([0-9=&]*)'$", re.MULTILINE)


def _template_lineno(source: str, code_lineno: int | None) -> int:
    """Return the template line that generated line ``code_lineno`` of ``source``.

    Reads the map the way :meth:`jinja2.Template.get_corresponding_lineno` does.
    """
    match = _DEBUG_INFO_RE.search(source)
    template_lineno = 1
    if match is None or code_lineno is None:
        return template_lineno
    for pair in filter(None, match.group(1).split("&")):
        template_line, _, code_line = pair.partition("=")
        if int(code_line) > code_lineno:
            break
        template_lineno = int(template_line)
    return template_lineno


class BoundedSandboxedEnvironment(SandboxedEnvironment):
    """A :class:`SandboxedEnvironment` that refuses to build oversized values."""

    intercepted_binops = frozenset({"*", "**", "%", "+"})
    code_generator_class = _BoundedCodeGenerator

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for name, check in _FILTER_CHECKS.items():
            self.filters[name] = _bounded_filter(self.filters[name], check)
        self.filters["replace"] = _bounded_replace
        self.filters["join"] = _bounded_join

    def _compile(self, source: str, filename: str) -> types.CodeType:
        """Compile the generated module, reporting code Python refuses as a template error.

        Jinja's parser accepts a few expressions its code generator cannot
        write as Python, such as a slice inside a tuple subscript
        (``x[1, :]``), and Python then refuses the module with a plain
        :class:`SyntaxError`. It is raised as the :class:`TemplateSyntaxError`
        it is, on the template line that produced it, so callers that handle
        template syntax errors handle this one too.
        """
        try:
            return super()._compile(source, filename)
        except SyntaxError as exc:
            raise TemplateSyntaxError(
                "Jinja cannot compile this expression",
                _template_lineno(source, exc.lineno),
            ) from exc

    def call_binop(self, context: Context, operator: str, left: Any, right: Any) -> Any:
        """Run an intercepted operator after checking the size of its result."""
        check_binop(operator, left, right)
        result = super().call_binop(context, operator, left, right)
        if operator == "%":
            # Formatting estimates the size of a printed value; measure the result too.
            check_length(result, "String formatting")
        return result

    def checked_concat(self, join: Callable[[Iterable[Any]], str], parts: tuple[Any, ...]) -> Any:
        """Join the operands of a ``~`` concatenation, refusing an oversized result.

        The operands are converted to text and measured before they are joined.
        """
        texts = [soft_str(part) for part in parts]
        if sum(len(text) for text in texts) > MAX_TEMPLATE_VALUE_LENGTH:
            raise _refuse("Concatenation")
        return check_length(join(texts), "Concatenation")

    def call(self, context: Context, obj: Any, /, *args: Any, **kwargs: Any) -> Any:
        """Call ``obj`` from a template, checking the str methods that grow a value."""
        if isinstance(obj, types.BuiltinMethodType) and isinstance(obj.__self__, _TEXT_TYPES):
            if obj.__name__ in _PADDING_METHODS:
                for arg in [*args, *kwargs.values()]:
                    if isinstance(arg, int) and arg > MAX_TEMPLATE_VALUE_LENGTH:
                        raise _refuse(f"str.{obj.__name__}()")
            elif obj.__name__ == "expandtabs":
                check_expandtabs(obj.__self__, *args, **kwargs)
            elif obj.__name__ == "replace":
                check_replace(obj.__self__, *args, **kwargs)
        return super().call(context, obj, *args, **kwargs)

    def wrap_str_format(self, value: Any) -> Callable[..., str] | None:
        """Sandbox ``str.format``/``format_map`` and check their output size first."""
        wrapped = super().wrap_str_format(value)
        if wrapped is None:
            return None
        fmt: str = value.__self__
        is_format_map = value.__name__ == "format_map"
        formatter = SandboxedFormatter(self)

        def checked(*args: Any, **kwargs: Any) -> str:
            if is_format_map:
                if len(args) == 1 and not kwargs:
                    check_str_format(formatter, fmt, (), args[0])
            else:
                check_str_format(formatter, fmt, args, kwargs)
            # A Markup format escapes its values, which can lengthen them.
            return check_length(wrapped(*args, **kwargs), "String formatting")

        return checked
