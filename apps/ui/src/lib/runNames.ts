// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * Client-side run names, in the shape the API mints them.
 *
 * The new-run page shows the name it is about to send instead of an empty
 * "auto-generated if empty" box, so the operator can read it, keep it or
 * rename it before the run exists. To keep the page honest it always sends
 * exactly what it shows, which means the format must match the server's
 * `generate_unique_name("run")` - see apps/api/utils/naming.py.
 */

const SUFFIX_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789';
const SUFFIX_LENGTH = 8;

/** Pattern of a generated run name: run-YYYYMMDD-HHMMSS-XXXXXXXX. */
export const GENERATED_RUN_NAME_PATTERN = /^run-\d{8}-\d{6}-[A-Z0-9]{8}$/;

function pad(value: number, width: number): string {
  return String(value).padStart(width, '0');
}

/**
 * Eight uniformly random characters from `SUFFIX_ALPHABET`.
 *
 * Bytes at or above the largest multiple of 36 below 256 are redrawn, so no
 * character is favoured by the modulo.
 */
function randomSuffix(): string {
  const limit = Math.floor(256 / SUFFIX_ALPHABET.length) * SUFFIX_ALPHABET.length;
  const chars: string[] = [];
  const bytes = new Uint8Array(SUFFIX_LENGTH * 2);
  while (chars.length < SUFFIX_LENGTH) {
    crypto.getRandomValues(bytes);
    for (const byte of bytes) {
      if (byte >= limit) continue;
      chars.push(SUFFIX_ALPHABET[byte % SUFFIX_ALPHABET.length]);
      if (chars.length === SUFFIX_LENGTH) break;
    }
  }
  return chars.join('');
}

/**
 * A fresh run name: `run-YYYYMMDD-HHMMSS-XXXXXXXX` in the browser's local
 * time, with an eight-character uppercase alphanumeric suffix.
 */
export function generateNewRunName(now: Date = new Date()): string {
  const date = `${pad(now.getFullYear(), 4)}${pad(now.getMonth() + 1, 2)}${pad(now.getDate(), 2)}`;
  const time = `${pad(now.getHours(), 2)}${pad(now.getMinutes(), 2)}${pad(now.getSeconds(), 2)}`;
  return `run-${date}-${time}-${randomSuffix()}`;
}
