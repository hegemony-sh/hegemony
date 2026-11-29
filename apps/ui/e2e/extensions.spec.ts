// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import { test, expect } from './fixtures/base';
import type { Page } from '@playwright/test';
import { setupApiMocks } from './mocks/api';
import type { CapabilityItem, ExtensionAdminRead, ExtensionRead } from '../src/api/contract';

/** An action as the API serves it, with the defaults filled in. */
function action(fields: { label: string; method: string; path: string } & Record<string, unknown>) {
  return {
    query: {},
    confirm: '',
    destructive: false,
    next_page: '',
    when: [],
    download: false,
    ...fields,
  };
}

/** A page as the API serves it, with the defaults filled in. */
function extensionPage(
  fields: { id: string; title: string; kind: string } & Record<string, unknown>,
) {
  return {
    description: '',
    source: '',
    source_query: {},
    items_key: 'items',
    item_key: '',
    columns: [],
    row_link: null,
    row_actions: [],
    links: [],
    actions: [],
    inputs: [],
    submit: null,
    refresh_seconds: 0,
    ...fields,
  };
}

const deleteItem = action({
  label: 'Delete',
  method: 'DELETE',
  path: '/demo/items/{name}',
  confirm: 'The item is gone for good.',
  destructive: true,
});

const demo = {
  id: 'demo',
  name: 'Demo',
  description: 'Shows how an extension plugs in.',
  version: '1.2.0',
  pages: [
    extensionPage({
      id: 'items',
      title: 'Demo Items',
      kind: 'table',
      description: 'Everything the demo keeps.',
      source: '/demo/items',
      columns: [
        { key: 'name', label: 'Name', format: 'text' },
        { key: 'size', label: 'Size', format: 'bytes' },
        { key: 'pinned', label: 'Pinned', format: 'boolean' },
      ],
      row_link: { label: 'Open', page: 'item', params: { name: 'name' } },
      row_actions: [deleteItem],
      links: [{ label: 'New item', page: 'new', params: {} }],
    }),
    extensionPage({
      id: 'item',
      title: 'Demo Item',
      kind: 'detail',
      source: '/demo/item',
      source_query: { name: 'name' },
      columns: [
        { key: 'name', label: 'Name', format: 'text' },
        { key: 'size', label: 'Size', format: 'bytes' },
        { key: 'origin.kind', label: 'Origin', format: 'code' },
      ],
      actions: [{ ...deleteItem, next_page: 'items' }],
    }),
    extensionPage({
      id: 'new',
      title: 'New Demo Item',
      kind: 'form',
      inputs: [
        { key: 'name', label: 'Name', type: 'text', required: true, options: [], help: '' },
        {
          key: 'size',
          label: 'Size',
          type: 'number',
          required: false,
          options: [],
          help: 'In bytes.',
        },
        { key: 'pinned', label: 'Pinned', type: 'boolean', required: false, options: [], help: '' },
      ],
      submit: action({ label: 'Create', method: 'POST', path: '/demo/items', next_page: 'item' }),
    }),
    extensionPage({
      id: 'remove',
      title: 'Remove Demo Item',
      kind: 'form',
      inputs: [{ key: 'name', label: 'Name', type: 'text', required: true, options: [], help: '' }],
      submit: { ...deleteItem, confirm: 'Remove it for good?', next_page: 'items' },
    }),
  ],
  menu: [{ label: 'Demo Items', page: 'items', group: 'extensions', icon: 'box' }],
} as ExtensionRead;

interface DemoItem {
  name: string;
  size: number;
  pinned: boolean;
  origin: { kind: string };
}

interface Calls {
  deletes: string[];
  creates: unknown[];
  switches: { id: string; body: unknown }[];
}

