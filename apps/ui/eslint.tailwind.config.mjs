// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

// ESLint flat config for Tailwind CSS v4 class linting
// Used by npm run lint:tailwind
// - tailwind-canonical-classes: class ordering
// - eslint-plugin-tailwindcss: class validity (beta, v4 support)

import tailwindCanonicalClasses from 'eslint-plugin-tailwind-canonical-classes';
import tailwindcss from 'eslint-plugin-tailwindcss';
import tseslint from 'typescript-eslint';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

export default tseslint.config(
  // Spread the recommended flat config for tailwindcss plugin
  ...tailwindcss.configs['flat/recommended'],
  {
    files: ['src/**/*.{tsx,jsx,ts,js}'],
    languageOptions: {
      parser: tseslint.parser,
      parserOptions: {
        ecmaFeatures: { jsx: true },
      },
    },
    plugins: {
      'tailwind-canonical-classes': tailwindCanonicalClasses,
    },
    settings: {
      tailwindcss: {
        // For v4 CSS-based config, point to your CSS file
        config: path.join(__dirname, 'src/index.css'),
        cssFiles: ['src/index.css', 'src/**/*.css'],
        // Add callees for class utility functions used with shadcn/ui
        callees: ['classnames', 'clsx', 'ctl', 'cva', 'tv', 'cn'],
        // Whitelist custom classes and third-party patterns (regex patterns)
        whitelist: [
          // shadcn/ui color variants
          'text-destructive-foreground',
          'bg-destructive-foreground',
          // shadcn/ui data attribute animations (Radix UI)
          'data-\\[.*\\]:.*',
          'animate-in',
          'animate-out',
          'fade-in-\\d+',
          'fade-out-\\d+',
          'zoom-in-\\d+',
          'zoom-out-\\d+',
          'slide-in-from-.*',
          'slide-out-to-.*',
          // React Flow internal classes
          'react-flow__.*',
          'nodrag',
          'nopan',
          'nowheel',
          // Custom page/component identifiers (used for CSS targeting)
          'run-detail-page',
          'multi-target',
          'monitor-name',
          'target-id',
          'target-rtt',
          'target-samples',
          'phase-.*',
        ],
      },
    },
    rules: {
      // Class ordering via tailwind-canonical-classes
      // NOTE: Disabled - plugin incorrectly suggests suffix ! modifier (max-w-[95vw]!)
      // but Tailwind v4 requires prefix ! modifier (!max-w-[95vw])
      // Also incorrectly suggests w-200 instead of w-[800px]
      // TODO: Re-enable when plugin is updated for Tailwind v4 support
      'tailwind-canonical-classes/tailwind-canonical-classes': 'off',
      // Detect invalid/custom classes like w-350 (should be w-[350px])
      'tailwindcss/no-custom-classname': 'warn',
      // Detect conflicting classes like p-2 p-3
      'tailwindcss/no-contradicting-classname': 'warn',
      // Suggest config values instead of arbitrary (m-[1.25rem] -> m-5)
      'tailwindcss/no-unnecessary-arbitrary-value': 'warn',
      // Disable classnames-order (handled by tailwind-canonical-classes when re-enabled)
      'tailwindcss/classnames-order': 'off',
      // Temporary workaround: plugin rule crashes with ESLint 10
      'tailwindcss/enforces-shorthand': 'off',
    },
  },
);
