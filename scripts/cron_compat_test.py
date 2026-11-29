#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Test cron expressions through cronsim to ensure backend compatibility.

This script outputs JSON with test results for each cron expression.
Designed to be compared with the cronstrue (JS) companion script.

Test expressions are loaded from scripts/cron_test_expressions.json

Usage:
    python scripts/cron_compat_test.py > /tmp/cronsim_results.json
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cronsim import CronSim
from cronsim.cronsim import CronSimError

# Number of next occurrences to compute for comparison
NEXT_OCCURRENCES_COUNT = 10


def validate_cron(expression: str, count: int = 5) -> dict[str, Any]:
    """Validate a cron expression using raw cronsim capabilities.

    No application-level safeguards - tests what cronsim actually supports.
    App safeguards (rejecting @reboot, ?, 6-field) are applied in the API layer.
    """
    stripped = expression.strip().lower()

    try:
        now = datetime.now(UTC)
        cron = CronSim(stripped, now)

        # Compute next occurrences
        next_occurrences: list[str] = []
        for _ in range(count):
            try:
                next_dt = next(cron)
                next_occurrences.append(next_dt.isoformat())
            except StopIteration:
                break

        # Use cronsim's built-in explain method
        explanation = cron.explain()

        return {
            "is_valid": True,
            "normalized_expression": stripped,
            "explain": explanation,
            "next_occurrences_utc": next_occurrences,
            "error": None,
        }
    except CronSimError as e:
        return {
            "is_valid": False,
            "normalized_expression": None,
            "explain": None,
            "next_occurrences_utc": [],
            "error": str(e),
        }


def load_test_expressions() -> list[dict[str, Any]]:
    """Load test expressions from shared JSON file."""
    script_dir = Path(__file__).resolve().parent
    expressions_file = script_dir / "cron_test_expressions.json"
    with open(expressions_file) as f:
        data = json.load(f)
    return data["expressions"]


def run_tests() -> dict[str, Any]:
    """Run all cron expression tests through cronsim."""
    test_expressions = load_test_expressions()
    results: list[dict[str, Any]] = []
    test_time = datetime.now(UTC).isoformat()

    for test in test_expressions:
        expr = test["expr"]
        try:
            validation = validate_cron(expr, count=NEXT_OCCURRENCES_COUNT)
            result = {
                "expression": expr,
                "category": test["category"],
                "description": test["desc"],
                "backend": "cronsim",
                "is_valid": validation["is_valid"],
                "normalized": validation.get("normalized_expression"),
                "explanation": validation.get("explain"),
                "error": validation.get("error"),
                "next_occurrences": validation.get("next_occurrences_utc", []),
            }
        except Exception as e:
            result = {
                "expression": expr,
                "category": test["category"],
                "description": test["desc"],
                "backend": "cronsim",
                "is_valid": False,
                "normalized": None,
                "explanation": None,
                "error": f"Exception: {e!s}",
                "next_occurrences": [],
            }
        results.append(result)

    return {
        "backend": "cronsim",
        "version": _get_cronsim_version(),
        "test_time": test_time,
        "next_occurrences_count": NEXT_OCCURRENCES_COUNT,
        "total_tests": len(results),
        "valid_count": sum(1 for r in results if r["is_valid"]),
        "invalid_count": sum(1 for r in results if not r["is_valid"]),
        "results": results,
    }


def _get_cronsim_version() -> str:
    """Get cronsim package version."""
    try:
        from importlib.metadata import version

        return version("cronsim")
    except Exception:
        return "unknown"


if __name__ == "__main__":
    output = run_tests()
    print(json.dumps(output, indent=2))