async function mockExtensions(
  page: Page,
  options: {
    enabled?: ExtensionRead[];
    installed?: ExtensionAdminRead[];
    capabilities?: CapabilityItem[];
    /** An error detail the switch answers 409 with. */
    switchConflict?: string;
    /** Items besides alpha and beta. */
    extraItems?: DemoItem[];
  } = {},
): Promise<Calls> {
  await setupApiMocks(page);
  const calls: Calls = { deletes: [], creates: [], switches: [] };
  const items: DemoItem[] = [
    { name: 'alpha', size: 2048, pinned: true, origin: { kind: 'upload' } },
    { name: 'beta', size: 10, pinned: false, origin: { kind: 'copy' } },
    ...(options.extraItems ?? []),
  ];
  let enabled = options.enabled ?? [demo];
  const installed = options.installed ?? [];

  // Registered after setupApiMocks, so these win.
  if (options.capabilities) {
    const capabilities = options.capabilities;
    await page.route('**/api/auth/capabilities', (route) =>
      route.request().method() === 'GET'
        ? route.fulfill({ json: { items: capabilities } })
        : route.fallback(),
    );
  }
  await page.route('**/api/extensions', (route) =>
    route.request().method() === 'GET'
      ? route.fulfill({ json: { items: enabled } })
      : route.fallback(),
  );
  await page.route('**/api/demo/items', async (route) => {
    const request = route.request();
    if (request.method() === 'GET') {
      await route.fulfill({ json: { items } });
    } else if (request.method() === 'POST') {
      const body = request.postDataJSON() as DemoItem;
      calls.creates.push(body);
      items.push({ ...body, origin: { kind: 'form' } });
      await route.fulfill({ status: 201, json: body });
    } else {
      await route.fallback();
    }
  });
  await page.route('**/api/demo/items/*', async (route) => {
    if (route.request().method() !== 'DELETE') {
      await route.fallback();
      return;
    }
    const name = decodeURIComponent(new URL(route.request().url()).pathname.split('/').pop()!);
    calls.deletes.push(name);
    items.splice(
      items.findIndex((item) => item.name === name),
      1,
    );
    await route.fulfill({ status: 204, body: '' });
  });
  await page.route('**/api/demo/item?*', async (route) => {
    const name = new URL(route.request().url()).searchParams.get('name');
    const item = items.find((candidate) => candidate.name === name);
    await (item
      ? route.fulfill({ json: item })
      : route.fulfill({ status: 404, json: { detail: 'No such item' } }));
  });
  await page.route('**/api/settings/extensions', (route) =>
    route.request().method() === 'GET'
      ? route.fulfill({ json: { items: installed } })
      : route.fallback(),
  );
  await page.route('**/api/settings/extensions/*', async (route) => {
    if (route.request().method() !== 'PUT') {
      await route.fallback();
      return;
    }
    const id = new URL(route.request().url()).pathname.split('/').pop()!;
    const body = route.request().postDataJSON() as { enabled: boolean };
    calls.switches.push({ id, body });
    if (options.switchConflict) {
      await route.fulfill({ status: 409, json: { detail: options.switchConflict } });
      return;
    }
    const row = installed.find((candidate) => candidate.id === id)!;
    row.enabled = body.enabled;
    row.state = body.enabled ? 'enabled' : 'disabled';
    enabled = body.enabled ? [demo] : [];
    await route.fulfill({ json: row });
  });
  return calls;
}

function capability(route: string, allowed: boolean): CapabilityItem {
  const [method, path] = route.split(' ');
  return { method, path, policy: 'admin', allowed, scope: 'platform' };
}

