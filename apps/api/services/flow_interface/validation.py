# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Per-field validation engine for the Flow Interface Builder.

Validations are authored per field and stored verbatim inside the field node's
``config["validations"]`` list, so they round-trip through the compiled
contract without any envelope changes.  Each rule has the shape::

    {
      "id": "v1",
      "op": "gt",
      "operand": {"kind": "value", "value": 0},
      "operand2": {"kind": "value", "value": 0},   # only for mod_eq
      "message": "Must be positive"                  # optional override
    }

Operands resolve to a comparison value:

* ``{"kind": "value", "value": ...}``          — literal
* ``{"kind": "field", "field_id": "max"}``     — another submitted form value
* ``{"kind": "variable", "ref": "{{ vars.x }}"}`` — a global variable (vars only)

The engine is authoritative: it runs in the API resolver at run-creation time.
``{{ secret(...) }}`` / ``{{ env(...) }}`` references are worker-only and are
rejected at authoring time (see :func:`validate_rule_definitions`).
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from packages.core.templates import contains_jinja
from packages.core.templates.filters import compile_linear_regex
from packages.core.time_window import TIME_WINDOW_FIELD_TYPE, TimeWindowError, parse_time_window

# ── Operator catalogs (exposed to the UI via field-type manifests) ────────────

# Unary ops take no operand; binary take ``operand``; ternary take operand+operand2.
_NUMBER_OPS: dict[str, str] = {
    "eq": "binary",
    "ne": "binary",
    "gt": "binary",
    "lt": "binary",
    "gte": "binary",
    "lte": "binary",
    "mod_eq": "ternary",  # value % operand == operand2
}

_TEXT_OPS: dict[str, str] = {
    "eq": "binary",
    "ne": "binary",
    "regex": "binary",
    "not_regex": "binary",
    "len_eq": "binary",
    "len_gt": "binary",
    "len_lt": "binary",
    "len_gte": "binary",
    "len_lte": "binary",
    "allowed_chars": "binary",
    "forbidden_chars": "binary",
    "starts_with": "binary",
    "ends_with": "binary",
    "contains": "binary",
    "not_contains": "binary",
    "is_lower": "unary",
    "is_upper": "unary",
    "single_line": "unary",
    "multi_line": "unary",
    # Ready-made formats, so a form needs no hand-written pattern for them.
    "is_ipv4": "unary",
    "is_ipv6": "unary",
    "is_ip": "unary",
    "is_cidr": "unary",
    "is_hostname": "unary",
    "is_mac": "unary",
    "is_email": "unary",
    "is_url": "unary",
}

# Single-select: only equality (compare to a literal option or another field).
# Membership against the option set is enforced separately in EnumField.resolve_value.
_ENUM_OPS: dict[str, str] = {
    "eq": "binary",
    "ne": "binary",
}

# Multi-select: cardinality of the selection plus presence/absence of an option.
_MULTI_ENUM_OPS: dict[str, str] = {
    "count_eq": "binary",
    "count_gte": "binary",
    "count_lte": "binary",
    "includes": "binary",
    "excludes": "binary",
}

# Repository file: how many files, and what each picked file must be. The
# per-file rules hold when every file holds them; size, content type, metadata
# and checksums are known only for a file the API looked up (a file named by a
# template is skipped, as the worker renders it later).
_FILE_OPS: dict[str, str] = {
    "count_eq": "binary",
    "count_gte": "binary",
    "count_lte": "binary",
    "name_regex": "binary",
    "ext_in": "binary",
    "size_lte": "binary",
    "size_gte": "binary",
    "content_type_eq": "binary",
    "metadata_eq": "ternary",  # metadata[operand] == operand2
    "has_md5": "unary",
    "has_sha512": "unary",
}

# Maintenance window: how long it is, how soon it starts, and on which days
# and hours it may lie. Days and hours are read in the window's own time zone.
_WINDOW_OPS: dict[str, str] = {
    "duration_gte": "binary",  # minutes
    "duration_lte": "binary",
    "lead_gte": "binary",  # minutes from now to the start
    "lead_lte": "binary",
    "weekday_in": "binary",  # "mon, tue, sat"
    "within_hours": "ternary",  # between operand and operand2, "22:00" and "06:00"
}

# Device target: how many devices, and what each picked device must be. Run
# creation checks them on the devices it loaded (a device query's matches
# included); the run form holds only device ids, so it checks the count.
DEVICE_FIELD_TYPE = "inventory.device"
_DEVICE_OPS: dict[str, str] = {
    "count_eq": "binary",
    "count_gte": "binary",
    "count_lte": "binary",
    "platform_in": "binary",  # "iosxe, nxos"
    "same_site": "unary",
    "tag_eq": "ternary",  # effective tag[operand] == operand2
    "state_in": "binary",  # "active" / "maintenance" / "disabled"
    "is_synced": "unary",  # still reported by its inventory source
}

#: Device maintenance states a ``state_in`` rule can name.
DEVICE_STATES = ("active", "maintenance", "disabled")

_OPS_BY_TYPE: dict[str, dict[str, str]] = {
    "core.number": _NUMBER_OPS,
    "core.text": _TEXT_OPS,
    "core.enum": _ENUM_OPS,
    "core.multi_enum": _MULTI_ENUM_OPS,
    "files.repository_file": _FILE_OPS,
    TIME_WINDOW_FIELD_TYPE: _WINDOW_OPS,
    DEVICE_FIELD_TYPE: _DEVICE_OPS,
}

#: Operators whose operand is a regular expression.
_REGEX_OPS = frozenset({"regex", "not_regex", "name_regex"})

#: A file size rule's operand is in megabytes of this many bytes (as the UI
#: shows sizes).
BYTES_PER_MB = 1024 * 1024

_VAR_REF_PATTERN = re.compile(r"^\s*(?:\{\{\s*)?vars\.([A-Za-z_][A-Za-z0-9_]*)\s*(?:\}\})?\s*$")
_FORBIDDEN_REF_PATTERN = re.compile(r"\b(secret|env|file)\s*\(")

# ── ReDoS guard (mirrors the client) ──────────────────────────────────────────
#
# The API runs author-supplied ``regex``/``not_regex`` patterns synchronously in
# the async resolver — on every run creation and on every ``preview-resolve``
# keystroke. A catastrophic pattern would block the event loop. This heuristic
# is a faithful port of ``isSafeClientRegexPattern`` in
# ``apps/ui/src/pages/FlowInterfaceBuilder/validation.ts`` so the browser and the
# server agree on which patterns are cheap enough to run; unsafe patterns are
# skipped server-side exactly as the client skips them (the regex rule simply
# does not get enforced rather than risking a hang). It rejects suspicious
# constructs rather than trying to prove safety.
_MAX_REGEX_PATTERN_LENGTH = 256
# Regex rules match with RE2 (linear time) and check values up to this length;
# a longer value fails the rule.
_MAX_REGEX_SUBJECT_LENGTH = 65_536
_BACKREFERENCE_PATTERN = re.compile(r"\\[1-9]")
_REGEX_QUANTIFIER_PATTERN = re.compile(r"^\{\d+(,\d*)?\}\??")


