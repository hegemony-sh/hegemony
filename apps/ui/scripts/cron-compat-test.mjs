#!/usr/bin/env node

// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Test cron expressions through cronstrue to ensure frontend compatibility.
 *
 * This script outputs JSON with test results for each cron expression.
 * Designed to be compared with the cronsim (Python) companion script.
 *
 * Test expressions are loaded from the shared file:
 *   scripts/cron_test_expressions.json
 *
 * Usage:
 *   node scripts/cron-compat-test.mjs > /tmp/cronstrue_results.json
 */

import cronstrue from 'cronstrue';
import { readFileSync } from 'fs';
import { dirname, join } from 'path';
import { fileURLToPath } from 'url';

const __dirname = dirname(fileURLToPath(import.meta.url));

/**
 * Load test expressions from shared JSON file.
 * Path: ../../../scripts/cron_test_expressions.json
 */
function loadTestExpressions() {
  const jsonPath = join(__dirname, '..', '..', '..', 'scripts', 'cron_test_expressions.json');
  try {
    const data = JSON.parse(readFileSync(jsonPath, 'utf-8'));
    return data.expressions;
  } catch (e) {
    console.error(`Failed to load test expressions from ${jsonPath}: ${e.message}`);
    process.exit(1);
  }
}

/**
 * Validate a cron expression using raw cronstrue capabilities.
 * No application-level safeguards - tests what cronstrue actually supports.
 * App safeguards (rejecting @reboot, ?, 6-field, W) are applied in ScheduleForm.tsx.
 */
function validateCron(expression) {
  const trimmed = expression.trim();

  // Empty check
  if (!trimmed) {
    return { isValid: false, explanation: null, error: 'Empty expression' };
  }

  // Try cronstrue parsing - raw library capability
  // Explicit options for consistency with cronsim backend:
  // - dayOfWeekStartIndexZero: Sunday = 0 (standard cron)
  // - monthStartIndexZero: false = January is 1 (standard cron)
  // - throwExceptionOnParseError: ensure invalid expressions are caught
  // - use24HourTimeFormat: display in 24h format
  // - verbose: clearer explanation text
  // - logicalAndDayFields: false = OR logic for day-of-month + day-of-week (standard cron)
  try {
    const text = cronstrue.toString(trimmed, {
      use24HourTimeFormat: true,
      throwExceptionOnParseError: true,
      dayOfWeekStartIndexZero: true,
      monthStartIndexZero: false,
      verbose: true,
      logicalAndDayFields: false,
    });
    return { isValid: true, explanation: text, error: null };
  } catch (e) {
    return { isValid: false, explanation: null, error: e.message || 'Invalid cron expression' };
  }
}

/**
 * Get cronstrue version from package.json
 */
function getCronstrueVersion() {
  try {
    const pkgPath = join(__dirname, '..', 'package.json');
    const pkg = JSON.parse(readFileSync(pkgPath, 'utf-8'));
    return pkg.dependencies?.cronstrue?.replace(/^\^/, '') || 'unknown';
  } catch {
    return 'unknown';
  }
}

/**
 * Run all cron expression tests.
 */
function runTests() {
  const testExpressions = loadTestExpressions();
  const results = [];
  const testTime = new Date().toISOString();

  for (const test of testExpressions) {
    const validation = validateCron(test.expr);
    results.push({
      expression: test.expr,
      category: test.category,
      description: test.desc,
      backend: 'cronstrue',
      is_valid: validation.isValid,
      normalized: null, // cronstrue doesn't normalize
      explanation: validation.explanation,
      error: validation.error,
      next_occurrences: [], // cronstrue doesn't compute next occurrences
    });
  }

  return {
    backend: 'cronstrue',
    version: getCronstrueVersion(),
    test_time: testTime,
    total_tests: results.length,
    valid_count: results.filter((r) => r.is_valid).length,
    invalid_count: results.filter((r) => !r.is_valid).length,
    results: results,
  };
}

// Main
const output = runTests();
console.log(JSON.stringify(output, null, 2));
