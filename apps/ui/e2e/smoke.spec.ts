// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { Locator } from '@playwright/test';

import { test, expect } from './fixtures/base';
import { setupApiMocks } from './mocks/api';

const autoLoginRedirectStorageKey = 'hegemony.auth.auto-login-redirect-attempted';

const oldSyntheticSvgAssets = [
  '/brand/hegemony-icon-app.svg',
  '/brand/hegemony-mark-dark.svg',
  '/brand/hegemony-mark-light.svg',
];

const collapsedMenuIconDarkSrcSet =
  '/brand/collapsed-menu-icon-dark.png 1x, /brand/collapsed-menu-icon-dark@2x.png 2x, /brand/collapsed-menu-icon-dark@3x.png 3x';
const collapsedMenuIconLightSrcSet =
  '/brand/collapsed-menu-icon-light.png 1x, /brand/collapsed-menu-icon-light@2x.png 2x, /brand/collapsed-menu-icon-light@3x.png 3x';

async function expectServedAsset(page: Parameters<typeof setupApiMocks>[0], path: string) {
  const response = await page.request.get(path);
  expect(response.ok(), `${path} should be served successfully`).toBeTruthy();
}

async function expectTriggerNotActiveOrVisiblyFocused(trigger: Locator) {
  const isTriggerActive = await trigger.evaluate((element) => document.activeElement === element);
  expect(isTriggerActive).toBe(false);

  const focusStyles = await trigger.evaluate((element) => {
    const styles = window.getComputedStyle(element);
    return {
      outlineStyle: styles.outlineStyle,
      boxShadow: styles.boxShadow,
    };
  });
  // An outline whose style is `none` draws nothing, whatever its width, so the
  // width is not read: Chromium 143 computes it as 0px in that case, while
  // Chromium 153 reports the unchanged initial width (`medium`, 3px).
  expect(focusStyles.outlineStyle).toBe('none');
  expect(focusStyles.boxShadow).toBe('none');
}

/**
 * Smoke tests are quick, basic checks that verify the app loads and navigates properly.
 * They should NOT test full CRUD operations - those belong in page-specific tests.
 * Run these before full test suite to catch obvious deployment issues.
 */