def _regex_quantifier_len(pattern: str, index: int) -> int:
    """Return the length of a quantifier token starting at ``index`` (0 if none)."""
    if index >= len(pattern):
        return 0
    ch = pattern[index]
    if ch in ("*", "+", "?"):
        return 1
    if ch != "{":
        return 0
    match = _REGEX_QUANTIFIER_PATTERN.match(pattern[index:])
    return len(match.group(0)) if match else 0


def is_safe_regex_pattern(pattern: str) -> bool:
    """Conservative ReDoS heuristic, kept byte-for-byte aligned with the client.

    Rejects backreferences, lookbehind, over-long patterns, and quantified groups
    that themselves contain a quantifier or an alternation (the classic
    catastrophic-backtracking shapes). Returns ``True`` only when the pattern is
    structurally cheap to run.
    """
    if len(pattern) == 0 or len(pattern) > _MAX_REGEX_PATTERN_LENGTH:
        return False
    if _BACKREFERENCE_PATTERN.search(pattern):
        return False
    if "(?<=" in pattern or "(?<!" in pattern:
        return False

    group_has_inner_quantifier: list[bool] = []
    group_has_alternation: list[bool] = []
    escaped = False
    in_char_class = False
    # Where the last unescaped ``(`` stood: a ``?`` right after it opens a group
    # (``(?:``), while a ``?`` after an escaped ``\(`` repeats it.
    group_opened_at = -1

    index = 0
    length = len(pattern)
    while index < length:
        ch = pattern[index]

        if escaped:
            escaped = False
            index += 1
            continue
        if ch == "\\":
            escaped = True
            index += 1
            continue
        if in_char_class:
            if ch == "]":
                in_char_class = False
            index += 1
            continue
        if ch == "[":
            in_char_class = True
            index += 1
            continue
        if ch == "(":
            group_has_inner_quantifier.append(False)
            group_has_alternation.append(False)
            group_opened_at = index
            index += 1
            continue
        if ch == "|":
            if group_has_alternation:
                group_has_alternation[-1] = True
            index += 1
            continue
        if ch == ")":
            if not group_has_inner_quantifier or not group_has_alternation:
                return False
            group_quantifier = group_has_inner_quantifier.pop()
            group_alternation = group_has_alternation.pop()
            if group_quantifier and group_has_inner_quantifier:
                group_has_inner_quantifier[-1] = True
            quantified_len = _regex_quantifier_len(pattern, index + 1)
            if quantified_len > 0:
                if group_quantifier or group_alternation:
                    return False
                # A quantified group counts as a quantifier inside the group
                # around it, so ((a){1,})+ is caught like (a+)+.
                if group_has_inner_quantifier:
                    group_has_inner_quantifier[-1] = True
                index += quantified_len
            if group_alternation and group_has_alternation:
                group_has_alternation[-1] = True
            index += 1
            continue

        quantifier_len = _regex_quantifier_len(pattern, index)
        if quantifier_len > 0:
            if ch == "?" and group_opened_at == index - 1:
                index += 1
                continue
            if group_has_inner_quantifier:
                group_has_inner_quantifier[-1] = True
            index += quantifier_len
            continue

        index += 1

    return (
        not escaped
        and not in_char_class
        and len(group_has_inner_quantifier) == 0
        and len(group_has_alternation) == 0
    )


# ── Grouped (AND/OR/NOT) logic ────────────────────────────────────────────────
#
# ``config["validations"]`` may be either a flat list of rules (legacy: treated
# as an implicit top-level AND group) or a group tree.  A group has the shape::
#
#     {
#       "combinator": "AND" | "OR" | "NOT",
#       "children": [ <rule> | <group>, ... ],
#       "message": "optional group-level override"
#     }
#
# A node is a *group* when it carries ``combinator``/``children``; otherwise it
# is a leaf *rule* (carrying ``op``).  Nesting is capped at ``_MAX_GROUP_DEPTH``
# levels (root group + nested groups).  Backward compatibility: a plain list (or
# any value without an explicit root group) is normalised to an AND root.
_GROUP_COMBINATORS = frozenset({"AND", "OR", "NOT"})
_MAX_GROUP_DEPTH = 3


def _is_group(node: Any) -> bool:
    """True when a node is a validation group (vs. a leaf rule)."""
    return isinstance(node, dict) and ("children" in node or "combinator" in node)


def _as_root_group(raw: Any) -> dict[str, Any]:
    """Normalise ``config["validations"]`` to a root group.

    A flat list (or anything that is not an explicit group) becomes an implicit
    top-level AND group, preserving the legacy behaviour where every rule had to
    pass.
    """
    if _is_group(raw):
        return raw
    if isinstance(raw, list):
        return {"combinator": "AND", "children": raw}
    return {"combinator": "AND", "children": []}


def ops_for_type(field_type: str) -> dict[str, str]:
    """Return the ``{op: arity}`` catalog for a field type (empty if none)."""
    return _OPS_BY_TYPE.get(field_type, {})


# ── Authoring-time definition validation ──────────────────────────────────────


def validate_rule_definitions(field_type: str, config: dict[str, Any]) -> list[str]:
    """Validate the shape of a field's validation rules.

    Returns human-readable error strings (empty = valid).  Used by the compiler
    to surface authoring problems before a contract is persisted.  Supports both
    the legacy flat list and the AND/OR/NOT group tree.
    """
    rules = config.get("validations")
    if rules is None:
        return []
    if not isinstance(rules, list) and not _is_group(rules):
        return ["'validations' must be a list or a group"]

    catalog = ops_for_type(field_type)
    errors: list[str] = []
    _validate_node(field_type, _as_root_group(rules), catalog, errors, depth=1)
    return errors


def _validate_node(
    field_type: str,
    node: Any,
    catalog: dict[str, str],
    errors: list[str],
    *,
    depth: int,
) -> None:
    """Recursively validate a group or rule node."""
    if _is_group(node):
        if depth > _MAX_GROUP_DEPTH:
            errors.append(
                f"validation groups may not be nested more than {_MAX_GROUP_DEPTH} levels deep"
            )
            return
        combinator = node.get("combinator")
        if combinator not in _GROUP_COMBINATORS:
            errors.append(f"validation group has invalid combinator '{combinator}'")
        children = node.get("children")
        if not isinstance(children, list):
            errors.append("validation group 'children' must be a list")
            return
        for child in children:
            _validate_node(field_type, child, catalog, errors, depth=depth + 1)
        return

    _validate_rule(node, catalog, errors)


