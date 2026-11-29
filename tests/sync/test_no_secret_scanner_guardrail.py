# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

from pathlib import Path


def test_no_secret_scanner_guardrail_symbols_in_service_sources() -> None:
    root = Path(__file__).resolve().parents[2]
    service_dirs = [
        root / "apps" / "api" / "services" / "sync",
    ]

    # Fail loudly if a refactor renamed/removed every scanned directory rather than
    # silently passing because rglob yielded nothing.
    existing = [d for d in service_dirs if d.exists() and d.is_dir()]
    assert existing, (
        "No expected service directories found; refactors may have removed all of: "
        + ", ".join(str(d) for d in service_dirs)
    )

    forbidden_tokens = [
        "secret_policy",
        "assert_no_value_inspection",
        "secret_policy_violation",
        "redact_secret",
        "sanitize_secret",
        "secret_scanner",
    ]

    violations: list[str] = []
    for directory in existing:
        for file_path in directory.rglob("*.py"):
            source = file_path.read_text(encoding="utf-8").lower()
            for token in forbidden_tokens:
                if token in source:
                    violations.append(f"{file_path}: {token}")

    assert not violations, "Forbidden secret-scanner/value-inspection symbols found:\n" + "\n".join(
        violations
    )