test.describe('Smoke Tests @smoke', () => {
  test.beforeEach(async ({ page }) => {
    await setupApiMocks(page);
  });

  test('app loads and shows navigation', async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto('/');

    // App should load with navigation. Scoped to the sidebar landmark: the
    // Home dashboard rendered at '/' carries same-named links in its content.
    const nav = page.getByRole('navigation');
    await expect(nav.getByRole('link', { name: /^Home\b/ })).toBeVisible();
    await expect(nav.getByRole('link', { name: /^Flows\b/ })).toBeVisible();
    await expect(nav.getByRole('link', { name: /^Runs\b/ })).toBeVisible();
    // Schedules and Webhooks merged into a single "Triggers" entry.
    await expect(nav.getByRole('link', { name: /^Triggers\b/ })).toBeVisible();
    await expect(nav.getByRole('link', { name: /^Schedules\b/ })).toHaveCount(0);
    await expect(nav.getByRole('link', { name: /^Webhooks\b/ })).toHaveCount(0);
    const inventoryButton = nav.getByRole('button', { name: /^Inventory\b/ });
    await expect(inventoryButton).toBeVisible();
    await expect(nav.getByRole('link', { name: /^Inventory\b/ })).toHaveCount(0);

    await expect(nav.getByRole('link', { name: /^Sites\b/ })).toHaveCount(0);
    await expect(nav.getByRole('link', { name: /^Devices\b/ })).toHaveCount(0);
    // Hover must not expand the click-controlled inventory submenu.
    await inventoryButton.hover();
    await expect(nav.getByRole('link', { name: /^Sites\b/ })).toHaveCount(0);
    await expect(nav.getByRole('link', { name: /^Devices\b/ })).toHaveCount(0);

    await inventoryButton.click();
    await expect(inventoryButton).toHaveAttribute('aria-expanded', 'true');
    await expect(nav.getByRole('link', { name: /^Sites\b/ })).toBeVisible();
    await expect(nav.getByRole('link', { name: /^Devices\b/ })).toBeVisible();
    await inventoryButton.click();
    await expect(inventoryButton).toHaveAttribute('aria-expanded', 'false');
    await expect(nav.getByRole('link', { name: /^Sites\b/ })).toHaveCount(0);
    await expect(nav.getByRole('link', { name: /^Devices\b/ })).toHaveCount(0);
    // Artifacts is the same kind of submenu: Terraform States and Binary
    // Artifacts sit behind a click-controlled trigger (Container Images joins
    // them only while the registry extension is on).
    const artifactsButton = nav.getByRole('button', { name: /^Artifacts\b/ });
    await expect(artifactsButton).toBeVisible();
    await expect(nav.getByRole('link', { name: /^Artifacts\b/ })).toHaveCount(0);
    await expect(nav.getByRole('link', { name: /^Terraform States\b/ })).toHaveCount(0);
    await artifactsButton.click();
    await expect(artifactsButton).toHaveAttribute('aria-expanded', 'true');
    await expect(nav.getByRole('link', { name: /^Terraform States\b/ })).toBeVisible();
    await expect(nav.getByRole('link', { name: /^Binary Artifacts\b/ })).toBeVisible();
    await expect(nav.getByRole('link', { name: /^Container Images\b/ })).toHaveCount(0);
    await artifactsButton.click();
    await expect(nav.getByRole('link', { name: /^Binary Artifacts\b/ })).toHaveCount(0);
    await expect(nav.getByRole('link', { name: /^Settings\b/ })).toBeVisible();
  });

  test('auth-required state auto redirects to Keycloak authorize endpoint', async ({ page }) => {
    const issuer = 'http://localhost:8081/realms/hegemony';
    await page.addInitScript((storageKey) => {
      window.sessionStorage.removeItem(storageKey);
    }, autoLoginRedirectStorageKey);
    await page.route('**/api/auth/config', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          auth_enabled: true,
          issuer,
          client_id: 'hegemony-ui',
          audience: 'hegemony-api',
        },
      });
    });
    await page.route('**/realms/hegemony/.well-known/openid-configuration', async (route) => {
      await route.fulfill({
        status: 200,
        headers: { 'access-control-allow-origin': '*' },
        json: {
          issuer,
          authorization_endpoint: `${issuer}/protocol/openid-connect/auth`,
          token_endpoint: `${issuer}/protocol/openid-connect/token`,
          userinfo_endpoint: `${issuer}/protocol/openid-connect/userinfo`,
          jwks_uri: `${issuer}/protocol/openid-connect/certs`,
          end_session_endpoint: `${issuer}/protocol/openid-connect/logout`,
          response_types_supported: ['code'],
          subject_types_supported: ['public'],
          id_token_signing_alg_values_supported: ['RS256'],
          scopes_supported: ['openid', 'profile', 'email'],
          token_endpoint_auth_methods_supported: ['none'],
          code_challenge_methods_supported: ['S256'],
        },
      });
    });
    await page.route('**/realms/hegemony/protocol/openid-connect/auth**', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'text/html',
        body: '<!doctype html><html><body><h1>Sign in to Hegemony</h1></body></html>',
      });
    });

    await page.goto('/');

    await page.waitForURL(/\/realms\/hegemony\/protocol\/openid-connect\/auth/);
    await expect(page.getByRole('heading', { name: 'Sign in to Hegemony' })).toBeVisible();
  });

  test('auth-required state does not auto-redirect when loop guard key is present', async ({
    page,
  }) => {
    const issuer = 'http://localhost:8081/realms/hegemony';
    await page.addInitScript((storageKey) => {
      window.sessionStorage.setItem(storageKey, 'true');
    }, autoLoginRedirectStorageKey);
    await page.route('**/api/auth/config', async (route) => {
      await route.fulfill({
        status: 200,
        json: {
          auth_enabled: true,
          issuer,
          client_id: 'hegemony-ui',
          audience: 'hegemony-api',
        },
      });
    });
    await page.route('**/realms/hegemony/.well-known/openid-configuration', async (route) => {
      await route.fulfill({
        status: 200,
        headers: { 'access-control-allow-origin': '*' },
        json: {
          issuer,
          authorization_endpoint: `${issuer}/protocol/openid-connect/auth`,
          token_endpoint: `${issuer}/protocol/openid-connect/token`,
          userinfo_endpoint: `${issuer}/protocol/openid-connect/userinfo`,
          jwks_uri: `${issuer}/protocol/openid-connect/certs`,
          end_session_endpoint: `${issuer}/protocol/openid-connect/logout`,
          response_types_supported: ['code'],
          subject_types_supported: ['public'],
          id_token_signing_alg_values_supported: ['RS256'],
          scopes_supported: ['openid', 'profile', 'email'],
          token_endpoint_auth_methods_supported: ['none'],
          code_challenge_methods_supported: ['S256'],
        },
      });
    });
    await page.route('**/realms/hegemony/protocol/openid-connect/auth**', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'text/html',
        body: '<!doctype html><html><body><h1>Sign in to Hegemony</h1></body></html>',
      });
    });

    await page.goto('/');

    await expect(
      page.getByText(/automatic redirect paused to avoid a sign-in loop/i),
    ).toBeVisible();
    await expect(page.getByRole('button', { name: /continue to keycloak/i })).toBeVisible();
    await expect(page).not.toHaveURL(/\/realms\/hegemony\/protocol\/openid-connect\/auth/);
    await expect(page.getByRole('heading', { name: 'Sign in to Hegemony' })).toHaveCount(0);
  });

  test('desktop branding uses icon plus text home wordmark and no visible legacy SVG assets', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto('/');

    const homeLink = page.getByRole('link', { name: 'Hegemony home' });
    await expect(homeLink).toBeVisible();
    await expect(homeLink).toHaveAttribute('href', '/home');
    await expect(homeLink.getByText('HEGEMONY.sh', { exact: true })).toBeVisible();
    const expandedLogo = homeLink.locator('img');
    await expect(expandedLogo).toHaveAttribute('src', '/brand/collapsed-menu-icon-dark.png');
    await expect(expandedLogo).toHaveAttribute('srcset', collapsedMenuIconDarkSrcSet);

    const userButton = page.getByRole('button', { name: /^dev$/ });
    const collapseButton = page.getByRole('button', { name: 'Collapse sidebar' });
    await expect(userButton).toBeVisible();
    await expect(collapseButton).toBeVisible();

    const userBox = await userButton.boundingBox();
    const collapseBox = await collapseButton.boundingBox();
    expect(userBox).not.toBeNull();
    expect(collapseBox).not.toBeNull();
    expect(collapseBox!.x).toBeGreaterThan(userBox!.x);

    const runsNavLink = page.locator('aside nav a[href="/runs"]').first();
    const expandedRunsBox = await runsNavLink.boundingBox();
    expect(expandedRunsBox).not.toBeNull();
    const measuredNavLinks = page.locator(
      'aside nav a[href="/runs"], aside nav a[href="/flows"], aside nav a[href="/secrets"], aside nav a[href="/sites"], aside nav a[href="/settings"]',
    );
    const expandedNavTops = await measuredNavLinks.evaluateAll((links) =>
      links.map((link) => Math.round(link.getBoundingClientRect().top)),
    );

    await collapseButton.click();
    await expect(page.locator('aside')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Expand sidebar' })).toBeVisible();
    const collapsedRunsBox = await runsNavLink.boundingBox();
    expect(collapsedRunsBox).not.toBeNull();
    expect(Math.abs(collapsedRunsBox!.y - expandedRunsBox!.y)).toBeLessThanOrEqual(1);
    const collapsedNavTops = await measuredNavLinks.evaluateAll((links) =>
      links.map((link) => Math.round(link.getBoundingClientRect().top)),
    );
    expect(collapsedNavTops).toEqual(expandedNavTops);

    const collapsedLogo = page.getByRole('link', { name: 'Hegemony home' }).locator('img');
    await expect(collapsedLogo).toHaveAttribute('src', '/brand/collapsed-menu-icon-dark.png');
    await expect(collapsedLogo).toHaveAttribute('srcset', collapsedMenuIconDarkSrcSet);

    const imageSources = await page
      .locator('img')
      .evaluateAll((images) =>
        images.flatMap((image) => [
          image.getAttribute('src') ?? '',
          image.getAttribute('srcset') ?? '',
        ]),
      );
    for (const legacyAsset of oldSyntheticSvgAssets) {
      expect(imageSources.join(' ')).not.toContain(legacyAsset);
    }

    await expectServedAsset(page, '/brand/collapsed-menu-icon-dark.png');
    await expectServedAsset(page, '/brand/collapsed-menu-icon-dark@2x.png');
    await expectServedAsset(page, '/brand/collapsed-menu-icon-dark@3x.png');
  });

  test('light theme keeps the subtle shell grid and uses the text wordmark', async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto('/');

    await page.getByRole('button', { name: /^dev$/ }).click();
    await page.getByRole('menuitem', { name: /Light Theme/ }).click();

    await expect(page.locator('#root > div.flex.min-h-screen')).toHaveClass(/\bbg-grid\b/);
    await expect(page.locator('html')).not.toHaveClass(/\bdark\b/);

    const homeLink = page.getByRole('link', { name: 'Hegemony home' });
    await expect(homeLink.getByText('HEGEMONY.sh', { exact: true })).toBeVisible();
    const expandedLogo = homeLink.locator('img');
    await expect(expandedLogo).toHaveAttribute('src', '/brand/collapsed-menu-icon-light.png');
    await expect(expandedLogo).toHaveAttribute('srcset', collapsedMenuIconLightSrcSet);

    await page.getByRole('button', { name: 'Collapse sidebar' }).click();
    const collapsedLogo = page.getByRole('link', { name: 'Hegemony home' }).locator('img');
    await expect(collapsedLogo).toHaveAttribute('src', '/brand/collapsed-menu-icon-light.png');
    await expect(collapsedLogo).toHaveAttribute('srcset', collapsedMenuIconLightSrcSet);

    await expectServedAsset(page, '/brand/collapsed-menu-icon-light.png');
    await expectServedAsset(page, '/brand/collapsed-menu-icon-light@2x.png');
    await expectServedAsset(page, '/brand/collapsed-menu-icon-light@3x.png');
  });

  test('sidebar auto-collapses and keeps navigation accessible when constrained', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 900, height: 900 });
    await page.goto('/');

    const sidebar = page.locator('aside');
    await expect(sidebar).toBeVisible();
    await expect(page.locator('header')).toBeHidden();

    const autoCollapsedHomeLink = page.getByRole('link', { name: 'Hegemony home' });
    await expect(autoCollapsedHomeLink.locator('img')).toHaveAttribute(
      'src',
      '/brand/collapsed-menu-icon-dark.png',
    );
    await expect(autoCollapsedHomeLink.getByText('HEGEMONY.sh', { exact: true })).toHaveCount(0);
    await expect(
      page.getByRole('button', { name: 'Sidebar collapsed automatically' }),
    ).toBeDisabled();

    await page.setViewportSize({ width: 1280, height: 900 });
    await expect(sidebar).toBeVisible();

    let didHideForHeight = false;
    for (const height of [840, 820, 800, 780, 760, 740, 720, 700, 680, 660, 640, 630, 620]) {
      await page.setViewportSize({ width: 1280, height });
      await page.evaluate(
        () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))),
      );
      if (!(await sidebar.isVisible())) {
        didHideForHeight = true;
        break;
      }

      const autoCollapseControl = page.getByRole('button', {
        name: 'Sidebar collapsed automatically',
      });
      if ((await autoCollapseControl.count()) > 0) {
        await expect(autoCollapseControl).toBeDisabled();
      }

      const navMetrics = await sidebar.locator('nav').evaluate((nav) => ({
        clientHeight: nav.clientHeight,
        scrollHeight: nav.scrollHeight,
      }));
      expect(navMetrics.scrollHeight).toBeLessThanOrEqual(navMetrics.clientHeight + 1);
    }
    if (didHideForHeight) {
      await expect(sidebar).toBeHidden();
      const constrainedHeader = page.getByRole('banner');
      await expect(constrainedHeader).toBeVisible();
      await constrainedHeader.getByRole('button', { name: 'Toggle navigation menu' }).click();
      const constrainedDialog = page.getByRole('dialog', { name: 'Navigation Menu' });
      await expect(constrainedDialog).toBeVisible();
      await expect(constrainedDialog.getByRole('link', { name: /^Runs\b/ })).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(constrainedDialog).toBeHidden();
    } else {
      await expect(sidebar).toBeVisible();
      const navMetrics = await sidebar.locator('nav').evaluate((nav) => ({
        clientHeight: nav.clientHeight,
        scrollHeight: nav.scrollHeight,
      }));
      expect(navMetrics.scrollHeight).toBeLessThanOrEqual(navMetrics.clientHeight + 1);
    }

    await page.setViewportSize({ width: 700, height: 900 });
    await expect(sidebar).toBeHidden();

    const narrowHeader = page.getByRole('banner');
    await expect(narrowHeader).toBeVisible();
    await expect(narrowHeader.locator('img')).toHaveAttribute(
      'src',
      '/brand/collapsed-menu-icon-dark.png',
    );
    await expect(narrowHeader.getByText('HEGEMONY.sh', { exact: true })).toBeVisible();

    await narrowHeader.getByRole('button', { name: 'Toggle navigation menu' }).click();
    const dialog = page.getByRole('dialog', { name: 'Navigation Menu' });
    await expect(dialog).toBeVisible();
    await expect(dialog.locator('nav')).toHaveClass(/overflow-y-auto/);
    await expect(dialog.getByRole('link', { name: /^Runs\b/ })).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();

    await page.setViewportSize({ width: 900, height: 900 });
    await expect(sidebar).toBeVisible();
    await expect(page.locator('header')).toBeHidden();
    await expect(autoCollapsedHomeLink.getByText('HEGEMONY.sh', { exact: true })).toHaveCount(0);

    await page.setViewportSize({ width: 1280, height: 900 });
    await expect(sidebar).toBeVisible();
    await expect(page.locator('header')).toBeHidden();
    await expect(
      page.getByRole('link', { name: 'Hegemony home' }).getByText('HEGEMONY.sh', { exact: true }),
    ).toBeVisible();
  });

  test('desktop sidebar remains visible on shorter 720px tall viewports', async ({ page }) => {
    await page.setViewportSize({ width: 1366, height: 720 });
    await page.goto('/');

    const sidebar = page.locator('aside');
    await expect(sidebar).toBeVisible();
    await expect(page.locator('header')).toBeHidden();

    const homeLink = page.getByRole('link', { name: 'Hegemony home' });
    await expect(homeLink.getByText('HEGEMONY.sh', { exact: true })).toBeVisible();

    const desktopLogoBox = await homeLink.locator('img').boundingBox();
    expect(desktopLogoBox).not.toBeNull();
    expect(desktopLogoBox!.height).toBeLessThanOrEqual(40);

    await page.getByRole('button', { name: 'Collapse sidebar' }).click();
    await expect(sidebar).toBeVisible();
    await expect(page.getByRole('button', { name: 'Expand sidebar' })).toBeVisible();

    const navMetrics = await sidebar.locator('nav').evaluate((nav) => ({
      clientHeight: nav.clientHeight,
      scrollHeight: nav.scrollHeight,
    }));
    expect(navMetrics.scrollHeight).toBeLessThanOrEqual(navMetrics.clientHeight + 1);
  });

  test('mouse theme selection does not leave username trigger visibly focused', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto('/');

    const userButton = page.getByRole('button', { name: /^dev$/ });
    await userButton.click();
    await page.getByRole('menuitem', { name: /Light Theme/ }).click();
    await expect(page.getByRole('menu')).toBeHidden();

    await expectTriggerNotActiveOrVisiblyFocused(userButton);
  });

  test('mouse click outside username menu closes without leaving trigger focus', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto('/');

    const userButton = page.getByRole('button', { name: /^dev$/ });
    await userButton.click();
    await expect(page.getByRole('menu')).toBeVisible();

    const viewport = page.viewportSize();
    expect(viewport).not.toBeNull();
    await page.mouse.click(viewport!.width - 24, 80);
    await expect(page.getByRole('menu')).toBeHidden();

    await expectTriggerNotActiveOrVisiblyFocused(userButton);
  });

  test('mobile branding and navigation sheet use the icon plus text wordmark', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto('/');
    await expect(page.getByRole('heading', { level: 1, name: 'Home' })).toBeVisible({
      timeout: 15000,
    });

    const mobileHeader = page.getByRole('banner');
    await expect(mobileHeader.getByText('HEGEMONY.sh', { exact: true })).toBeVisible();
    await expect(
      mobileHeader.getByRole('button', { name: 'Toggle navigation menu' }),
    ).toBeVisible();

    await expect(mobileHeader.locator('img')).toHaveAttribute(
      'src',
      '/brand/collapsed-menu-icon-dark.png',
    );

    await mobileHeader.getByRole('button', { name: 'Toggle navigation menu' }).click();

    const dialog = page.getByRole('dialog', { name: 'Navigation Menu' });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByText('HEGEMONY.sh', { exact: true })).toBeVisible();
    await expect(dialog.locator('img')).toHaveAttribute(
      'src',
      '/brand/collapsed-menu-icon-dark.png',
    );
    await expect(dialog.getByRole('link', { name: /^Runs\b/ })).toBeVisible();
  });

  test('manifest and index metadata reference served PNG and ICO brand assets', async ({
    page,
  }) => {
    const manifestResponse = await page.request.get('/site.webmanifest');
    expect(manifestResponse.ok()).toBeTruthy();

    const manifest = (await manifestResponse.json()) as {
      name: string;
      short_name: string;
      theme_color: string;
      background_color: string;
      icons: Array<{ src: string; sizes: string; type: string; purpose: string }>;
    };
    expect(manifest.name).toBe('Hegemony');
    expect(manifest.short_name).toBe('Hegemony');
    expect(manifest.theme_color).toBe('#131313');
    expect(manifest.background_color).toBe('#131313');
    expect(manifest.icons).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          src: '/brand/pwa-192.png',
          sizes: '192x192',
          type: 'image/png',
          purpose: 'any',
        }),
        expect.objectContaining({
          src: '/brand/pwa-512.png',
          sizes: '512x512',
          type: 'image/png',
          purpose: 'any',
        }),
        expect.objectContaining({
          src: '/brand/maskable-192.png',
          sizes: '192x192',
          type: 'image/png',
          purpose: 'maskable',
        }),
        expect.objectContaining({
          src: '/brand/maskable-512.png',
          sizes: '512x512',
          type: 'image/png',
          purpose: 'maskable',
        }),
      ]),
    );

    for (const icon of manifest.icons) {
      expect(icon.src.endsWith('.png'), `${icon.src} should be PNG`).toBeTruthy();
      await expectServedAsset(page, icon.src);
    }
    for (const legacyAsset of oldSyntheticSvgAssets) {
      expect(JSON.stringify(manifest)).not.toContain(legacyAsset);
    }

    const indexResponse = await page.request.get('/');
    expect(indexResponse.ok()).toBeTruthy();
    const indexHtml = await indexResponse.text();
    expect(indexHtml).toContain('href="/brand/favicon.ico"');
    expect(indexHtml).toContain('href="/brand/favicon-48.png"');
    expect(indexHtml).toContain('href="/brand/favicon-32.png"');
    expect(indexHtml).toContain('href="/brand/favicon-16.png"');
    expect(indexHtml).toContain('href="/brand/apple-touch-icon.png"');
    expect(indexHtml).toContain('href="/site.webmanifest"');
    expect(indexHtml).not.toContain('type="image/svg+xml"');
    for (const legacyAsset of oldSyntheticSvgAssets) {
      expect(indexHtml).not.toContain(legacyAsset);
    }

    await expectServedAsset(page, '/brand/favicon.ico');
    await expectServedAsset(page, '/brand/favicon-48.png');
    await expectServedAsset(page, '/brand/favicon-32.png');
    await expectServedAsset(page, '/brand/favicon-16.png');
    await expectServedAsset(page, '/brand/apple-touch-icon.png');
  });

  test('all main pages load without error', async ({ page }) => {
    // Increase timeout for this test as it navigates multiple pages
    test.setTimeout(90000);

    // Quick check that each page renders its heading
    await page.goto('/flows');
    await expect(page.getByRole('heading', { level: 1, name: 'Flows' })).toBeVisible({
      timeout: 15000,
    });

    await page.goto('/runs');
    await expect(page.getByRole('heading', { level: 1, name: 'Runs' })).toBeVisible({
      timeout: 15000,
    });

    // Old list routes redirect to the merged Triggers page.
    await page.goto('/schedules');
    await expect(page).toHaveURL(/\/triggers\/schedules$/);
    await expect(page.getByRole('heading', { level: 1, name: 'Triggers' })).toBeVisible({
      timeout: 15000,
    });

    await page.goto('/sites');
    await expect(page.getByRole('heading', { level: 1, name: 'Sites' })).toBeVisible({
      timeout: 15000,
    });

    await page.goto('/webhooks');
    await expect(page).toHaveURL(/\/triggers\/webhooks$/);
    await expect(page.getByRole('heading', { level: 1, name: 'Triggers' })).toBeVisible({
      timeout: 15000,
    });

    await page.goto('/devices');
    await expect(page.getByRole('heading', { level: 1, name: 'Devices' })).toBeVisible({
      timeout: 15000,
    });

    await page.goto('/settings');
    await expect(page.getByRole('heading', { level: 1, name: 'Settings' })).toBeVisible({
      timeout: 15000,
    });

    await page.goto('/git-repositories');
    await expect(page.getByRole('heading', { level: 1, name: 'Git Repositories' })).toBeVisible({
      timeout: 15000,
    });
  });

  test('pages display data from API', async ({ page }) => {
    // Quick check that mock data loads on key pages
    await page.goto('/runs');
    await expect(page.getByRole('heading', { level: 1, name: 'Runs' })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByText('upgrade-router-2026-01-17-001')).toBeVisible({ timeout: 15000 });

    await page.goto('/schedules');
    await expect(page).toHaveURL(/\/triggers\/schedules$/);
    await expect(page.getByRole('heading', { level: 1, name: 'Triggers' })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByText('Daily Health Checks')).toBeVisible({ timeout: 15000 });

    await page.goto('/devices');
    await expect(page.getByRole('heading', { level: 1, name: 'Devices' })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByText('router-01', { exact: true })).toBeVisible({ timeout: 15000 });
  });
});
