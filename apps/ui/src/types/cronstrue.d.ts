// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

declare module 'cronstrue' {
  interface Options {
    throwExceptionOnParseError?: boolean;
    verbose?: boolean;
    dayOfWeekStartIndexZero?: boolean;
    monthStartIndexZero?: boolean;
    use24HourTimeFormat?: boolean;
    locale?: string;
  }

  function toString(expression: string, options?: Options): string;

  export default {
    toString,
  };
  export { toString };
}