def _validate_rule(rule: Any, catalog: dict[str, str], errors: list[str]) -> None:
    """Validate a single leaf rule's shape."""
    if not isinstance(rule, dict):
        errors.append("validation rule must be an object")
        return
    op = rule.get("op")
    if not isinstance(op, str) or op not in catalog:
        errors.append(f"validation rule has unknown operator '{op}'")
        return

    arity = catalog[op]
    operand = rule.get("operand")
    operand2 = rule.get("operand2")

    if arity == "unary":
        if operand is not None:
            errors.append(f"validation '{op}' does not take an operand")
    else:
        err = _validate_operand_shape(op, operand)
        if err:
            errors.append(err)
        if arity == "ternary":
            err2 = _validate_operand_shape(op, operand2, suffix=" (remainder)")
            if err2:
                errors.append(err2)

    # regex operands must compile
    if op in _REGEX_OPS and isinstance(operand, dict) and operand.get("kind") == "value":
        pattern = operand.get("value")
        if isinstance(pattern, str):
            try:
                re.compile(pattern)
            except re.error as exc:
                errors.append(f"validation '{op}' has invalid regex: {exc}")
            else:
                if not is_safe_regex_pattern(pattern):
                    errors.append(f"validation '{op}' uses an unsupported unsafe regex pattern")
                else:
                    try:
                        compile_linear_regex(pattern)
                    except ValueError as exc:
                        errors.append(f"validation '{op}' has an unsupported regex: {exc}")
                    # The new file-name rule is held to what the run form runs too.
                    syntax_problem = (
                        _browser_syntax_problem(pattern) if op == "name_regex" else None
                    )
                    if syntax_problem:
                        errors.append(f"validation '{op}' {syntax_problem}")

    # Literal operands of the file and window rules; a field or variable is
    # checked at run time. Each operand is checked on its own, so a bad second
    # literal is caught also when the first operand is a field.
    literal = _literal_operand(operand)
    if op == "within_hours":
        second = _literal_operand(rule.get("operand2"))
        if literal is not None and parse_clock_time(literal) is None:
            errors.append(f"validation '{op}' needs a start time such as 22:00")
        if second is not None and parse_clock_time(second) is None:
            errors.append(f"validation '{op}' needs an end time such as 06:00")
        return
    if literal is None:
        return
    if op in ("size_lte", "size_gte"):
        size = _as_float(literal)
        if size is None or size < 0:
            errors.append(f"validation '{op}' needs a size in MB of 0 or more")
    elif op == "ext_in" and not parse_extensions(literal):
        errors.append(f"validation '{op}' needs at least one extension, e.g. bin, pkg")
    elif op == "metadata_eq" and not str(literal).strip():
        errors.append(f"validation '{op}' needs an attribute name")
    elif op in ("duration_gte", "duration_lte", "lead_gte", "lead_lte"):
        minutes = parse_minutes(literal)
        if minutes is None or minutes < 0:
            errors.append(f"validation '{op}' needs a number of minutes of 0 or more")
    elif op == "weekday_in" and not parse_weekdays(literal):
        errors.append(f"validation '{op}' needs at least one day, e.g. sat, sun")
    elif op == "platform_in" and not parse_names(literal):
        errors.append(f"validation '{op}' needs at least one platform, e.g. iosxe, nxos")
    elif op == "tag_eq" and not str(literal).strip():
        errors.append(f"validation '{op}' needs a tag name")
    elif op == "state_in":
        states = parse_names(literal)
        unknown = [state for state in states if state not in DEVICE_STATES]
        if not states or unknown:
            errors.append(f"validation '{op}' needs states from: {', '.join(DEVICE_STATES)}")


def _literal_operand(operand: Any) -> Any:
    """An operand's literal value; None for a field or variable operand."""
    if isinstance(operand, dict) and operand.get("kind") == "value":
        return operand.get("value")
    return None


def _validate_operand_shape(op: str, operand: Any, *, suffix: str = "") -> str | None:
    if not isinstance(operand, dict):
        return f"validation '{op}' requires an operand{suffix}"
    kind = operand.get("kind")
    if kind == "value":
        if operand.get("value") is None:
            return f"validation '{op}' operand{suffix} has no value"
        return None
    if kind == "field":
        if not operand.get("field_id"):
            return f"validation '{op}' operand{suffix} has no field reference"
        return None
    if kind == "variable":
        ref = operand.get("ref")
        if not isinstance(ref, str) or not ref.strip():
            return f"validation '{op}' operand{suffix} has no variable reference"
        if _FORBIDDEN_REF_PATTERN.search(ref):
            return (
                f"validation '{op}' operand{suffix} may not reference secret/env/file "
                "(these resolve on the worker, not at submission time)"
            )
        if _VAR_REF_PATTERN.match(ref) is None:
            return f"validation '{op}' operand{suffix} must reference a global variable (vars.NAME)"
        return None
    return f"validation '{op}' operand{suffix} has unknown kind '{kind}'"


# ── Runtime evaluation ────────────────────────────────────────────────────────


def validate_field_value(
    *,
    field_type: str,
    config: dict[str, Any],
    value: Any,
    values: dict[str, Any],
    variables: dict[str, Any],
) -> list[str]:
    """Evaluate a field's validation rules against a submitted value.

    Returns a list of error messages (empty = valid).  ``value`` is the already
    type-coerced value; ``values`` are all submitted values (for field refs);
    ``variables`` is the global-variable map (for variable refs).  Supports both
    the legacy flat list and the AND/OR/NOT group tree.
    """
    root = _as_root_group(config.get("validations"))
    if not root.get("children"):
        return []

    try:
        _, errors = _eval_node(field_type, root, value, values, variables)
    except _UncheckableRuleError as exc:
        return [str(exc)]
    return errors


class _UncheckableRuleError(Exception):
    """A rule that cannot be evaluated against the value (its message is the reason).

    It fails the whole validation rather than the rule alone, so a NOT or OR
    group can never turn an unchecked rule into an accepted value.
    """


def _eval_node(
    field_type: str,
    node: Any,
    value: Any,
    values: dict[str, Any],
    variables: dict[str, Any],
    *,
    depth: int = 1,
) -> tuple[bool | None, list[str]]:
    """Recursively evaluate a group or rule node.

    Returns ``(is_valid, error_messages)``; ``is_valid`` is None when the node
    could not be checked (a file rule on a file a template names), which no
    group turns into a failure. AND groups collect every failing child's
    message (preserving legacy flat-list behaviour); OR/NOT groups emit a
    single composed message (or the group's ``message`` override). Mirrors
    ``evalNode`` in the client.

    ``depth`` mirrors the authoring-time cap (:data:`_MAX_GROUP_DEPTH`): a tree
    deeper than that can only reach this function via a hand-built contract (the
    builder and ``validate_rule_definitions`` reject it), so we stop recursing
    rather than risk unbounded depth.
    """
    if not _is_group(node):
        return _eval_rule_node(field_type, node, value, values, variables)

    if depth > _MAX_GROUP_DEPTH:
        return True, []  # over-deep group (non-UI input): ignore rather than recurse

    combinator = str(node.get("combinator") or "AND").upper()
    children = node.get("children") or []
    if not isinstance(children, list) or not children:
        return True, []  # empty group is vacuously valid

    results = [
        _eval_node(field_type, child, value, values, variables, depth=depth + 1)
        for child in children
    ]
    override = node.get("message")
    has_override = isinstance(override, str) and bool(override.strip())

    if combinator == "OR":
        if any(ok is True for ok, _ in results):
            return True, []
        if any(ok is None for ok, _ in results):
            return None, []
        msg = (
            override
            if has_override
            else _compose_group_message(field_type, node, values, variables)
        )
        return False, [msg]

    if combinator == "NOT":
        # NOT negates the AND of its children: it fails when every child passes.
        if any(ok is None for ok, _ in results):
            return None, []
        inner_ok = all(ok for ok, _ in results)
        if not inner_ok:
            return True, []
        msg = (
            override
            if has_override
            else _compose_group_message(field_type, node, values, variables)
        )
        return False, [msg]

    # AND (default): all children must pass; collect each failure's message.
    collected: list[str] = []
    ok_all = True
    for ok, errs in results:
        if ok is False:
            ok_all = False
            collected.extend(errs)
    if ok_all:
        return (None if any(ok is None for ok, _ in results) else True), []
    if has_override:
        return False, [override]
    return False, collected


