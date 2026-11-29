// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import tailwindcss from '@tailwindcss/vite';
import react from '@vitejs/plugin-react';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { defineConfig } from 'vite';

const port = Number(process.env.PORT ?? 5173);
const extraAllowedHosts = (process.env.UI_ALLOWED_HOSTS ?? '')
  .split(',')
  .map((host: string) => host.trim())
  .filter(Boolean);
const allowedHosts = Array.from(new Set(['ui', 'localhost', '127.0.0.1', ...extraAllowedHosts]));

// API target: use 'api' hostname in Docker, localhost otherwise
// When running E2E tests, mocks intercept all /api/* requests anyway
const apiTarget = process.env.API_URL ?? 'http://localhost:8000';

// Which release and commit this bundle is. The user menu shows them next to
// the API's own (GET /system/version) and warns when the two differ, which
// means the browser holds a UI from another release. The version is the one
// scripts/bump-version.sh writes into package.json; the commit comes from the
// image build (deploy/compose/Dockerfile.ui.prod) and is "unknown" elsewhere.
const uiVersion = (
  JSON.parse(readFileSync(path.resolve(__dirname, 'package.json'), 'utf8')) as { version: string }
).version;
const uiCommit = process.env.HEGEMONY_BUILD_COMMIT?.trim() || 'unknown';

export default defineConfig({
  plugins: [react(), tailwindcss()],
  define: {
    __HEGEMONY_UI_VERSION__: JSON.stringify(uiVersion),
    __HEGEMONY_UI_COMMIT__: JSON.stringify(uiCommit),
  },
  envPrefix: [
    'VITE_',
    'HEGEMONY_UI_QUERY_DEVTOOLS_ENABLED',
    'HEGEMONY_UI_MAX_TERMINAL_LINES',
    'HEGEMONY_UI_LIGHT_THEME_ENABLED',
  ],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  server: {
    host: '0.0.0.0',
    port,
    // Allow intra-compose access (e.g., worker -> http://ui:5173)
    // so outgoing webhook tests can target the UI service proxy path.
    allowedHosts,
    proxy: {
      '/api': {
        target: apiTarget,
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
      },
    },
    watch: {
      // Use polling for Docker bind mounts (file system events don't work reliably)
      usePolling: true,
      interval: 1000,
    },
  },
});
