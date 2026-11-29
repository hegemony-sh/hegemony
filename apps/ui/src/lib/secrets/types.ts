// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Secret provider types and validation utilities.
 *
 * This module provides types and functions for working with secret references.
 * Validation patterns are fetched from the API to ensure consistency with the backend.
 */

/** Provider schema returned from API */
export interface ProviderSchema {
  /** URL scheme (e.g., 'env', 'file', 'vault_prod') */
  scheme: string;
  /** Regex pattern for validation */
  pattern: string;
  /** Human-readable pattern description */
  pattern_str: string;
  /** Provider description */
  description: string;
  /** Type of provider ('vault' for dynamic backends) */
  type?: 'vault';
  /** Backend ID for vault providers */
  backend_id?: string;
}

/** Built-in provider types */
export type BuiltinProvider = 'env' | 'file' | 'var';

/** Provider type (built-in or dynamic backend tag) */
export type SecretProvider = string;

/** Validation result */
export interface ValidationResult {
  valid: boolean;
  error: string | null;
  warning: string | null;
  provider: string | null;
}