def _eval_rule_node(
    field_type: str,
    rule: Any,
    value: Any,
    values: dict[str, Any],
    variables: dict[str, Any],
) -> tuple[bool | None, list[str]]:
    """Evaluate a single leaf rule, applying its optional ``message`` override."""
    if not isinstance(rule, dict):
        return True, []
    op = rule.get("op")
    catalog = ops_for_type(field_type)
    if not isinstance(op, str) or op not in catalog:
        return True, []

    ok, auto_msg = _eval_rule(field_type, op, rule, value, values, variables)
    if ok is None:
        return None, []
    if ok:
        return True, []
    message = rule.get("message")
    final = message if isinstance(message, str) and message.strip() else auto_msg
    return False, [final]


def _phrase(
    field_type: str,
    node: Any,
    values: dict[str, Any],
    variables: dict[str, Any],
) -> str:
    """Build a short human-readable phrase describing a node (regardless of pass/fail)."""
    if not _is_group(node):
        if not isinstance(node, dict):
            return ""
        op = node.get("op")
        if not isinstance(op, str) or op not in ops_for_type(field_type):
            return ""
        # Use a sample value so the auto-message renders (it is value-independent).
        sample: Any = 0.0 if field_type == "core.number" else ""
        try:
            _, auto = _eval_rule(field_type, op, node, sample, values, variables)
        except _UncheckableRuleError as exc:
            auto = str(exc)
        # Strip the leading "Must " so phrases compose naturally.
        return auto[5:] if auto.startswith("Must ") else auto

    combinator = str(node.get("combinator") or "AND").upper()
    children = node.get("children") or []
    parts = [p for c in children if (p := _phrase(field_type, c, values, variables))]
    if not parts:
        return ""
    if combinator == "NOT":
        return "not (" + " and ".join(parts) + ")"
    sep = " or " if combinator == "OR" else " and "
    joined = sep.join(parts)
    return f"({joined})" if len(parts) > 1 else joined


def _compose_group_message(
    field_type: str,
    group: dict[str, Any],
    values: dict[str, Any],
    variables: dict[str, Any],
) -> str:
    """Auto-compose a failure message for an OR/NOT group from its children."""
    combinator = str(group.get("combinator") or "AND").upper()
    children = group.get("children") or []
    parts = [p for c in children if (p := _phrase(field_type, c, values, variables))]
    if combinator == "OR":
        return "Must satisfy at least one of: " + "; ".join(parts)
    if combinator == "NOT":
        if len(parts) == 1:
            return "Must not satisfy: " + parts[0]
        return "Must not satisfy all of: " + "; ".join(parts)
    return "Must satisfy: " + "; ".join(parts)


def _resolve_operand(
    operand: Any,
    values: dict[str, Any],
    variables: dict[str, Any],
) -> Any:
    if not isinstance(operand, dict):
        return None
    kind = operand.get("kind")
    if kind == "value":
        return operand.get("value")
    if kind == "field":
        return values.get(operand.get("field_id"))
    if kind == "variable":
        ref = operand.get("ref")
        if isinstance(ref, str):
            m = _VAR_REF_PATTERN.match(ref)
            if m:
                return variables.get(m.group(1))
    return None


def _eval_rule(
    field_type: str,
    op: str,
    rule: dict[str, Any],
    value: Any,
    values: dict[str, Any],
    variables: dict[str, Any],
) -> tuple[bool | None, str]:
    """Return ``(is_valid, auto_message)`` for a single rule (None: not checkable)."""
    operand = _resolve_operand(rule.get("operand"), values, variables)

    if field_type == "core.number":
        return _eval_number(op, value, operand, rule, values, variables)
    if field_type == "core.text":
        return _eval_text(op, value, operand)
    if field_type == "core.enum":
        # Single-select equality reuses the text comparison (enum values are strings).
        return _eval_text(op, value, operand)
    if field_type == "core.multi_enum":
        return _eval_multi_enum(op, value, operand)
    if field_type == "files.repository_file":
        return _eval_file(op, value, operand, rule, values, variables)
    if field_type == TIME_WINDOW_FIELD_TYPE:
        return _eval_window(op, value, operand, rule, values, variables)
    if field_type == DEVICE_FIELD_TYPE:
        return _eval_device(op, value, operand, rule, values, variables)
    return True, ""


def _as_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _regex_search(pattern: str, subject: str) -> bool:
    """Whether ``pattern`` matches somewhere in ``subject``.

    Compiles first (cheap): an invalid pattern is an authoring error and still
    fails closed. A *valid* but potentially catastrophic pattern is also
    rejected so the rule never fails open on the request thread. Each of these
    fails the whole validation (see :class:`_UncheckableRuleError`).
    """
    try:
        re.compile(pattern)
    except re.error:
        raise _UncheckableRuleError(f"Invalid regex pattern /{pattern}/") from None
    if not is_safe_regex_pattern(pattern):
        raise _UncheckableRuleError(f"Unsafe regex pattern /{pattern}/")
    try:
        compiled = compile_linear_regex(pattern)
    except ValueError:
        raise _UncheckableRuleError(f"Unsupported regex pattern /{pattern}/") from None
    if len(subject) > _MAX_REGEX_SUBJECT_LENGTH:
        raise _UncheckableRuleError(
            f"Value is longer than {_MAX_REGEX_SUBJECT_LENGTH} characters, "
            f"too long to check against pattern /{pattern}/"
        )
    return compiled.search(subject) is not None


def _browser_syntax_problem(pattern: str) -> str | None:
    """Why the run form's JavaScript cannot run ``pattern`` as the server does, or None.

    Inline flags and Python-style groups (``(?i)``, ``(?P<name>``) and the
    ``\\A`` / ``\\Z`` anchors either fail in JavaScript or mean something
    else there. Only ``(?:``, ``(?=`` and ``(?!`` groups are shared.
    """
    escaped = False
    in_class = False
    for index, ch in enumerate(pattern):
        if escaped:
            escaped = False
            if ch in "AZz":
                return f"uses \\{ch}, which the run form cannot run; use ^ or $"
            continue
        if ch == "\\":
            escaped = True
        elif in_class:
            in_class = ch != "]"
        elif ch == "[":
            in_class = True
        elif (
            ch == "("
            and pattern[index + 1 : index + 3] not in ("?:", "?=", "?!")
            and (pattern[index + 1 : index + 2] == "?")
        ):
            return (
                "uses an inline flag or named group (such as (?i) or (?P<name>)), "
                "which the run form cannot run"
            )
    return None


