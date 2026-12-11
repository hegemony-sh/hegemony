// SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

/**
 * An approval an external system decides (a Jira issue): the list marks it,
 * the dialog shows its ticket and last check instead of Approve/Reject, and
 * only a caller allowed to override gets the override, which needs a reason.
 */
import { test, expect } from "./fixtures/base";
import type { Page } from "@playwright/test";
import type { ApprovalListItem } from "../src/api/contract";
import { setupApiMocks } from "./mocks/api";
import { createRunListItem } from "./mocks/factories";

function buildApproval(overrides: Partial<ApprovalListItem>): ApprovalListItem {
  return {
    id: "ext-1",
    run_id: "run-1",
    step_run_id: null,
    step_id: "change_approval",
    title: "Core router change",
    message: "Approve the change in Jira",
    status: "PENDING",
    requested_at: "2026-12-11T10:00:00Z",
    decided_at: null,
    decided_by: null,
    decision_comment: null,
    timeout_seconds: null,
    meta_json: {},
    kind: "approval",
    options: [],
    chosen_option: null,
    source: "external",
    external_provider: "jira",
    external_ref: "OPS-42",
    external_url: "https://jira.example.com/browse/OPS-42",
    external_checked_at: "2026-12-11T10:05:00Z",
    external_error: null,
    run_name: "core-change-1",
    flow_name: "Core change",
    ...overrides,
  };
}

function paginated(items: ApprovalListItem[]) {
  return { items, total: items.length, page: 1, per_page: 50, total_pages: 1 };
}

async function serveApprovals(page: Page, items: ApprovalListItem[]) {
  await page.route(/\/api\/approvals\/pending(\?.*)?$/, (route) =>
    route.fulfill({ status: 200, json: paginated(items) }),
  );
  await page.route(/\/api\/approvals(\?.*)?$/, (route) =>
    route.fulfill({ status: 200, json: paginated(items) }),
  );
}

/** Answer the capability check for the override route. */
async function overrideAllowed(page: Page, allowed: boolean) {
  await page.route("**/api/auth/capabilities", (route) =>
    route.fulfill({
      status: 200,
      json: {
        items: [
          {
            method: "POST",
            path: "/approvals/{approval_id}/override",
            policy: "admin",
            allowed,
            scope: "org",
          },
        ],
      },
    }),
  );
}

