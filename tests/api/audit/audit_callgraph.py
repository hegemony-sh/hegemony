# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Static call-graph walk: does a route handler reach an audit emitter?

The reachability gate in ``test_audit_coverage.py`` cannot execute every
route, so it reads them. Starting from a handler it parses the function's
source, resolves every call it can through the function's globals (module
attributes, ``functools.wraps`` chains), and recurses into callees that live
in the API package. A route is "audited" when some path ends at one of
:data:`apps.api.audit_coverage.AUDIT_EMITTERS` (or the entry's own
``emitter:`` hint).

What it cannot see, by design: calls through instances or bound methods,
callbacks, and anything built dynamically. Those routes name a terminal via
``emitter:`` in the registry. It also cannot tell an unconditional call from
one behind an ``if``; that is what the route contract tests are for.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from collections.abc import Callable, Iterable, Iterator
from typing import Any

FOLLOW_MODULE_PREFIXES: tuple[str, ...] = ("apps.api",)


def qualified_name(obj: Any) -> str:
    """``module.qualname`` for a function-like object."""
    module = getattr(obj, "__module__", None) or "?"
    name = getattr(obj, "__qualname__", None) or getattr(obj, "__name__", "?")
    return f"{module}.{name}"


def resolve_callee(node: ast.expr, namespace: dict[str, Any]) -> Any | None:
    """Resolve the target of a call expression through a function's globals.

    Handles ``name(...)`` and ``module.attr(...)`` (one attribute deep). Calls
    on local variables, instances, and deeper attribute chains resolve to
    ``None``: the walk skips them rather than guess.
    """
    if isinstance(node, ast.Name):
        return namespace.get(node.id)
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        base = namespace.get(node.value.id)
        if base is None:
            return None
        return getattr(base, node.attr, None)
    return None


#: Nodes that open a scope of their own. A call inside one is not a call the
#: enclosing function makes.
_NESTED_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _calls_in_own_scope(tree: ast.AST) -> Iterator[ast.Call]:
    """Every ``Call`` the function itself makes, ignoring nested scopes.

    ``ast.walk`` descends into inner functions, classes and lambdas, so a route
    that *defines* a local helper calling an emitter — without ever calling the
    helper — would satisfy the gate while emitting nothing. Such a call could
    not be followed anyway: ``resolve_callee`` looks names up in the module
    globals, where a local helper never appears.
    """
    # ``ast.parse`` wraps the function in a Module, so the outermost def is the
    # function itself and has to be entered; only scopes below it are foreign.
    outer = next(
        (
            node
            for node in ast.iter_child_nodes(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        ),
        None,
    )
    # Nothing recognisable to enter (a lambda, say): fall back to the old
    # behaviour rather than silently reporting that it makes no calls.
    stack: list[ast.AST] = list(outer.body) if outer is not None else [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Call):
            # Yielded, then still descended into: its arguments are evaluated
            # in this same scope and may hold calls of their own.
            yield node
        if isinstance(node, _NESTED_SCOPES):
            continue
        stack.extend(ast.iter_child_nodes(node))


def _function_source_tree(func: Callable[..., Any]) -> ast.AST | None:
    try:
        return ast.parse(textwrap.dedent(inspect.getsource(func)))
    except (OSError, TypeError, SyntaxError):
        return None


def _followable(target: Any, root_module: str) -> bool:
    if not (inspect.isfunction(target) or inspect.iscoroutinefunction(target)):
        return False
    module = getattr(target, "__module__", "") or ""
    return module == root_module or module.startswith(FOLLOW_MODULE_PREFIXES)


def reaches_emitter(
    func: Callable[..., Any],
    terminals: Iterable[str],
    *,
    max_depth: int = 8,
) -> tuple[str, ...] | None:
    """Return the call path from ``func`` to a terminal, or ``None``.

    The path is a tuple of qualified names starting with ``func`` itself and
    ending with the terminal that was reached. Callees are followed only
    inside :data:`FOLLOW_MODULE_PREFIXES` and ``func``'s own module, to a
    depth of ``max_depth``.

    The memo records the depth each function was explored at, not merely that
    it was seen. A helper first reached near ``max_depth`` is explored with a
    truncated subtree; were it then skipped when a shorter path reaches it, an
    emitter inside ``max_depth`` could go unfound and the gate's answer would
    depend on the order the AST happens to yield calls.
    """
    wanted = frozenset(terminals)
    root = inspect.unwrap(func)
    root_module = getattr(root, "__module__", "") or ""
    visited: dict[str, int] = {}

    def walk(
        current: Callable[..., Any], depth: int, path: tuple[str, ...]
    ) -> tuple[str, ...] | None:
        current = inspect.unwrap(current)
        name = qualified_name(current)
        if depth > max_depth or visited.get(name, max_depth + 1) <= depth:
            return None
        visited[name] = depth
        tree = _function_source_tree(current)
        if tree is None:
            return None
        namespace = getattr(current, "__globals__", {})
        here = path + (name,)
        pending: list[Callable[..., Any]] = []
        for node in _calls_in_own_scope(tree):
            target = resolve_callee(node.func, namespace)
            if target is None:
                continue
            target = inspect.unwrap(target)
            target_name = qualified_name(target)
            if target_name in wanted:
                return here + (target_name,)
            if _followable(target, root_module):
                pending.append(target)
        for target in pending:
            found = walk(target, depth + 1, here)
            if found is not None:
                return found
        return None

    return walk(root, 0, ())
