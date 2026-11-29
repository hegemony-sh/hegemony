#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Compare cron expression validation between cronsim (backend) and cronstrue (frontend).

This orchestrator script runs both test scripts and generates a compatibility report.

Usage:
    python scripts/cron_compat_compare.py
    python scripts/cron_compat_compare.py --output report.json
    python scripts/cron_compat_compare.py --fail-on-mismatch
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def run_python_tests(project_root: Path) -> dict[str, Any]:
    """Run the Python cronsim test script."""
    script_path = project_root / "scripts" / "cron_compat_test.py"
    result = subprocess.run(
        ["uv", "run", "python", str(script_path)],
        capture_output=True,
        text=True,
        cwd=project_root,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Python test script failed:\n{result.stderr}")
    return json.loads(result.stdout)


def run_node_tests(project_root: Path) -> dict[str, Any]:
    """Run the Node.js cronstrue test script."""
    script_path = project_root / "apps" / "ui" / "scripts" / "cron-compat-test.mjs"
    result = subprocess.run(
        ["node", str(script_path)],
        capture_output=True,
        text=True,
        cwd=project_root / "apps" / "ui",
    )
    if result.returncode != 0:
        raise RuntimeError(f"Node test script failed:\n{result.stderr}")
    return json.loads(result.stdout)


def load_expected_results(project_root: Path) -> dict[str, dict[str, Any]]:
    """Load expected results from the test expressions JSON file."""
    json_path = project_root / "scripts" / "cron_test_expressions.json"
    with open(json_path) as f:
        data = json.load(f)

    # Build lookup by expression
    return {e["expr"]: e for e in data["expressions"]}


def compare_results(
    cronsim_results: dict[str, Any],
    cronstrue_results: dict[str, Any],
    expected: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Compare results from both backends against expected values.

    Logic:
    - Both valid: verify cronsim produces timestamps
    - Both invalid: expected, OK
    - One valid, one invalid: must have safeguard documented
    """
    # Build lookup by expression
    cronsim_by_expr = {r["expression"]: r for r in cronsim_results["results"]}
    cronstrue_by_expr = {r["expression"]: r for r in cronstrue_results["results"]}

    all_expressions = sorted(set(cronsim_by_expr.keys()) | set(cronstrue_by_expr.keys()))

    comparisons: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    passes: list[dict[str, Any]] = []

    for expr in all_expressions:
        sim = cronsim_by_expr.get(expr)
        strue = cronstrue_by_expr.get(expr)
        exp = expected.get(expr, {})

        # Get expected values (default to None if not specified)
        expect_cronsim = exp.get("expect_cronsim")
        expect_cronstrue = exp.get("expect_cronstrue")

        # Check if results match expectations
        cronsim_pass = expect_cronsim is None or (sim and sim["is_valid"] == expect_cronsim)
        cronstrue_pass = expect_cronstrue is None or (
            strue and strue["is_valid"] == expect_cronstrue
        )

        # Additional check: when both are valid, cronsim must produce timestamps
        next_occurrences = sim.get("next_occurrences", []) if sim else []
        # Both expected valid - cronsim should produce at least one timestamp
        timestamps_ok = not (
            expect_cronsim and expect_cronstrue and sim and sim["is_valid"] and not next_occurrences
        )

        all_pass = cronsim_pass and cronstrue_pass and timestamps_ok

        comparison = {
            "expression": expr,
            "pass": all_pass,
            "category": exp.get("category", (sim or strue or {}).get("category", "unknown")),
            "description": exp.get("desc", (sim or strue or {}).get("description", "")),
            # Expected values
            "expect_cronsim": expect_cronsim,
            "expect_cronstrue": expect_cronstrue,
            # Actual values
            "actual_cronsim": sim["is_valid"] if sim else None,
            "actual_cronstrue": strue["is_valid"] if strue else None,
            # Pass/fail per backend
            "cronsim_pass": cronsim_pass,
            "cronstrue_pass": cronstrue_pass,
            "timestamps_ok": timestamps_ok,
            # Timestamps from cronsim (when valid)
            "next_occurrences": next_occurrences[:5] if next_occurrences else [],
            # Errors if any
            "cronsim_error": sim.get("error") if sim else None,
            "cronstrue_error": strue.get("error") if strue else None,
        }

        if all_pass:
            passes.append(comparison)
        else:
            failures.append(comparison)

        comparisons.append(comparison)

    # Categorize failures by type
    failures_by_category: dict[str, list[dict]] = {}
    for f in failures:
        cat = f["category"]
        if cat not in failures_by_category:
            failures_by_category[cat] = []
        failures_by_category[cat].append(f)

    return {
        "test_time": datetime.now(UTC).isoformat(),
        "cronsim_version": cronsim_results["version"],
        "cronstrue_version": cronstrue_results["version"],
        "total_expressions": len(all_expressions),
        "passing": len(passes),
        "failing": len(failures),
        "pass_rate": f"{len(passes) / len(all_expressions) * 100:.1f}%",
        "failures_by_category": {k: len(v) for k, v in failures_by_category.items()},
        "comparisons": comparisons,
    }


def print_summary(report: dict[str, Any]) -> None:
    """Print a human-readable summary to stderr."""
    print("\n" + "=" * 70, file=sys.stderr)
    print("CRON EXPRESSION COMPATIBILITY REPORT", file=sys.stderr)
    print("=" * 70, file=sys.stderr)
    print(f"Test time:         {report['test_time']}", file=sys.stderr)
    print(f"cronsim version:   {report['cronsim_version']}", file=sys.stderr)
    print(f"cronstrue version: {report['cronstrue_version']}", file=sys.stderr)
    print("-" * 70, file=sys.stderr)
    print(f"Total expressions: {report['total_expressions']}", file=sys.stderr)
    print(f"Passing:           {report['passing']} ({report['pass_rate']})", file=sys.stderr)
    print(f"Failing:           {report['failing']}", file=sys.stderr)

    # Show expected mismatches (where expectations differ between backends)
    expected_mismatches = [
        c
        for c in report["comparisons"]
        if c["pass"] and c["expect_cronsim"] != c["expect_cronstrue"]
    ]
    if expected_mismatches:
        print("\n" + "-" * 70, file=sys.stderr)
        print(
            "EXPECTED MISMATCHES (see cron_test_expressions.json for safeguards):", file=sys.stderr
        )
        print("-" * 70, file=sys.stderr)
        for m in expected_mismatches:
            sim_exp = "valid" if m["expect_cronsim"] else "invalid"
            strue_exp = "valid" if m["expect_cronstrue"] else "invalid"
            print(
                f"  {m['expression']!r}: cronsim={sim_exp}, cronstrue={strue_exp}", file=sys.stderr
            )

    if report["failures_by_category"]:
        print("\nFailures by category:", file=sys.stderr)
        for cat, count in sorted(report["failures_by_category"].items()):
            print(f"  {cat}: {count}", file=sys.stderr)

    # Print detailed failures as a clear table
    failures = [c for c in report["comparisons"] if not c["pass"]]
    if failures:
        print("\n" + "-" * 70, file=sys.stderr)
        print("FAILURES (actual != expected):", file=sys.stderr)
        print("-" * 70, file=sys.stderr)
        print(f"{'Expression':<25} {'cronsim':<20} {'cronstrue':<20}", file=sys.stderr)
        print("-" * 70, file=sys.stderr)
        for f in failures:
            expr_display = f["expression"][:23] if len(f["expression"]) > 23 else f["expression"]

            # Format cronsim result
            if not f["cronsim_pass"]:
                sim_str = f"✗ got={f['actual_cronsim']} exp={f['expect_cronsim']}"
            elif not f.get("timestamps_ok", True):
                sim_str = "✗ no timestamps"
            else:
                sim_str = "✓ pass"

            # Format cronstrue result
            if not f["cronstrue_pass"]:
                strue_str = f"✗ got={f['actual_cronstrue']} exp={f['expect_cronstrue']}"
            else:
                strue_str = "✓ pass"

            print(f"{expr_display:<25} {sim_str:<20} {strue_str:<20}", file=sys.stderr)

    print("\n" + "=" * 70, file=sys.stderr)


def main() -> int:
    """Compare cronsim and cronstrue verdicts over the expression corpus."""
    parser = argparse.ArgumentParser(
        description="Compare cron validation between cronsim and cronstrue"
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        help="Write JSON report to file",
    )
    parser.add_argument(
        "--fail-on-mismatch",
        action="store_true",
        help="Exit with code 1 if any expressions have validity mismatch",
    )
    parser.add_argument(
        "--ignore-categories",
        type=str,
        default="",
        help="Comma-separated list of categories to ignore for --fail-on-mismatch",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output full JSON report to stdout",
    )
    args = parser.parse_args()

    # Parse ignored categories
    ignored_categories = set(c.strip() for c in args.ignore_categories.split(",") if c.strip())

    # Find project root
    script_dir = Path(__file__).resolve().parent
    project_root = script_dir.parent

    # Load expected results from JSON
    print("Loading expected results...", file=sys.stderr)
    expected = load_expected_results(project_root)
    print(f"  {len(expected)} expressions with expected values", file=sys.stderr)

    # Run both test scripts
    print("Running cronsim (Python) tests...", file=sys.stderr)
    cronsim_results = run_python_tests(project_root)
    print(
        f"  {cronsim_results['valid_count']} valid, {cronsim_results['invalid_count']} invalid",
        file=sys.stderr,
    )

    print("Running cronstrue (Node.js) tests...", file=sys.stderr)
    cronstrue_results = run_node_tests(project_root)
    print(
        f"  {cronstrue_results['valid_count']} valid, {cronstrue_results['invalid_count']} invalid",
        file=sys.stderr,
    )

    # Compare results against expected
    print("Comparing results against expected...", file=sys.stderr)
    report = compare_results(cronsim_results, cronstrue_results, expected)

    # Print summary
    print_summary(report)

    # Write output file if requested
    if args.output:
        args.output.write_text(json.dumps(report, indent=2))
        print(f"\nReport written to: {args.output}", file=sys.stderr)

    # Print JSON to stdout if requested
    if args.json:
        print(json.dumps(report, indent=2))

    # Exit code based on failures (excluding ignored categories)
    if args.fail_on_mismatch:
        critical_failures = [
            c
            for c in report["comparisons"]
            if not c["pass"] and c["category"] not in ignored_categories
        ]
        if critical_failures:
            print(
                f"\n❌ FAILED: {len(critical_failures)} expressions have unexpected results",
                file=sys.stderr,
            )
            if ignored_categories:
                ignored_count = report["failing"] - len(critical_failures)
                print(
                    f"   ({ignored_count} ignored from categories: {', '.join(sorted(ignored_categories))})",
                    file=sys.stderr,
                )
            return 1

    print("\n✅ All tests passed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