def condition_regex(pattern: str) -> Any | None:
    """``pattern`` compiled for a condition; None when it is invalid or unsafe.

    A condition has no error to report at run time, so a pattern it cannot run
    simply does not match (the compiler reports it when the form is saved).
    """
    if not pattern or _browser_syntax_problem(pattern):
        return None
    try:
        re.compile(pattern)
        if not is_safe_regex_pattern(pattern):
            return None
        return compile_linear_regex(pattern)
    except (re.error, ValueError):
        return None


def condition_regex_problem(pattern: Any) -> str | None:
    """Why a condition's pattern cannot be used, or None when it can."""
    if not isinstance(pattern, str) or not pattern:
        return "needs a pattern"
    try:
        re.compile(pattern)
    except re.error as exc:
        return f"has an invalid regex: {exc}"
    if not is_safe_regex_pattern(pattern):
        return "uses an unsupported unsafe regex pattern"
    try:
        compile_linear_regex(pattern)
    except ValueError as exc:
        return f"has an unsupported regex: {exc}"
    return _browser_syntax_problem(pattern)


def _eval_number(
    op: str,
    value: Any,
    operand: Any,
    rule: dict[str, Any],
    values: dict[str, Any],
    variables: dict[str, Any],
) -> tuple[bool, str]:
    v = _as_float(value)
    if v is None:
        return True, ""  # type coercion errors are reported elsewhere

    if op == "mod_eq":
        divisor = _as_float(operand)
        remainder = _as_float(_resolve_operand(rule.get("operand2"), values, variables))
        if divisor is None or divisor == 0 or remainder is None:
            return True, ""
        if divisor < 0:
            divisor = abs(divisor)
        if remainder < 0 or remainder >= divisor:
            return False, f"Must satisfy value % {divisor:g} == {remainder:g}"
        # Compare via the quotient so float rounding (e.g. 0.3 % 0.1) doesn't
        # spuriously fail; mirrors the client evaluator.
        quotient = (v - remainder) / divisor
        ok = math.isclose(quotient, round(quotient), rel_tol=0.0, abs_tol=1e-9)
        return ok, f"Must satisfy value % {divisor:g} == {remainder:g}"

    o = _as_float(operand)
    if o is None:
        return True, ""

    checks: dict[str, tuple[bool, str]] = {
        "eq": (v == o, f"Must equal {o:g}"),
        "ne": (v != o, f"Must not equal {o:g}"),
        "gt": (v > o, f"Must be greater than {o:g}"),
        "lt": (v < o, f"Must be less than {o:g}"),
        "gte": (v >= o, f"Must be ≥ {o:g}"),
        "lte": (v <= o, f"Must be ≤ {o:g}"),
    }
    return checks.get(op, (True, ""))


def _eval_text(op: str, value: Any, operand: Any) -> tuple[bool, str]:
    s = "" if value is None else str(value)
    operand_s = "" if operand is None else str(operand)

    if op == "eq":
        return s == operand_s, f"Must equal '{operand_s}'"
    if op == "ne":
        return s != operand_s, f"Must not equal '{operand_s}'"
    if op in ("regex", "not_regex"):
        found = _regex_search(operand_s, s)
        if op == "regex":
            return found, f"Must match pattern /{operand_s}/"
        return (not found), f"Must not match pattern /{operand_s}/"
    if op == "starts_with":
        return s.startswith(operand_s), f"Must start with '{operand_s}'"
    if op == "ends_with":
        return s.endswith(operand_s), f"Must end with '{operand_s}'"
    if op == "contains":
        return operand_s in s, f"Must contain '{operand_s}'"
    if op == "not_contains":
        return operand_s not in s, f"Must not contain '{operand_s}'"
    if op == "allowed_chars":
        charset = set(operand_s)
        bad = {c for c in s if c not in charset}
        return (not bad), f"May only contain: {operand_s}"
    if op == "forbidden_chars":
        charset = set(operand_s)
        bad = {c for c in s if c in charset}
        return (not bad), f"May not contain: {operand_s}"
    if op == "is_lower":
        return s == s.lower(), "Must be lowercase"
    if op == "is_upper":
        return s == s.upper(), "Must be uppercase"
    if op == "single_line":
        return ("\n" not in s and "\r" not in s), "Must be a single line"
    if op == "multi_line":
        return ("\n" in s or "\r" in s), "Must span multiple lines"

    if op in _TEXT_FORMATS:
        check, label = _TEXT_FORMATS[op]
        return check(s), f"Must be {label}"

    # length comparisons
    length = len(s)
    operand_n = _as_float(operand)
    if op.startswith("len_") and operand_n is not None:
        target = int(operand_n)
        len_checks: dict[str, tuple[bool, str]] = {
            "len_eq": (length == target, f"Length must equal {target}"),
            "len_gt": (length > target, f"Length must be greater than {target}"),
            "len_lt": (length < target, f"Length must be less than {target}"),
            "len_gte": (length >= target, f"Length must be ≥ {target}"),
            "len_lte": (length <= target, f"Length must be ≤ {target}"),
        }
        return len_checks.get(op, (True, ""))

    return True, ""


# ── Text formats ──────────────────────────────────────────────────────────────
#
# Each check is written out by hand, the same way in ``lib/validation.ts`` and
# ``FlowInterfaceBuilder/validation.ts`` in the UI, so the run form and the
# server accept exactly the same texts. Nothing is trimmed: a value with a
# space around it is not in the format.

