// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Secret reference validation using provider schemas.
 *
 * Any value is accepted.  Recommended formats are:
 * - {{ secret('backend://path/key') }}
 * - {{ vars.VARIABLE_NAME }}
 *
 * {{ env('VAR_NAME') }} and {{ file('FILENAME') }} read the platform's own
 * environment and secrets directory, so they are recommended only in platform
 * configuration forms (secret backends, inventory providers) that opt in with
 * `allowEnvAndFile`. Everywhere else the server refuses them, and so they warn.
 *
 * Non-template values are allowed but produce a warning.
 */

import { ProviderSchema, ValidationResult } from './types';

// Pattern to detect Jinja {{ }} templates
const JINJA_TEMPLATE_PATTERN = /^\{\{.*\}\}$/s;

// Extract the URI from {{ secret('...') }} or {{ secret("...") }}
const SECRET_ARG_PATTERN = /^\{\{\s*secret\(\s*['"]([^'"]+)['"]\s*\)\s*\}\}$/;

// A call to env() or file() inside a {{ }} or {% %} block (never across one)
const ENV_FILE_CALL_PATTERN = /\{[{%](?:(?![}%]\}).)*?(?<![\w.])(?:env|file)\s*\(/s;

const ENV_FILE_REFUSED_WARNING =
  "env() and file() are only available in platform configuration (secret backend and inventory provider settings). Store the value as a secret and use {{ secret('backend://path/key') }}.";

// Schemes reserved for built-in helpers — cannot be used with secret()
const RESERVED_SCHEMES = new Set([
  'http',
  'https',
  'ftp',
  'ftps',
  'sftp',
  'ssh',
  'mailto',
  'tel',
  'data',
  'postgres',
  'postgresql',
  'mysql',
  'mongodb',
  'redis',
  'amqp',
  'amqps',
  'ldap',
  'ldaps',
  'env',
  'file',
  'var',
]);

/**
 * Validate the URI inside a {{ secret('...') }} expression.
 * Checks that the scheme is not reserved and the URI has backend://path/key format.
 * Returns the parsed scheme so the caller can check it against configured providers.
 */
function validateSecretUri(uri: string): { error: string | null; scheme: string | null } {
  const schemeMatch = uri.match(/^([a-zA-Z][a-zA-Z0-9_]*):\/\/(.+)$/);
  if (!schemeMatch) {
    return { error: `Invalid secret URI '${uri}'. Expected 'backend://path/key'`, scheme: null };
  }
  const scheme = schemeMatch[1].toLowerCase();
  if (RESERVED_SCHEMES.has(scheme)) {
    return {
      error: `Reserved scheme '${scheme}' cannot be used with secret().`,
      scheme,
    };
  }
  const fullPath = schemeMatch[2];
  if (!fullPath.includes('/')) {
    return {
      error: `Secret URI must include both path and key: '${uri}'. Expected 'backend://path/key'`,
      scheme,
    };
  }
  return { error: null, scheme };
}

function notSecureWarning(allowEnvAndFile: boolean): string {
  return allowEnvAndFile
    ? "This value is not a secure reference. Consider using {{ secret('backend://path/key') }}, {{ env('VAR') }}, or {{ file('NAME') }}."
    : "This value is not a secure reference. Consider using {{ secret('backend://path/key') }}.";
}

/**
 * Create a validator from provider schemas (as served by GET /secrets/providers).
 *
 * The schemas drive the "is this scheme actually configured?" check: a syntactically
 * valid {{ secret('scheme://...') }} whose scheme has no configured backend gets a
 * warning. Syntax rules stay local so the validator works before providers load.
 */
export function createValidator(schemas: ProviderSchema[]) {
  const knownSchemes = new Set(schemas.map((schema) => schema.scheme.toLowerCase()));
  return {
    /**
     * Validate a secret reference value.
     * Any value is accepted; non-template values produce a warning.
     * @param value - The secret reference to validate
     * @param allowEnvAndFile - True only in platform configuration forms, where
     *   {{ env() }} and {{ file() }} are resolved by the platform itself
     */
    validate(value: string, allowEnvAndFile = false): ValidationResult {
      if (!value) {
        return { valid: true, error: null, warning: null, provider: null };
      }

      if (!allowEnvAndFile && ENV_FILE_CALL_PATTERN.test(value)) {
        return { valid: true, error: null, warning: ENV_FILE_REFUSED_WARNING, provider: 'jinja' };
      }

      if (JINJA_TEMPLATE_PATTERN.test(value)) {
        // For {{ secret('...') }}, validate the inner URI scheme
        const secretMatch = SECRET_ARG_PATTERN.exec(value);
        if (secretMatch) {
          const { error: uriError, scheme } = validateSecretUri(secretMatch[1]);
          if (uriError) {
            return { valid: true, error: null, warning: uriError, provider: null };
          }
          if (scheme && knownSchemes.size > 0 && !knownSchemes.has(scheme)) {
            return {
              valid: true,
              error: null,
              warning: `No secret backend with scheme '${scheme}' is configured; this reference will fail to resolve.`,
              provider: 'jinja',
            };
          }
          return { valid: true, error: null, warning: null, provider: 'jinja' };
        }

        // Check if it matches secret() but didn't pass the stricter pattern above
        const isSecretCall = /^\{\{\s*secret\s*\(/.test(value);
        if (isSecretCall) {
          return {
            valid: true,
            error: null,
            warning: "Malformed secret() syntax. Expected: {{ secret('backend://path/key') }}",
            provider: 'jinja',
          };
        }

        // In platform configuration, env() and file() are secure references too
        const isPlatformHelper = /^\{\{\s*(?:env|file)\s*\(/.test(value);
        if (allowEnvAndFile && isPlatformHelper) {
          return { valid: true, error: null, warning: null, provider: 'jinja' };
        }

        // Valid Jinja but not a secure provider (e.g. {{ vars.X }})
        return {
          valid: true,
          error: null,
          warning: notSecureWarning(allowEnvAndFile),
          provider: 'jinja',
        };
      }

      // Non-Jinja value (plain string literal) — accepted with warning
      return {
        valid: true,
        error: null,
        warning: notSecureWarning(allowEnvAndFile),
        provider: null,
      };
    },

    /**
     * Get format strings for display.
     * @param allowEnvAndFile - True only in platform configuration forms
     */
    getAllowedFormats(allowEnvAndFile: boolean): string[] {
      if (allowEnvAndFile) {
        return ["{{ secret('backend://path/key') }}", "{{ env('VAR') }}", "{{ file('NAME') }}"];
      }
      return ["{{ secret('backend://path/key') }}", '{{ vars.NAME }}'];
    },
  };
}

/**
 * Create a default validator with builtin patterns only.
 * Used when API schemas are not yet loaded.
 */
export function createDefaultValidator() {
  return createValidator([]);
}