test.describe('Extension pages', () => {
  // The sidebar collapses into a sheet below the desktop breakpoint; the
  // navigation assertions want the desktop layout.
  test.use({ viewport: { width: 1280, height: 900 } });

  test('the menu entry opens the table, a row its detail, and delete asks first', async ({
    page,
  }) => {
    const calls = await mockExtensions(page);
    await page.goto('/home');
    const nav = page.getByRole('navigation');
    await nav.getByRole('link', { name: /^Demo Items\b/ }).click();
    await page.waitForURL('**/x/demo/items');

    await expect(page.getByRole('heading', { name: 'Demo Items', exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(nav.getByRole('link', { name: /^Demo Items\b/ })).toHaveAttribute(
      'aria-current',
      'page',
    );
    await expect(page.getByText('Everything the demo keeps.')).toBeVisible();
    const table = page.getByRole('main').getByRole('table');
    const alpha = table.getByRole('row', { name: /alpha/ });
    await expect(alpha.getByText('2 KB')).toBeVisible();
    await expect(alpha.getByText('Yes')).toBeVisible();
    await expect(table.getByRole('row', { name: /beta/ }).getByText('No')).toBeVisible();

    await alpha.getByText('alpha').click();
    await page.waitForURL('**/x/demo/item?name=alpha');
    await expect(page.getByRole('heading', { name: 'Demo Item', exact: true })).toBeVisible();
    await expect(page.getByText('upload')).toBeVisible();
    // The one menu entry stays highlighted on the extension's other pages.
    await expect(nav.getByRole('link', { name: /^Demo Items\b/ })).toHaveClass(/bg-accent/);

    await page.getByRole('button', { name: 'Delete' }).click();
    const dialog = page.getByRole('alertdialog').or(page.getByRole('dialog'));
    await expect(dialog.getByText('The item is gone for good.')).toBeVisible();
    await dialog.getByRole('button', { name: 'Delete', exact: true }).click();
    await page.waitForURL('**/x/demo/items?name=alpha');
    expect(calls.deletes).toEqual(['alpha']);
    await expect(table.getByRole('row', { name: /alpha/ })).toHaveCount(0);
    await expect(table.getByRole('row', { name: /beta/ })).toBeVisible();
  });

  test('a row action calls its route with the row value', async ({ page }) => {
    const calls = await mockExtensions(page);
    await page.goto('/x/demo/items');
    const beta = page.getByRole('main').getByRole('table').getByRole('row', { name: /beta/ });
    await beta.getByRole('button', { name: 'Delete' }).click();
    const dialog = page.getByRole('alertdialog').or(page.getByRole('dialog'));
    await dialog.getByRole('button', { name: 'Delete', exact: true }).click();
    await expect(beta).toHaveCount(0);
    expect(calls.deletes).toEqual(['beta']);
    // The row click did not fire: the page stayed.
    await expect(page).toHaveURL(/\/x\/demo\/items$/);
  });

  test('the form checks its inputs, sends JSON and opens the next page', async ({ page }) => {
    const calls = await mockExtensions(page);
    await page.goto('/x/demo/items');
    await page.getByRole('button', { name: 'New item' }).click();
    await page.waitForURL('**/x/demo/new');
    await expect(page.getByRole('heading', { name: 'New Demo Item', exact: true })).toBeVisible();
    await expect(page.getByText('In bytes.')).toBeVisible();

    await page.getByRole('button', { name: 'Create' }).click();
    await expect(page.getByRole('alert').getByText('Name is required')).toBeVisible();
    expect(calls.creates).toEqual([]);

    await page.getByRole('textbox', { name: /^Name/ }).fill('gamma');
    await page.getByRole('spinbutton', { name: 'Size' }).fill('4096');
    await page.getByRole('checkbox', { name: 'Pinned' }).check();
    await page.getByRole('button', { name: 'Create' }).click();
    await page.waitForURL('**/x/demo/item?name=gamma&size=4096&pinned=true');
    expect(calls.creates).toEqual([{ name: 'gamma', size: 4096, pinned: true }]);
    await expect(page.getByText('4 KB')).toBeVisible();
  });

  test('the capabilities hide the menu entry, the page and the buttons', async ({ page }) => {
    await mockExtensions(page, {
      capabilities: [
        capability('GET /demo/items', false),
        capability('GET /demo/item', true),
        capability('DELETE /demo/items/{name}', false),
        capability('POST /demo/items', false),
      ],
    });
    await page.goto('/x/demo/items');
    await expect(page.getByText('You do not have permission to open this page.')).toBeVisible({
      timeout: 15000,
    });
    await expect(
      page.getByRole('navigation').getByRole('link', { name: /Demo Items/ }),
    ).toHaveCount(0);

    await page.goto('/x/demo/item?name=alpha');
    await expect(page.getByRole('heading', { name: 'Demo Item', exact: true })).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByRole('button', { name: 'Delete' })).toBeDisabled();
  });

  test("a form's submit asks first when its action has confirm text", async ({ page }) => {
    const calls = await mockExtensions(page);
    await page.goto('/x/demo/remove');
    const name = page.getByRole('textbox', { name: /^Name/ });
    await name.fill('beta');
    // Enter submits through the same path as the button.
    await name.press('Enter');
    const dialog = page.getByRole('alertdialog').or(page.getByRole('dialog'));
    await expect(dialog.getByText('Remove it for good?')).toBeVisible();
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(dialog).toHaveCount(0);
    expect(calls.deletes).toEqual([]);

    await page.getByRole('button', { name: 'Delete' }).click();
    await dialog.getByRole('button', { name: 'Delete', exact: true }).click();
    await page.waitForURL('**/x/demo/items?name=beta');
    expect(calls.deletes).toEqual(['beta']);
  });

  test('a value that would change the route leaves its button out', async ({ page }) => {
    await mockExtensions(page, {
      extraItems: [
        { name: '..', size: 1, pinned: false, origin: { kind: 'odd' } },
        { name: 'a/b', size: 1, pinned: false, origin: { kind: 'odd' } },
      ],
    });
    await page.goto('/x/demo/items');
    const table = page.getByRole('main').getByRole('table');
    await expect(
      table.getByRole('row', { name: /alpha/ }).getByRole('button', { name: 'Delete' }),
    ).toBeVisible({ timeout: 15000 });
    for (const name of [/^\.\./, /a\/b/]) {
      const row = table.getByRole('row', { name });
      await expect(row).toBeVisible();
      await expect(row.getByRole('button', { name: 'Delete' })).toHaveCount(0);
    }
  });

  test('a row does not open a page the caller may not load', async ({ page }) => {
    await mockExtensions(page, {
      capabilities: [capability('GET /demo/items', true), capability('GET /demo/item', false)],
    });
    await page.goto('/x/demo/items');
    const alpha = page.getByRole('main').getByRole('table').getByRole('row', { name: /alpha/ });
    await alpha.getByText('alpha').click();
    await expect(page).toHaveURL(/\/x\/demo\/items$/);
  });

  test('the menu leaves extension entries out when the capabilities fail', async ({ page }) => {
    await mockExtensions(page);
    await page.route('**/api/auth/capabilities', (route) =>
      route.request().method() === 'GET'
        ? route.fulfill({ status: 500, json: { detail: 'down' } })
        : route.fallback(),
    );
    await page.goto('/home');
    const nav = page.getByRole('navigation');
    await expect(nav.getByRole('link', { name: /^Runs\b/ })).toBeVisible({ timeout: 15000 });
    await expect(nav.getByRole('link', { name: /Demo Items/ })).toHaveCount(0);
  });

  test('a page of an extension that is not enabled says so', async ({ page }) => {
    await mockExtensions(page, { enabled: [] });
    await page.goto('/x/demo/items');
    await expect(page.getByText('Page not available')).toBeVisible({ timeout: 15000 });
    await expect(
      page.getByRole('navigation').getByRole('link', { name: /Demo Items/ }),
    ).toHaveCount(0);
  });
});

const installedDemo: ExtensionAdminRead = {
  id: 'demo',
  name: 'Demo',
  description: 'Shows how an extension plugs in.',
  distribution: 'hegemony-demo',
  version: '1.2.0',
  state: 'disabled',
  enabled: false,
  reason: null,
  updated_at: null,
  updated_by: null,
};

const refusedBroken: ExtensionAdminRead = {
  id: 'broken',
  name: 'broken',
  description: '',
  distribution: 'hegemony-broken',
  version: '0.1.0',
  state: 'refused',
  enabled: false,
  reason: 'it was written for extension contract 2; this platform runs contract 1',
  updated_at: null,
  updated_by: null,
};

test.describe('Settings → Extensions', () => {
  test.use({ viewport: { width: 1280, height: 900 } });

  test('lists the installed extensions and switches one on and off', async ({ page }) => {
    const calls = await mockExtensions(page, {
      enabled: [],
      installed: [{ ...installedDemo }, refusedBroken],
    });
    await page.goto('/settings');
    await page
      .getByRole('main')
      .getByRole('link', { name: /^Extensions\b/ })
      .click();
    await page.waitForURL('**/settings/extensions');
    await expect(page.getByRole('heading', { name: 'Extensions', exact: true })).toBeVisible({
      timeout: 15000,
    });

    const broken = page.getByTestId('extension-broken');
    await expect(broken.getByText('Refused')).toBeVisible();
    await expect(broken.getByText(/written for extension contract 2/)).toBeVisible();
    await expect(broken.getByRole('button')).toHaveCount(0);

    const row = page.getByTestId('extension-demo');
    await expect(row.getByText('Disabled')).toBeVisible();
    await expect(
      page.getByRole('navigation').getByRole('link', { name: /Demo Items/ }),
    ).toHaveCount(0);
    await row.getByRole('button', { name: 'Enable' }).click();
    await expect(row.getByText('Enabled', { exact: true })).toBeVisible();
    expect(calls.switches).toEqual([{ id: 'demo', body: { enabled: true } }]);
    // The sidebar picks up the newly enabled extension's menu entry.
    await expect(
      page.getByRole('navigation').getByRole('link', { name: /Demo Items/ }),
    ).toBeVisible();

    await row.getByRole('button', { name: 'Disable' }).click();
    const dialog = page.getByRole('alertdialog').or(page.getByRole('dialog'));
    await expect(dialog.getByText(/answers 404 for everyone/)).toBeVisible();
    await dialog.getByRole('button', { name: 'Disable', exact: true }).click();
    await expect(row.getByText('Disabled')).toBeVisible();
    expect(calls.switches).toEqual([
      { id: 'demo', body: { enabled: true } },
      { id: 'demo', body: { enabled: false } },
    ]);
    await expect(
      page.getByRole('navigation').getByRole('link', { name: /Demo Items/ }),
    ).toHaveCount(0);
  });

  test('a failed enable hook is reported and the switch stays off', async ({ page }) => {
    await mockExtensions(page, {
      enabled: [],
      installed: [{ ...installedDemo }],
      switchConflict: 'The demo extension could not be enabled: key store unreachable',
    });
    await page.goto('/settings/extensions');
    const row = page.getByTestId('extension-demo');
    await row.getByRole('button', { name: 'Enable' }).click();
    await expect(page.getByText(/key store unreachable/)).toBeVisible();
    await expect(row.getByText('Disabled')).toBeVisible();
  });

  test('without the switch route, the buttons are locked', async ({ page }) => {
    await mockExtensions(page, {
      enabled: [],
      installed: [{ ...installedDemo }],
      capabilities: [
        capability('GET /settings/extensions', true),
        capability('PUT /settings/extensions/{extension_id}', false),
      ],
    });
    await page.goto('/settings/extensions');
    await expect(
      page.getByTestId('extension-demo').getByRole('button', { name: 'Enable' }),
    ).toBeDisabled({ timeout: 15000 });
  });
});

// ---------------------------------------------------------------------------
// Conditions, downloads, uploads and refreshing pages
// ---------------------------------------------------------------------------

const lab = {
  id: 'lab',
  name: 'Lab',
  description: 'Jobs with archives.',
  version: '0.1.0',
  pages: [
    extensionPage({
      id: 'jobs',
      title: 'Lab Jobs',
      kind: 'table',
      source: '/lab/jobs',
      refresh_seconds: 2,
      item_key: 'name',
      columns: [
        { key: 'name', label: 'Name', format: 'text' },
        { key: 'state', label: 'State', format: 'badge' },
        { key: 'done', label: 'Done', format: 'progress' },
      ],
      row_link: { label: 'Open', page: 'job', params: { name: 'name' }, when: ['has_detail'] },
      row_actions: [
        action({
          label: 'Download',
          method: 'GET',
          path: '/lab/archive',
          query: { job: 'name' },
          download: true,
          when: ['finished'],
        }),
        action({
          label: 'Stop',
          method: 'DELETE',
          path: '/lab/jobs/{name}',
          confirm: 'Stop the job?',
          when: ['!finished', 'state!=queued'],
        }),
      ],
      // Read from the table's whole response.
      links: [{ label: 'Upload', page: 'upload', params: {}, when: ['can_upload'] }],
      actions: [
        action({
          label: 'Export all',
          method: 'GET',
          path: '/lab/archive',
          query: { job: 'scope' },
          download: true,
        }),
      ],
    }),
    extensionPage({
      id: 'job',
      title: 'Lab Job',
      kind: 'detail',
      source: '/lab/job',
      source_query: { name: 'name' },
      columns: [{ key: 'name', label: 'Name', format: 'text' }],
    }),
    extensionPage({
      id: 'upload',
      title: 'Upload Archive',
      kind: 'form',
      inputs: [
        { key: 'name', label: 'Job name', type: 'text', required: true, options: [], help: '' },
        {
          key: 'archive',
          label: 'Archive',
          type: 'file',
          required: true,
          options: [],
          help: 'A tar file.',
          accept: '.tar',
        },
      ],
      submit: action({
        label: 'Upload',
        method: 'POST',
        path: '/lab/upload',
        query: { name: 'name', filename: 'archive.name' },
        next_page: 'jobs',
      }),
    }),
    extensionPage({
      id: 'attach',
      title: 'Attach Notes',
      kind: 'form',
      inputs: [
        { key: 'name', label: 'Job name', type: 'text', required: true, options: [], help: '' },
        {
          key: 'notes',
          label: 'Notes',
          type: 'file',
          required: false,
          options: [],
          help: '',
          accept: '',
        },
      ],
      submit: action({
        label: 'Attach',
        method: 'PUT',
        path: '/lab/attach',
        query: { job: 'name' },
      }),
    }),
    extensionPage({
      id: 'restart',
      title: 'Restart Job',
      kind: 'form',
      inputs: [
        { key: 'name', label: 'Job name', type: 'text', required: true, options: [], help: '' },
        {
          key: 'sure',
          label: 'I am sure',
          type: 'boolean',
          required: false,
          options: [],
          help: '',
        },
      ],
      // A URL parameter and an entered value decide whether it can be sent.
      submit: action({
        label: 'Restart',
        method: 'POST',
        path: '/lab/restart',
        query: { name: 'name' },
        when: ['allowed', 'sure'],
      }),
    }),
  ],
  menu: [{ label: 'Lab Jobs', page: 'jobs', group: 'extensions', icon: 'archive' }],
} as ExtensionRead;

interface LabCalls {
  listings: number;
  archives: string[];
  uploads: { query: Record<string, string>; body: string }[];
  restarts: string[];
  attachments: { query: Record<string, string>; body: string; type: string }[];
}

async function mockLab(page: Page): Promise<LabCalls> {
  await setupApiMocks(page);
  const calls: LabCalls = { listings: 0, archives: [], uploads: [], restarts: [], attachments: [] };
  await page.route('**/api/extensions', (route) =>
    route.request().method() === 'GET'
      ? route.fulfill({ json: { items: [lab] } })
      : route.fallback(),
  );
  await page.route('**/api/lab/jobs', async (route) => {
    calls.listings += 1;
    await route.fulfill({
      json: {
        can_upload: true,
        scope: 'everything',
        items: [
          { name: 'alpha', state: 'running', done: 40, finished: false, has_detail: true },
          { name: 'beta', state: 'done', done: 100, finished: true, has_detail: false },
          { name: 'gamma', state: 'queued', done: 0, finished: false, has_detail: false },
        ],
      },
    });
  });
  await page.route('**/api/lab/job?*', (route) => route.fulfill({ json: { name: 'alpha' } }));
  await page.route('**/api/lab/archive?*', async (route) => {
    const job = new URL(route.request().url()).searchParams.get('job') ?? '';
    calls.archives.push(job);
    await route.fulfill({
      status: 200,
      headers: {
        'Content-Type': 'application/x-tar',
        // A parameter whose name ends in "filename" must not be taken for it.
        'Content-Disposition': `attachment; x-filename="decoy.bin"; filename="${job}.tar"`,
      },
      body: `archive of ${job}`,
    });
  });
  await page.route('**/api/lab/upload?*', async (route) => {
    const url = new URL(route.request().url());
    calls.uploads.push({
      query: Object.fromEntries(url.searchParams),
      body: route.request().postDataBuffer()?.toString() ?? '',
    });
    await route.fulfill({ status: 202, json: { queued: true } });
  });
  await page.route('**/api/lab/attach?*', async (route) => {
    const request = route.request();
    calls.attachments.push({
      query: Object.fromEntries(new URL(request.url()).searchParams),
      body: request.postDataBuffer()?.toString() ?? '',
      type: (await request.allHeaders())['content-type'] ?? '',
    });
    await route.fulfill({ status: 200, json: { attached: true } });
  });
  await page.route('**/api/lab/restart?*', async (route) => {
    calls.restarts.push(new URL(route.request().url()).searchParams.get('name') ?? '');
    await route.fulfill({ status: 200, json: { restarted: true } });
  });
  return calls;
}

test.describe('Extension page features', () => {
  test.use({ viewport: { width: 1280, height: 900 } });

  test('conditions decide which buttons and links show, row by row', async ({ page }) => {
    await mockLab(page);
    await page.goto('/x/lab/jobs');
    const table = page.getByRole('main').getByRole('table');
    const alpha = table.getByRole('row', { name: /alpha/ });
    const beta = table.getByRole('row', { name: /beta/ });
    const gamma = table.getByRole('row', { name: /gamma/ });
    await expect(alpha.getByRole('button', { name: 'Stop' })).toBeVisible({ timeout: 15000 });
    await expect(alpha.getByRole('button', { name: 'Download' })).toHaveCount(0);
    await expect(beta.getByRole('button', { name: 'Download' })).toBeVisible();
    await expect(beta.getByRole('button', { name: 'Stop' })).toHaveCount(0);
    // Not finished, but queued: neither.
    await expect(gamma.getByRole('button')).toHaveCount(0);
    // The badge and progress formats.
    await expect(alpha.getByText('running')).toBeVisible();
    await expect(alpha.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '40');
    // The header link reads the table's whole response.
    await expect(page.getByRole('button', { name: 'Upload' })).toBeVisible();

    // Only a row whose condition holds opens its link.
    await beta.getByText('beta').click();
    await expect(page).toHaveURL(/\/x\/lab\/jobs$/);
    await alpha.getByText('alpha').click();
    await page.waitForURL('**/x/lab/job?name=alpha');
  });

  test('a download saves what its route answers, named by the route', async ({ page }) => {
    const calls = await mockLab(page);
    await page.goto('/x/lab/jobs');
    const beta = page.getByRole('main').getByRole('table').getByRole('row', { name: /beta/ });
    const rowDownload = page.waitForEvent('download');
    await beta.getByRole('button', { name: 'Download' }).click({ timeout: 15000 });
    expect((await rowDownload).suggestedFilename()).toBe('beta.tar');

    // A header button acts on the table's whole response.
    const allDownload = page.waitForEvent('download');
    await page.getByRole('button', { name: 'Export all' }).click();
    expect((await allDownload).suggestedFilename()).toBe('everything.tar');
    expect(calls.archives).toEqual(['beta', 'everything']);
    await expect(page).toHaveURL(/\/x\/lab\/jobs$/);
  });

  test('a file form sends the file as the body and its values in the query', async ({ page }) => {
    const calls = await mockLab(page);
    await page.goto('/x/lab/upload');
    await expect(page.getByText('A tar file.')).toBeVisible({ timeout: 15000 });
    await page.getByRole('textbox', { name: /^Job name/ }).fill('delta');
    await page.getByRole('button', { name: 'Upload' }).click();
    await expect(page.getByRole('alert').getByText('Archive is required')).toBeVisible();
    expect(calls.uploads).toEqual([]);

    await page.getByLabel(/^Archive/).setInputFiles({
      name: 'delta.tar',
      mimeType: 'application/x-tar',
      buffer: Buffer.from('tar bytes'),
    });
    await page.getByRole('button', { name: 'Upload' }).click();
    await page.waitForURL('**/x/lab/jobs?name=delta');
    expect(calls.uploads).toEqual([
      { query: { name: 'delta', filename: 'delta.tar' }, body: 'tar bytes' },
    ]);
  });

  test('a file form without its optional file sends no body', async ({ page }) => {
    const calls = await mockLab(page);
    await page.goto('/x/lab/attach');
    await page.getByRole('textbox', { name: /^Job name/ }).fill('alpha', { timeout: 15000 });
    await page.getByRole('button', { name: 'Attach' }).click();
    // Its values go in the query; the body is the file's, so with none, nothing.
    await expect.poll(() => calls.attachments.length).toBe(1);
    expect(calls.attachments[0]).toEqual({ query: { job: 'alpha' }, body: '', type: '' });
  });

  test("a form sends only while its submit's conditions hold", async ({ page }) => {
    const calls = await mockLab(page);
    await page.goto('/x/lab/restart?allowed=false');
    const name = page.getByRole('textbox', { name: /^Job name/ });
    await name.fill('alpha', { timeout: 15000 });
    await page.getByRole('checkbox', { name: 'I am sure' }).check();
    // The URL says no: no button, and Enter in a field sends nothing either.
    await expect(page.getByRole('button', { name: 'Restart' })).toHaveCount(0);
    await name.press('Enter');

    await page.goto('/x/lab/restart?allowed=true');
    await page.getByRole('textbox', { name: /^Job name/ }).fill('alpha', { timeout: 15000 });
    // Allowed, but the entered value says no until the box is ticked.
    await expect(page.getByRole('button', { name: 'Restart' })).toHaveCount(0);
    await page.getByRole('checkbox', { name: 'I am sure' }).check();
    await page.getByRole('button', { name: 'Restart' }).click();
    await expect.poll(() => calls.restarts).toEqual(['alpha']);
  });

  test('an open confirmation keeps its item when a reload reorders the rows', async ({ page }) => {
    await mockLab(page);
    let listings = 0;
    const stopped: string[] = [];
    const job = (name: string) => ({
      name,
      state: 'running',
      done: 10,
      finished: false,
      has_detail: false,
    });
    // Registered after mockLab, so these win: the reloads list beta first.
    await page.route('**/api/lab/jobs', (route) => {
      listings += 1;
      const items = listings === 1 ? [job('alpha'), job('beta')] : [job('beta'), job('alpha')];
      return route.fulfill({ json: { can_upload: false, scope: 'all', items } });
    });
    await page.route('**/api/lab/jobs/*', async (route) => {
      expect(route.request().method()).toBe('DELETE');
      stopped.push(new URL(route.request().url()).pathname.split('/').pop() ?? '');
      await route.fulfill({ status: 204 });
    });
    await page.goto('/x/lab/jobs');
    const main = page.getByRole('main');
    await main
      .getByRole('row', { name: /alpha/ })
      .getByRole('button', { name: 'Stop' })
      .click({ timeout: 15000 });
    const dialog = page.getByRole('alertdialog').or(page.getByRole('dialog'));
    await expect(dialog.getByText('Stop the job?')).toBeVisible();
    await expect.poll(() => listings, { timeout: 8000 }).toBeGreaterThan(1);
    // Beta is listed first now. (The open dialog hides the page from the
    // accessibility tree, so the rows are found by their markup.)
    await expect(page.locator('main tbody tr').first()).toContainText('beta');
    await dialog.getByRole('button', { name: 'Stop', exact: true }).click();
    await expect.poll(() => stopped).toEqual(['alpha']);
  });

  test('a table set to refresh reloads on its own', async ({ page }) => {
    const calls = await mockLab(page);
    await page.goto('/x/lab/jobs');
    await expect(page.getByRole('heading', { name: 'Lab Jobs', exact: true })).toBeVisible({
      timeout: 15000,
    });
    const first = calls.listings;
    await expect.poll(() => calls.listings, { timeout: 8000 }).toBeGreaterThan(first);
  });
});