test.describe("External approvals @smoke", () => {
  test("the list and dialog show the Jira ticket, not the decision buttons", async ({
    page,
  }) => {
    await setupApiMocks(page);
    await overrideAllowed(page, false);
    await serveApprovals(page, [
      buildApproval({
        external_error: "Jira answered 503 Service Unavailable",
      }),
    ]);

    await page.goto("/approvals");
    await expect(page.getByText("Jira · OPS-42")).toBeVisible();

    await page.getByRole("button", { name: "Review" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByText("Decided in")).toBeVisible();
    await expect(dialog.getByRole("link", { name: "OPS-42" })).toHaveAttribute(
      "href",
      "https://jira.example.com/browse/OPS-42",
    );
    await expect(
      dialog.getByText(/The last check failed: Jira answered 503/),
    ).toBeVisible();
    await expect(
      dialog.getByText(/Only an admin can override it in Hegemony/),
    ).toBeVisible();
    await expect(dialog.getByRole("button", { name: "Approve" })).toHaveCount(
      0,
    );
    await expect(dialog.getByRole("button", { name: "Reject" })).toHaveCount(0);
    await expect(dialog.getByRole("button", { name: /Override/ })).toHaveCount(
      0,
    );
  });

  test("the open dialog shows a ticket and check that arrive later", async ({
    page,
  }) => {
    await setupApiMocks(page);
    await overrideAllowed(page, false);
    let checked = false;
    const before = buildApproval({
      external_ref: null,
      external_url: null,
      external_checked_at: null,
    });
    const serve = (route: Parameters<Parameters<Page["route"]>[1]>[0]) =>
      route.fulfill({
        status: 200,
        json: paginated([checked ? buildApproval({}) : before]),
      });
    await page.route(/\/api\/approvals\/pending(\?.*)?$/, serve);
    await page.route(/\/api\/approvals(\?.*)?$/, serve);

    await page.goto("/approvals");
    await page.getByRole("button", { name: "Review" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByText("Not created yet")).toBeVisible();
    await expect(dialog.getByText("Not checked yet")).toBeVisible();

    // The lists poll; the dialog follows the polled row while it is open.
    checked = true;
    await expect(dialog.getByRole("link", { name: "OPS-42" })).toBeVisible({
      timeout: 20000,
    });
    await expect(dialog.getByText("Not checked yet")).toHaveCount(0);
  });

  test("a ticket URL that is not http(s) is shown as text, not a link", async ({
    page,
  }) => {
    await setupApiMocks(page);
    await overrideAllowed(page, false);
    await serveApprovals(page, [
      buildApproval({ external_url: "javascript:alert(1)" }),
    ]);

    await page.goto("/approvals");
    await page.getByRole("button", { name: "Review" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByText("OPS-42")).toBeVisible();
    await expect(dialog.getByRole("link", { name: "OPS-42" })).toHaveCount(0);
    await expect(dialog.locator('a[href^="javascript:"]')).toHaveCount(0);
  });

  test("the All Approvals tab marks a decided external approval", async ({
    page,
  }) => {
    await setupApiMocks(page);
    await serveApprovals(page, [
      buildApproval({
        status: "APPROVED",
        decided_by: "jira:Jane Doe",
        decided_at: "2026-12-11T11:00:00Z",
      }),
    ]);

    await page.goto("/approvals");
    await page.getByRole("tab", { name: /All Approvals/ }).click();
    await expect(page.getByText("Jira · OPS-42")).toBeVisible();
  });

  test("the run page closes the dialog once the ticket is decided", async ({
    page,
  }) => {
    await setupApiMocks(page);
    await overrideAllowed(page, false);
    let decided = false;
    const pending = buildApproval({});
    await page.route("**/api/runs/run-1", async (route) => {
      if (route.request().method() !== "GET") return route.fallback();
      await route.fulfill({
        status: 200,
        json: {
          run: createRunListItem({
            id: "run-1",
            name: "core-change-1",
            status: decided ? "SUCCESS" : "WAITING_APPROVAL",
          }),
          step_runs: [],
          events: [],
          artifacts: [],
          approvals: [decided ? { ...pending, status: "APPROVED" } : pending],
          events_truncated: false,
          latest_event_seq: null,
        },
      });
    });

    await page.goto("/runs/run-1");
    await page.getByRole("button", { name: "Review" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByText("Decided in")).toBeVisible();

    // Jira decides; the next run poll drops the approval and the dialog goes,
    // rather than staying open with Approve and Reject for nothing.
    decided = true;
    await expect(dialog).toBeHidden({ timeout: 15000 });
  });

  test("an admin overrides with a required reason", async ({ page }) => {
    await setupApiMocks(page);
    await overrideAllowed(page, true);
    const approval = buildApproval({});
    await serveApprovals(page, [approval]);
    let body: unknown = null;
    await page.route(/\/api\/approvals\/ext-1\/override$/, async (route) => {
      body = route.request().postDataJSON();
      await route.fulfill({
        status: 200,
        json: { ...approval, status: "APPROVED" },
      });
    });

    await page.goto("/approvals");
    await page.getByRole("button", { name: "Review" }).click();
    const dialog = page.getByRole("dialog");
    const approve = dialog.getByRole("button", { name: "Override: Approve" });
    await expect(approve).toBeDisabled();
    await expect(
      dialog.getByRole("button", { name: "Override: Reject" }),
    ).toBeDisabled();

    await dialog
      .getByLabel(/Reason for the override/)
      .fill("Jira is down; approved by phone");
    await approve.click();

    await expect
      .poll(() => body)
      .toMatchObject({
        decision: "approve",
        comment: "Jira is down; approved by phone",
      });
    await expect(dialog).toBeHidden();
  });

  test("an override of a decision node offers its options", async ({
    page,
  }) => {
    await setupApiMocks(page);
    await overrideAllowed(page, true);
    const approval = buildApproval({
      kind: "decision",
      options: [
        { id: "go", label: "Go" },
        { id: "stop", label: "Stop" },
      ],
    });
    await serveApprovals(page, [approval]);
    let body: unknown = null;
    await page.route(/\/api\/approvals\/ext-1\/override$/, async (route) => {
      body = route.request().postDataJSON();
      await route.fulfill({
        status: 200,
        json: { ...approval, status: "DECIDED" },
      });
    });

    await page.goto("/approvals");
    await page.getByRole("button", { name: "Decide" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByText(/Jira decides this decision;/)).toBeVisible();
    await expect(
      dialog.getByRole("button", { name: "Go", exact: true }),
    ).toHaveCount(0);
    await dialog
      .getByLabel(/Reason for the override/)
      .fill("Change board agreed");
    await dialog.getByRole("button", { name: "Override: Stop" }).click();

    await expect
      .poll(() => body)
      .toMatchObject({ decision: "choose", option: "stop" });
  });

  test("a refused decision shows the reason the API gives", async ({
    page,
  }) => {
    await setupApiMocks(page);
    await serveApprovals(page, [
      buildApproval({
        id: "person-1",
        source: "internal",
        external_provider: null,
      }),
    ]);
    await page.route(/\/api\/approvals\/person-1\/decision$/, (route) =>
      route.fulfill({
        status: 403,
        json: {
          detail:
            "Only members of the network-change group may decide this approval",
        },
      }),
    );

    await page.goto("/approvals");
    await page.getByRole("button", { name: "Review" }).click();
    const dialog = page.getByRole("dialog");
    await dialog.getByRole("button", { name: "Approve" }).click();

    await expect(dialog.getByRole("alert")).toHaveText(
      "Only members of the network-change group may decide this approval",
    );
  });
});
