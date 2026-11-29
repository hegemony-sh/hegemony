# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Every audit call site uses the vocabulary, statically.

``emit_audit_log`` validates at runtime, but only on paths a test executes.
This walk reads every call in ``apps/api`` and checks the literals it can
see: ``action``/``outcome``/``resource_type`` strings must be enum values,
enum attribute references must be real members, and ``event_type`` literals
or f-string prefixes must use a known namespace. Dynamic values are skipped
(the runtime check and the contract tests cover those).
"""

import ast
from pathlib import Path

from apps.api.audit_coverage import get_all_route_policies
from packages.core.audit import AUDIT_EVENT_NAMESPACES, is_valid_event_type
from packages.core.enums import AuditAction, AuditOutcome, AuditResourceType
from packages.core.extensions import extension_audit_vocabulary

REPO_ROOT = Path(__file__).resolve().parents[3]
API_ROOT = REPO_ROOT / "apps/api"
EMIT_NAMES = {"emit_audit_log", "emit_audit_log_now"}
ENUMS = {
    "action": AuditAction,
    "outcome": AuditOutcome,
    "resource_type": AuditResourceType,
}


def _emit_calls():
    for path in sorted(API_ROOT.rglob("*.py")):
        if "alembic" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if name in EMIT_NAMES:
                yield path.relative_to(REPO_ROOT), node


def _problems() -> list[str]:
    problems: list[str] = []
    calls = 0
    for rel, call in _emit_calls():
        calls += 1
        where = f"{rel}:{call.lineno}"
        for kw in call.keywords:
            if kw.arg in ENUMS:
                enum = ENUMS[kw.arg]
                values = {m.value for m in enum}
                if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    if kw.value.value not in values:
                        problems.append(
                            f"{where}: {kw.arg}={kw.value.value!r} is not a {enum.__name__}"
                        )
                elif (
                    isinstance(kw.value, ast.Attribute)
                    and isinstance(kw.value.value, ast.Name)
                    and kw.value.value.id == enum.__name__
                    and kw.value.attr not in enum.__members__
                ):
                    problems.append(f"{where}: {enum.__name__}.{kw.value.attr} does not exist")
            elif kw.arg == "event_type":
                if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    if not is_valid_event_type(kw.value.value):
                        problems.append(
                            f"{where}: event_type={kw.value.value!r} is not <namespace>.<event>"
                        )
                elif isinstance(kw.value, ast.JoinedStr) and kw.value.values:
                    head = kw.value.values[0]
                    prefix = head.value if isinstance(head, ast.Constant) else ""
                    namespace = str(prefix).split(".", 1)[0]
                    if not str(prefix).endswith(".") or namespace not in AUDIT_EVENT_NAMESPACES:
                        problems.append(
                            f"{where}: f-string event_type must start with a known "
                            f"namespace and a dot, got {prefix!r}"
                        )
    assert calls > 50, "found too few emit_audit_log calls - has the code layout changed?"
    return problems


def test_call_site_literals_use_the_vocabulary():
    problems = _problems()
    assert not problems, "Audit vocabulary violations:\n  - " + "\n  - ".join(problems)


def test_registry_values_use_the_vocabulary():
    actions = {m.value for m in AuditAction}
    # The platform's, and those the installed extensions declare.
    resource_types = {m.value for m in AuditResourceType} | extension_audit_vocabulary()[0]
    problems = []
    for policy in get_all_route_policies():
        if policy.status != "audited":
            continue
        if policy.resource_type not in resource_types:
            problems.append(f"{policy.route}: resource_type {policy.resource_type!r}")
        for action in policy.actions:
            if action not in actions:
                problems.append(f"{policy.route}: action {action!r}")
    assert not problems, "Registry values outside the vocabulary:\n  - " + "\n  - ".join(problems)
