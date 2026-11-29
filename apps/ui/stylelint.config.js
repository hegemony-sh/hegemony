// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/** @type {import('stylelint').Config} */
export default {
  extends: ['stylelint-config-standard', 'stylelint-config-tailwindcss'],
  rules: {
    // Allow Tailwind v4 @theme directive
    'at-rule-no-unknown': [
      true,
      {
        ignoreAtRules: [
          'theme',
          'source',
          'utility',
          'variant',
          'custom-variant',
          'plugin',
          'config',
        ],
      },
    ],
    // Allow CSS custom properties without fallback
    'custom-property-no-missing-var-function': null,
    // Relax selector specificity for component-scoped styles
    'selector-class-pattern': null,
    // Allow empty blocks (common in Tailwind)
    'block-no-empty': null,
    // Allow font family names as-is
    'value-keyword-case': [
      'lower',
      { camelCaseSvgKeywords: true, ignoreFunctions: ['theme'], ignoreKeywords: ['Inter'] },
    ],
    // Relax empty line rules (not auto-fixable consistently)
    'rule-empty-line-before': null,
    'declaration-empty-line-before': null,
    'comment-empty-line-before': null,
    // Selector order - disable for existing CSS
    'no-descending-specificity': null,
    // Allow deprecated values in existing code (break-word)
    'declaration-property-value-keyword-no-deprecated': null,
  },
};
