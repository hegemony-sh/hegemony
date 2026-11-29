// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';

test.describe('Help drawer', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('opens route-aware help for a mapped route @smoke', async ({ page }) => {
    await page.goto('/webhooks');
    await page.getByRole('button', { name: 'Help' }).first().click();

    const drawer = page.getByRole('dialog');
    await expect(drawer.getByText('Help', { exact: true })).toBeVisible();
    // /webhooks is mapped to docs/features/webhooks.md in docs/docs-map.yaml;
    // the bundled page's H1 renders inside the drawer.
    await expect(drawer.getByRole('heading', { name: /webhook/i }).first()).toBeVisible();
    // The generated copy opens with an HTML-comment banner (SPDX + GENERATED
    // notice); skipHtml must keep it out of the rendered page - without it,
    // react-markdown shows raw HTML as literal text.
    await expect(drawer.getByText(/GENERATED FILE/)).toHaveCount(0);
    await expect(drawer.getByText(/SPDX-License-Identifier/)).toHaveCount(0);
    // The external link renders because the mocked /auth/config supplies a
    // docs_base_url - this exercises the config plumbing end to end.
    await expect(drawer.getByRole('link', { name: 'Open full documentation' })).toHaveAttribute(
      'href',
      'https://docs.example.test',
    );
  });

  test('links to bundled pages outside the route topics open in place', async ({ page }) => {
    // /flows maps only the flows guide, but the guide links to the step
    // handler reference - a bundled page from another route's mapping. The
    // drawer must open it as a transient topic (with a chip back to the
    // route's own topics), not silently fall back to the first topic.
    await page.goto('/flows');
    await page.getByRole('button', { name: 'Help' }).first().click();

    const drawer = page.getByRole('dialog');
    await expect(drawer.getByRole('heading', { name: 'Building Flows' })).toBeVisible();
    await drawer.getByRole('button', { name: 'step handler reference' }).click();
    await expect(drawer.getByRole('heading', { name: 'Step Handler Catalog' })).toBeVisible();

    // The chip row now offers the way back to the route's own topic.
    await drawer.getByRole('button', { name: 'Building Flows' }).click();
    await expect(drawer.getByRole('heading', { name: 'Building Flows' })).toBeVisible();
  });

  test('fragment links scroll within the drawer', async ({ page }) => {
    // docs/features/notifications.md (mapped to /notifications) opens with
    // a table of contents of #fragment links; clicking one must scroll
    // inside the drawer, not navigate the app.
    await page.goto('/notifications');
    await page.getByRole('button', { name: 'Help' }).first().click();

    const drawer = page.getByRole('dialog');
    const fragmentLink = drawer.locator('a[href^="#"]').first();
    await fragmentLink.waitFor();
    const targetId = ((await fragmentLink.getAttribute('href')) ?? '').slice(1);
    await fragmentLink.click();

    await expect(page).toHaveURL(/\/notifications$/);
    await expect(drawer.locator(`[id="${targetId}"]`)).toBeInViewport();
  });

  test('renders mermaid diagrams in bundled pages', async ({ page }) => {
    // docs/features/webhooks.md carries mermaid fences; they must render as
    // SVG via the lazily loaded mermaid chunk, not as raw diagram source.
    await page.goto('/webhooks');
    await page.getByRole('button', { name: 'Help' }).first().click();

    const drawer = page.getByRole('dialog');
    // Mermaid stamps aria-roledescription (e.g. "flowchart-v2") on its SVGs.
    await expect(drawer.locator('svg[aria-roledescription]').first()).toBeVisible({
      timeout: 15_000,
    });
    await expect(drawer.getByText('```mermaid')).toHaveCount(0);
  });

  test('routes without mapped docs open the all-topics index', async ({ page }) => {
    // The settings hub is a permanent 'docs: none' entry (its tiles carry the
    // mapping), so this fixture stays stable as the docs backlog shrinks.
    // Instead of a dead-end message, the drawer opens the full index, and
    // any page in it opens in place.
    await page.goto('/settings');
    await page.getByRole('button', { name: 'Help' }).first().click();

    const drawer = page.getByRole('dialog');
    await expect(
      drawer.getByText('Everything the in-app help covers.', { exact: false }),
    ).toBeVisible();
    await drawer.getByRole('button', { name: 'Building Flows' }).click();
    await expect(drawer.getByRole('heading', { name: 'Building Flows' })).toBeVisible();
    // The index stays one chip away.
    await expect(drawer.getByRole('button', { name: 'All topics' })).toBeVisible();
  });
});