_IPV4_OCTET = re.compile(r"(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])")
_IPV6_GROUP = re.compile(r"[0-9a-fA-F]{1,4}")
_PREFIX_LENGTH = re.compile(r"[0-9]{1,3}")
_HOST_LABEL = re.compile(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_MAC_FORMS = (
    re.compile(r"[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}"),
    re.compile(r"[0-9a-fA-F]{2}(-[0-9a-fA-F]{2}){5}"),
    re.compile(r"[0-9a-fA-F]{4}(\.[0-9a-fA-F]{4}){2}"),
)
_EMAIL_ATOM = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+")
_URL = re.compile(r"[hH][tT][tT][pP][sS]?://(\[[^\]]*\]|[^/?#:\[\]@]+)(:[0-9]{1,5})?([/?#].*)?")


def is_ipv4(text: str) -> bool:
    """A dotted IPv4 address: four numbers 0-255 with no leading zeros."""
    parts = text.split(".")
    return len(parts) == 4 and all(_IPV4_OCTET.fullmatch(part) for part in parts)


def _count_ipv6_groups(part: str, allow_ipv4_tail: bool) -> int | None:
    if part == "":
        return 0
    groups = part.split(":")
    count = 0
    for index, group in enumerate(groups):
        if "." in group:
            # An IPv4 tail (::ffff:192.0.2.1) stands for the last two groups.
            if not allow_ipv4_tail or index != len(groups) - 1 or not is_ipv4(group):
                return None
            count += 2
        elif _IPV6_GROUP.fullmatch(group):
            count += 1
        else:
            return None
    return count


def is_ipv6(text: str) -> bool:
    """An IPv6 address, ``::`` and an IPv4 tail allowed; no zone (``%eth0``)."""
    halves = text.split("::")
    if len(halves) > 2:
        return False
    if len(halves) == 2:
        left = _count_ipv6_groups(halves[0], False)
        right = _count_ipv6_groups(halves[1], True)
        return left is not None and right is not None and left + right <= 7
    return _count_ipv6_groups(text, True) == 8


def is_ip(text: str) -> bool:
    """An IPv4 or IPv6 address."""
    return is_ipv4(text) or is_ipv6(text)


def is_cidr(text: str) -> bool:
    """An address with a prefix length, such as ``10.0.0.0/24`` (host bits allowed)."""
    address, slash, prefix = text.partition("/")
    if not slash or not _PREFIX_LENGTH.fullmatch(prefix):
        return False
    bits = int(prefix)
    if is_ipv4(address):
        return bits <= 32
    return is_ipv6(address) and bits <= 128


def is_hostname(text: str) -> bool:
    """A host name: letters, digits and hyphens in dot-separated labels (RFC 1123)."""
    if not 1 <= len(text) <= 253:
        return False
    return all(_HOST_LABEL.fullmatch(label) for label in text.split("."))


def is_mac(text: str) -> bool:
    """A MAC address as ``aa:bb:cc:dd:ee:ff``, ``aa-bb-cc-dd-ee-ff`` or ``aabb.ccdd.eeff``."""
    return any(form.fullmatch(text) for form in _MAC_FORMS)


def _is_printable_ascii(text: str) -> bool:
    return all("!" <= ch <= "~" for ch in text)


def is_email(text: str) -> bool:
    """An e-mail address: a name of dot-separated atoms, ``@`` and a host name with a dot."""
    if not _is_printable_ascii(text):
        return False
    name, at, host = text.rpartition("@")
    if not at or not 1 <= len(name) <= 64:
        return False
    # Dot-separated atoms (RFC 5322); a quoted name ("a b"@x) is not accepted.
    if not all(_EMAIL_ATOM.fullmatch(atom) for atom in name.split(".")):
        return False
    return "." in host and is_hostname(host)


def is_url(text: str) -> bool:
    """An ``http://`` or ``https://`` address with a host, and no spaces."""
    if not _is_printable_ascii(text):
        return False
    match = _URL.fullmatch(text)
    if match is None:
        return False
    host, port = match.group(1), match.group(2)
    if port is not None and not 1 <= int(port[1:]) <= 65535:
        return False
    if host.startswith("["):
        return is_ipv6(host[1:-1])
    return is_hostname(host)


#: Format rule → its check and how the message names it ("Must be …").
_TEXT_FORMATS: dict[str, tuple[Any, str]] = {
    "is_ipv4": (is_ipv4, "an IPv4 address, e.g. 192.0.2.10"),
    "is_ipv6": (is_ipv6, "an IPv6 address, e.g. 2001:db8::1"),
    "is_ip": (is_ip, "an IP address, e.g. 192.0.2.10 or 2001:db8::1"),
    "is_cidr": (is_cidr, "a network with a prefix length, e.g. 10.0.0.0/24"),
    "is_hostname": (is_hostname, "a host name, e.g. core-sw1.example.net"),
    "is_mac": (is_mac, "a MAC address, e.g. 00:1a:2b:3c:4d:5e"),
    "is_email": (is_email, "an e-mail address"),
    "is_url": (is_url, "a web address starting with http:// or https://"),
}


# ── Maintenance window rules ──────────────────────────────────────────────────

_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_WEEKDAY_FULL = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WEEKDAY_LABELS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_CLOCK_TIME = re.compile(r"([01]?[0-9]|2[0-3]):([0-5][0-9])")
_MINUTES_PER_DAY = 1440


def parse_weekdays(raw: Any) -> list[int]:
    """The weekdays ``raw`` lists (0 = Monday), in week order.

    Commas, semicolons and spaces separate them; a day is named by its first
    three letters or in full, in any letter case: ``"Sat, sunday"``.
    """
    if raw is None:
        return []
    text = " ".join(map(str, raw)) if isinstance(raw, list) else str(raw)
    days: set[int] = set()
    for part in re.split(r"[,;\s]+", text):
        name = part.strip().lower()
        for index, day in enumerate(_WEEKDAYS):
            if name == day or name == _WEEKDAY_FULL[index]:
                days.add(index)
    return sorted(days)


_PLAIN_DECIMAL = re.compile(r"[0-9]+(\.[0-9]+)?")


def parse_minutes(raw: Any) -> float | None:
    """A number of minutes: a number, or text of plain digits such as ``"90"`` or ``"1.5"``.

    Stricter than ``float()`` so the run form reads the same limits: text such
    as ``"1_0"``, ``"1e3"`` or ``" 10"`` is no number here.
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw) if math.isfinite(raw) else None
    if isinstance(raw, str) and _PLAIN_DECIMAL.fullmatch(raw):
        return float(raw)
    return None


def parse_clock_time(raw: Any) -> int | None:
    """Minutes after midnight of a time of day such as ``"22:00"``; None when not one."""
    if not isinstance(raw, str):
        return None
    match = _CLOCK_TIME.fullmatch(raw.strip())
    if match is None:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


def format_minutes(minutes: float) -> str:
    """``90`` as ``"1 h 30 min"`` (as the window input shows a length)."""
    whole = round(minutes)
    hours, rest = divmod(whole, 60)
    if hours and rest:
        return f"{hours} h {rest} min"
    if hours:
        return f"{hours} h"
    return f"{rest} min"


def _clock_label(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _join_or(parts: list[str]) -> str:
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " or " + parts[-1]


def _eval_window(
    op: str,
    value: Any,
    operand: Any,
    rule: dict[str, Any],
    values: dict[str, Any],
    variables: dict[str, Any],
    now: datetime | None = None,
) -> tuple[bool | None, str]:
    """Evaluate a maintenance window rule.

    ``value`` is the window as the field resolved it (UTC instants and the
    zone it was set in). The length counts real minutes; days and hours of the
    day are read on the wall clock of the window's zone. A rule whose operand
    is missing or unusable (an empty field it compares with) is not checked
    (None), so a NOT group around it does not turn it into an error.
    """
    try:
        window = parse_time_window(value)
    except TimeWindowError:
        window = None  # no window to check: only the message is wanted
    length = (window.end - window.start).total_seconds() / 60 if window else 0.0

    if op in ("duration_gte", "duration_lte", "lead_gte", "lead_lte"):
        limit = parse_minutes(operand)
        if limit is None or limit < 0:
            return None, ""  # no usable limit (an empty field): not checked
        shown = format_minutes(limit)
        if op == "duration_gte":
            return (window is None or length >= limit), f"Must be at least {shown} long"
        if op == "duration_lte":
            return (window is None or length <= limit), f"Must be at most {shown} long"
        moment = now or datetime.now(UTC)
        lead = (window.start - moment).total_seconds() / 60 if window else 0.0
        if op == "lead_gte":
            return (window is None or lead >= limit), f"Must start at least {shown} from now"
        return (window is None or lead <= limit), f"Must start at most {shown} from now"

    local_start: datetime | None = None
    if window is not None:
        try:
            local_start = window.start.astimezone(ZoneInfo(window.timezone))
        except (ZoneInfoNotFoundError, ValueError, OSError):
            local_start = window.start

    if op == "weekday_in":
        days = parse_weekdays(operand)
        if not days:
            return None, ""
        message = f"Must start on {_join_or([_WEEKDAY_LABELS[day] for day in days])}"
        return (local_start is None or local_start.weekday() in days), message

    if op == "within_hours":
        opens = parse_clock_time(operand)
        closes = parse_clock_time(_resolve_operand(rule.get("operand2"), values, variables))
        if opens is None or closes is None:
            return None, ""
        message = f"Must lie between {_clock_label(opens)} and {_clock_label(closes)}"
        if local_start is None:
            return True, message
        # The daily span, which may cross midnight (22:00 to 06:00); the same
        # time twice is the whole day, which any window lies in.
        span = (closes - opens) % _MINUTES_PER_DAY
        if span == 0:
            return True, message
        # Compared on the wall clock of the window's zone, seconds included:
        # on the night the clocks change, 22:00 to 06:00 is 7 or 9 real hours.
        assert window is not None  # local_start is set only for a window
        start_wall = local_start.replace(tzinfo=None)
        end_wall = window.end.astimezone(local_start.tzinfo).replace(tzinfo=None)
        since_midnight = start_wall - start_wall.replace(hour=0, minute=0, second=0, microsecond=0)
        offset = (since_midnight - timedelta(minutes=opens)) % timedelta(days=1)
        opening_wall = start_wall - offset
        closing_wall = opening_wall + timedelta(minutes=span)
        # Both ends are checked: in the hour the clocks repeat, a window can
        # end at an earlier wall-clock time than it starts.
        inside = offset < timedelta(minutes=span) and opening_wall <= end_wall <= closing_wall
        return inside, message

    return True, ""


def _eval_multi_enum(op: str, value: Any, operand: Any) -> tuple[bool, str]:
    """Evaluate a multi-select rule against the selected values.

    ``value`` is the (already type-coerced) selection — normally a list, but a
    bare scalar or empty value is tolerated. ``count_*`` ops compare the number
    of selections; ``includes`` / ``excludes`` test membership of one option.
    """
    if isinstance(value, list):
        items = value
    elif value in (None, ""):
        items = []
    else:
        items = [value]
    selected = [str(item) for item in items]
    count = len(selected)

    if op in ("count_eq", "count_gte", "count_lte"):
        target_n = _as_float(operand)
        if target_n is None:
            return True, ""
        target = int(target_n)
        count_checks: dict[str, tuple[bool, str]] = {
            "count_eq": (count == target, f"Must select exactly {target}"),
            "count_gte": (count >= target, f"Must select at least {target}"),
            "count_lte": (count <= target, f"Must select at most {target}"),
        }
        return count_checks.get(op, (True, ""))

    operand_s = "" if operand is None else str(operand)
    if op == "includes":
        return (operand_s in selected), f"Must include '{operand_s}'"
    if op == "excludes":
        return (operand_s not in selected), f"Must not include '{operand_s}'"

    return True, ""


# ── Repository file rules ─────────────────────────────────────────────────────


def parse_extensions(raw: Any) -> list[str]:
    """The file extensions ``raw`` lists, lowercase and without leading dots.

    Commas, semicolons and spaces separate them: ``"bin, .pkg tar.gz"`` lists
    ``bin``, ``pkg`` and ``tar.gz``; a list such as ``["bin", "pkg"]`` is
    read the same way.
    """
    if raw is None:
        return []
    # A list (the condition editor stores one) is read like its items joined.
    text = " ".join(map(str, raw)) if isinstance(raw, list) else str(raw)
    parts = re.split(r"[,;\s]+", text)
    extensions: list[str] = []
    for part in parts:
        extension = part.strip().lstrip(".").lower()
        if extension and extension not in extensions:
            extensions.append(extension)
    return extensions


def has_extension(filename: str, extensions: list[str]) -> bool:
    """Whether ``filename`` ends with one of ``extensions`` (any letter case)."""
    lowered = filename.lower()
    return any(lowered.endswith(f".{extension}") for extension in extensions)


def _file_items(value: Any) -> list[Any]:
    if value is None or value == "" or value == []:
        return []
    return value if isinstance(value, list) else [value]


def file_item_name(item: Any) -> str | None:
    """The file name of one picked file; None while a template names it.

    A file the API looked up (it carries a file id) has its stored name, even
    when that name holds template braces.
    """
    if not isinstance(item, dict):
        return None
    repository = item.get("repository")
    path = item.get("path")
    if not isinstance(path, str):
        return None
    looked_up = isinstance(item.get("file_id"), str)
    if not looked_up and (
        contains_jinja(path) or (isinstance(repository, str) and contains_jinja(repository))
    ):
        return None
    # The name comes from the path, which the file lookup uses: a submitted
    # ``filename`` key is not trusted.
    return path.strip("/").rpartition("/")[2] or None


def _file_details(item: Any) -> dict[str, Any] | None:
    """A looked-up file's details (it carries a file id), else None."""
    if isinstance(item, dict) and isinstance(item.get("file_id"), str):
        return item
    return None


def _not_met_by(message: str, failed: list[str], skipped: bool = False) -> tuple[bool | None, str]:
    """Fail naming the failed files; else None when some file could not be checked."""
    if not failed:
        return (None if skipped else True), message
    shown = ", ".join(failed[:3])
    more = f" and {len(failed) - 3} more" if len(failed) > 3 else ""
    return False, f"{message} (not met by {shown}{more})"


def _eval_file(
    op: str,
    value: Any,
    operand: Any,
    rule: dict[str, Any],
    values: dict[str, Any],
    variables: dict[str, Any],
) -> tuple[bool | None, str]:
    """Evaluate a repository file rule against the picked file(s).

    ``count_*`` compare how many files were picked. Every other rule must
    hold for each picked file; a file named by a template is skipped, and the
    rules that need the file's details (size, content type, metadata,
    checksums) skip a file the API did not look up. A rule that skipped a file
    and failed none is not checkable (None), so no NOT group turns it into an
    error.
    """
    items = _file_items(value)
    unnamed = any(file_item_name(item) is None for item in items)

    if op in ("count_eq", "count_gte", "count_lte"):
        target_n = _as_float(operand)
        if target_n is None:
            return True, ""
        target = int(target_n)
        count = len(items)
        noun = "file" if target == 1 else "files"
        count_checks: dict[str, tuple[bool, str]] = {
            "count_eq": (count == target, f"Must pick exactly {target} {noun}"),
            "count_gte": (count >= target, f"Must pick at least {target} {noun}"),
            "count_lte": (count <= target, f"Must pick at most {target} {noun}"),
        }
        return count_checks.get(op, (True, ""))

    if op == "name_regex":
        pattern = "" if operand is None else str(operand)
        if not pattern:
            # A field or variable operand that is empty sets no pattern.
            return True, ""
        failed = [
            name
            for item in items
            if (name := file_item_name(item)) is not None and not _regex_search(pattern, name)
        ]
        return _not_met_by(f"Must have a file name matching /{pattern}/", failed, unnamed)

    if op == "ext_in":
        extensions = parse_extensions(operand)
        if not extensions:
            return True, ""
        failed = [
            name
            for item in items
            if (name := file_item_name(item)) is not None and not has_extension(name, extensions)
        ]
        shown = " or ".join(f".{extension}" for extension in extensions)
        return _not_met_by(f"Must have the extension {shown}", failed, unnamed)

    looked_up = [
        (file_item_name(item) or "a file", details)
        for item in items
        if (details := _file_details(item)) is not None
    ]
    undetailed = len(looked_up) < len(items)

    if op in ("size_lte", "size_gte"):
        limit = _as_float(operand)
        if limit is None or limit < 0:
            return True, ""
        limit_bytes = limit * BYTES_PER_MB
        failed = []
        for name, details in looked_up:
            size = _as_float(details.get("size_bytes"))
            if size is None:
                continue
            if (op == "size_lte" and size > limit_bytes) or (
                op == "size_gte" and size < limit_bytes
            ):
                failed.append(name)
        word = "at most" if op == "size_lte" else "at least"
        return _not_met_by(f"Must be {word} {limit:g} MB", failed, undetailed)

    if op == "content_type_eq":
        wanted = "" if operand is None else str(operand).strip().lower()
        if not wanted:
            return True, ""
        failed = [
            name
            for name, details in looked_up
            if str(details.get("content_type") or "").split(";")[0].strip().lower() != wanted
        ]
        return _not_met_by(f"Must have the content type {wanted}", failed, undetailed)

    if op == "metadata_eq":
        key = "" if operand is None else str(operand).strip()
        if not key:
            return True, ""
        wanted_raw = _resolve_operand(rule.get("operand2"), values, variables)
        wanted = "" if wanted_raw is None else str(wanted_raw)
        failed = []
        for name, details in looked_up:
            metadata = details.get("metadata")
            actual = metadata.get(key) if isinstance(metadata, dict) else None
            if actual is None or str(actual) != wanted:
                failed.append(name)
        return _not_met_by(f"Must have attribute {key} = '{wanted}'", failed, undetailed)

    if op in ("has_md5", "has_sha512"):
        key = "md5" if op == "has_md5" else "sha512"
        failed = [name for name, details in looked_up if not details.get(key)]
        label = "an MD5" if op == "has_md5" else "a SHA-512"
        return _not_met_by(f"Must have {label} checksum stored", failed, undetailed)

    return True, ""


# ── Device target rules ───────────────────────────────────────────────────────


def parse_names(raw: Any) -> list[str]:
    """The names ``raw`` lists, lowercase: ``"IOSXE, nxos"`` is ``iosxe`` and ``nxos``."""
    if raw is None:
        return []
    text = " ".join(map(str, raw)) if isinstance(raw, list) else str(raw)
    names: list[str] = []
    for part in re.split(r"[,;\s]+", text):
        name = part.strip().lower()
        if name and name not in names:
            names.append(name)
    return names


def _device_name(device: dict[str, Any]) -> str:
    return str(device.get("name") or device.get("id") or "a device")


def _eval_device(
    op: str,
    value: Any,
    operand: Any,
    rule: dict[str, Any],
    values: dict[str, Any],
    variables: dict[str, Any],
) -> tuple[bool | None, str]:
    """Evaluate a device target rule against the picked devices.

    ``value`` is a list of devices as run creation read them: dicts with
    ``id``, ``name``, ``platform``, ``site_id``, ``tags`` (the effective map),
    ``maintenance_state`` and ``sync_status``. A plain id (a device the form
    holds but nobody looked up) counts for the count rules only, and leaves
    the other rules not checked (None). An unusable operand (an empty field)
    is not checked either.
    """
    raw_items = value if isinstance(value, list) else ([] if value in (None, "") else [value])
    # A device picked twice (the same id sent twice by an API call) is one
    # device: it must not satisfy "at least 2" on its own.
    items: list[Any] = []
    seen: set[str] = set()
    for item in raw_items:
        key = str(item.get("id")) if isinstance(item, dict) else str(item)
        if key not in seen:
            seen.add(key)
            items.append(item)
    devices = [item for item in items if isinstance(item, dict)]
    unknown = len(devices) < len(items)

    if op in ("count_eq", "count_gte", "count_lte"):
        target_n = _as_float(operand)
        if target_n is None:
            return None, ""
        target = int(target_n)
        count = len(items)
        noun = "device" if target == 1 else "devices"
        count_checks: dict[str, tuple[bool, str]] = {
            "count_eq": (count == target, f"Must pick exactly {target} {noun}"),
            "count_gte": (count >= target, f"Must pick at least {target} {noun}"),
            "count_lte": (count <= target, f"Must pick at most {target} {noun}"),
        }
        return count_checks[op]

    if op == "platform_in":
        platforms = parse_names(operand)
        if not platforms:
            return None, ""
        failed = [
            _device_name(d)
            for d in devices
            if str(d.get("platform") or "").lower() not in platforms
        ]
        return _not_met_by(f"Must have the platform {' or '.join(platforms)}", failed, unknown)

    if op == "same_site":
        message = "Must all be at one site"
        if unknown:
            return None, message
        sites = {str(d.get("site_id")) if d.get("site_id") else None for d in devices}
        return len(sites) <= 1, message

    if op == "tag_eq":
        key = "" if operand is None else str(operand).strip()
        if not key:
            return None, ""
        wanted_raw = _resolve_operand(rule.get("operand2"), values, variables)
        wanted = "" if wanted_raw is None else str(wanted_raw)
        failed = []
        for device in devices:
            tags = device.get("tags")
            actual = tags.get(key) if isinstance(tags, dict) else None
            if actual is None or str(actual) != wanted:
                failed.append(_device_name(device))
        return _not_met_by(f"Must have the tag {key} = '{wanted}'", failed, unknown)

    if op == "state_in":
        states = [state for state in parse_names(operand) if state in DEVICE_STATES]
        if not states:
            return None, ""
        failed = [
            _device_name(d)
            for d in devices
            if str(d.get("maintenance_state") or "").lower() not in states
        ]
        return _not_met_by(f"Must be in the state {' or '.join(states)}", failed, unknown)

    if op == "is_synced":
        failed = [_device_name(d) for d in devices if d.get("sync_status") != "active"]
        return _not_met_by("Must still be reported by its inventory source", failed, unknown)

    return True, ""
