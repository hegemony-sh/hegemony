// SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
// SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
//
// SPDX-License-Identifier: AGPL-3.0-or-later

import type { Page } from "@playwright/test";
import { test, expect } from "./fixtures/base";
import { setupApiMocks } from "./mocks/api";
import { mockData } from "./mocks/factories";
import type {
  FlowYamlApplyRequest,
  FlowYamlCheck,
  FlowYamlCheckRequest,
} from "../src/api/contract";

/**
 * Editing the flow as YAML in the flow editor's YAML tab: each pause in typing
 * is checked on the server, problems are underlined and listed, the marks show
 * the edits against the saved draft, and Apply saves the text as the draft.
 */

const DRAFT_YAML = `schema_version: 3
flows:
  - name: Pre-change checks
    definition:
      graph:
        nodes:
          - id: check
            name: Check BGP
            params:
              timeout_seconds: 300
          - id: start
            type: start
`;

/** What the check mock answers; the rest is filled with an empty, unchanged result. */
type CheckReply = Partial<FlowYamlCheck>;

interface Mocks {
  checks: string[];
  applies: FlowYamlApplyRequest[];
  /** Hold the next applies until the returned function is called. */
  holdApplies: () => () => void;
  /** Hold the versioning info (part of the page's reload) until the returned function is called. */
  holdVersioning: () => () => void;
  /** Make draft previews fail with a server error (the app retries once) until turned off. */
  failPreviews: (fail: boolean) => void;
  /** Hold the draft previews until the returned function is called. */
  holdPreviews: () => () => void;
  /**
   * Make the next check fail with a server error. With *containing*, the next
   * check of a YAML that includes it: under load a check can run on half-typed
   * text first, and must not use up the failure meant for the finished edit.
   */
  failNextCheck: (containing?: string) => void;
  /** Make the next apply find *newDraft* saved meanwhile, and refuse with 409. */
  conflictNextApply: (newDraft: string) => void;
}

async function openYamlTab(
  page: Page,
  replyToCheck: (yaml: string) => CheckReply = (yaml) => ({
    valid: true,
    changed: yaml !== DRAFT_YAML,
  }),
): Promise<Mocks> {
  let applyGate: Promise<void> = Promise.resolve();
  let previewGate: Promise<void> = Promise.resolve();
  let versioningGate: Promise<void> = Promise.resolve();
  let failNextCheck: string | null = null;
  let failPreviews = false;
  let conflictDraft: string | null = null;
  const mocks: Mocks = {
    holdVersioning: () => {
      let release = () => {};
      versioningGate = new Promise((resolve) => {
        release = resolve;
      });
      return release;
    },
    failPreviews: (fail) => {
      failPreviews = fail;
    },
    holdPreviews: () => {
      let release = () => {};
      previewGate = new Promise((resolve) => {
        release = resolve;
      });
      return release;
    },
    failNextCheck: (containing = "") => {
      failNextCheck = containing;
    },
    conflictNextApply: (newDraft) => {
      conflictDraft = newDraft;
    },
    checks: [],
    applies: [],
    holdApplies: () => {
      let release = () => {};
      applyGate = new Promise((resolve) => {
        release = resolve;
      });
      return release;
    },
  };
  let draft = DRAFT_YAML;
  await setupApiMocks(page);
  await page.route("**/api/flows/*/versioning-info", async (route) => {
    await versioningGate;
    await route.fulfill({
      status: 200,
      json: {
        committed_version: 3,
        draft_hash: `hash-${mocks.applies.length}`,
        committed_hash: "committed-hash",
        draft_updated_at: `2026-01-15T10:30:0${mocks.applies.length}Z`,
        is_dirty: mocks.applies.length > 0,
      },
    });
  });
  await page.route("**/api/flows/*/yaml-preview*", async (route) => {
    const version = new URL(route.request().url()).searchParams.get("version");
    if (version !== "3") {
      await previewGate;
      if (failPreviews) {
        await route.fulfill({
          status: 500,
          json: { detail: "Preview service down" },
        });
        return;
      }
    }
    await route.fulfill({
      status: 200,
      contentType: "application/x-yaml",
      body: version === "3" ? DRAFT_YAML : draft,
    });
  });
  await page.route("**/api/flows/*/yaml/check", async (route) => {
    const { yaml } = route.request().postDataJSON() as FlowYamlCheckRequest;
    mocks.checks.push(yaml);
    if (failNextCheck != null && yaml.includes(failNextCheck)) {
      failNextCheck = null;
      await route.fulfill({
        status: 500,
        json: { detail: "Check service down" },
      });
      return;
    }
    const reply = replyToCheck(yaml);
    await route.fulfill({
      status: 200,
      json: { errors: [], warnings: [], changed: false, ...reply },
    });
  });
  await page.route("**/api/flows/*/yaml", async (route) => {
    const body = route.request().postDataJSON() as FlowYamlApplyRequest;
    await applyGate;
    if (conflictDraft != null) {
      draft = conflictDraft;
      conflictDraft = null;
      await route.fulfill({
        status: 409,
        json: { detail: "The draft has changed" },
      });
      return;
    }
    mocks.applies.push(body);
    draft = body.yaml;
    await route.fulfill({ status: 200, json: mockData.flows.preChangeChecks });
  });

  await page.goto(`/flows/${mockData.flows.preChangeChecks.id}/edit`);
  await page.getByRole("tab", { name: "YAML" }).click();
  await expect(page.locator(".cm-content")).toContainText(
    "timeout_seconds: 300",
  );
  return mocks;
}

/** Replace the end of the line holding *text* with *replacement*. */
async function editLine(page: Page, text: string, replacement: string) {
  await page.locator(".cm-line", { hasText: text }).click();
  await page.keyboard.press("End");
  for (let i = 0; i < text.length; i += 1)
    await page.keyboard.press("Backspace");
  await page.keyboard.type(replacement);
}

test.describe("Flow editor YAML tab: editing", () => {
  test("checks an edit, marks it against the saved draft, and applies it", async ({
    page,
  }) => {
    const mocks = await openYamlTab(page);

    await page.getByRole("button", { name: "Edit YAML" }).click();
    await expect(page.getByText("Editing", { exact: true })).toBeVisible();
    await editLine(page, "timeout_seconds: 300", "timeout_seconds: 900");

    await expect(page.getByTestId("yaml-check-status")).toHaveText("Valid");
    await expect(page.getByTestId("yaml-change-summary")).toHaveText(
      "1 edit to the saved draft+1−1",
    );
    await expect(page.locator(".cm-deletedChunk")).toContainText(
      "timeout_seconds: 300",
    );
    // Typing is checked after a pause, not once per keystroke.
    expect(mocks.checks.length).toBeLessThan(5);

    await page.getByRole("button", { name: "Apply to draft" }).click();

    await expect(page.getByText("YAML saved as the draft")).toBeVisible();
    expect(mocks.applies).toHaveLength(1);
    expect(mocks.applies[0].base_yaml).toBe(DRAFT_YAML);
    expect(mocks.applies[0].yaml).toContain("timeout_seconds: 900");
    await expect(page.getByText("Editing", { exact: true })).toHaveCount(0);
    await expect(page.locator(".cm-content")).toContainText(
      "timeout_seconds: 900",
    );
    await expect(page.getByText("Draft · not committed")).toBeVisible();
  });

  test("underlines and lists problems, and will not apply them", async ({
    page,
  }) => {
    await openYamlTab(page, (yaml) =>
      yaml.includes("timeout_seconds: soon")
        ? {
            valid: false,
            errors: [
              {
                message:
                  "graph.nodes.0.params.timeout_seconds: Input should be a valid integer",
                line: 10,
                column: 15,
                blocks_commit: false,
              },
              { message: "Something without a place", blocks_commit: false },
            ],
          }
        : {
            valid: true,
            changed: yaml !== DRAFT_YAML,
            warnings: [
              {
                message: "No reachable terminal node from start",
                line: 4,
                blocks_commit: true,
              },
            ],
          },
    );

    await page.getByRole("button", { name: "Edit YAML" }).click();
    await editLine(page, "timeout_seconds: 300", "timeout_seconds: soon");

    await expect(page.getByTestId("yaml-check-status")).toHaveText(
      "2 problems",
    );
    // Underlined on its line (syntax colouring may split the underline).
    await expect(
      page
        .locator(".cm-line", { hasText: "timeout_seconds: soon" })
        .locator(".cm-lintRange-error"),
    ).not.toHaveCount(0);
    await expect(
      page
        .locator(".cm-line", { hasText: "name: Check BGP" })
        .locator(".cm-lintRange-error"),
    ).toHaveCount(0);
    const problems = page.getByTestId("yaml-issues");
    await expect(problems).toContainText("Input should be a valid integer");
    await expect(problems).toContainText("line 10");
    await expect(problems).toContainText("Something without a place");
    await expect(
      page.getByRole("button", { name: "Apply to draft" }),
    ).toBeDisabled();

    await editLine(page, "timeout_seconds: soon", "timeout_seconds: 600");
    await expect(page.getByTestId("yaml-check-status")).toHaveText(
      "Valid· 1 warning",
    );
    await expect(problems).toContainText("(saves, but blocks a commit)");
    await expect(page.locator(".cm-lintRange-error")).toHaveCount(0);
    await expect(
      page.getByRole("button", { name: "Apply to draft" }),
    ).toBeEnabled();
  });

  test("asks before discarding edits", async ({ page }) => {
    const mocks = await openYamlTab(page);

    await page.getByRole("button", { name: "Edit YAML" }).click();
    await editLine(page, "name: Check BGP", "name: Check OSPF");
    await page.getByRole("button", { name: "Discard" }).click();
    await page.getByRole("button", { name: "Keep editing" }).click();
    await expect(page.locator(".cm-content")).toContainText("Check OSPF");

    await page.getByRole("button", { name: "Discard" }).click();
    await page.getByRole("button", { name: "Discard edits" }).click();

    await expect(page.locator(".cm-content")).toContainText("Check BGP");
    await expect(page.getByRole("button", { name: "Edit YAML" })).toBeVisible();
    expect(mocks.applies).toHaveLength(0);
  });

  test("cannot start while other tabs have unsaved changes", async ({
    page,
  }) => {
    await openYamlTab(page);
    await expect(page.getByRole("button", { name: "Edit YAML" })).toBeEnabled();

    await page.getByRole("button", { name: "Edit flow name" }).click();
    await page
      .getByRole("textbox", { name: "Flow name" })
      .fill("Renamed checks");
    await page.getByRole("button", { name: "Save name" }).click();

    await expect(
      page.getByRole("button", { name: "Edit YAML" }),
    ).toBeDisabled();
    await expect(
      page.getByTitle(
        "Save or discard your unsaved changes in the other tabs first.",
      ),
    ).toBeVisible();
  });

  test("reuses a checked result when an edit is typed and undone quickly", async ({
    page,
  }) => {
    await openYamlTab(page);

    await page.getByRole("button", { name: "Edit YAML" }).click();
    await editLine(page, "timeout_seconds: 300", "timeout_seconds: 900");
    await expect(page.getByTestId("yaml-check-status")).toHaveText("Valid");

    // Within the pause before a check: back to the text already checked.
    await page.keyboard.type("0");
    await page.keyboard.press("Backspace");

    await expect(page.getByTestId("yaml-check-status")).toHaveText("Valid");
    await expect(
      page.getByRole("button", { name: "Apply to draft" }),
    ).toBeEnabled();
  });

  test("keeps the editor read-only while applying", async ({ page }) => {
    const mocks = await openYamlTab(page);

    await page.getByRole("button", { name: "Edit YAML" }).click();
    await editLine(page, "timeout_seconds: 300", "timeout_seconds: 900");
    await expect(page.getByTestId("yaml-check-status")).toHaveText("Valid");

    const release = mocks.holdApplies();
    await page.getByRole("button", { name: "Apply to draft" }).click();
    await page.locator(".cm-line", { hasText: "timeout_seconds: 900" }).click();
    await page.keyboard.type("123");
    await expect(page.locator(".cm-content")).not.toContainText("123");

    release();
    await expect(page.getByText("YAML saved as the draft")).toBeVisible();
    expect(mocks.applies[0].yaml).toContain("timeout_seconds: 900");
  });

  test("offers a retry when the check itself fails", async ({ page }) => {
    const mocks = await openYamlTab(page);

    await page.getByRole("button", { name: "Edit YAML" }).click();
    mocks.failNextCheck("timeout_seconds: 900");
    await editLine(page, "timeout_seconds: 300", "timeout_seconds: 900");
    await expect(page.getByTestId("yaml-check-status")).toContainText(
      "Check service down",
    );
    await expect(
      page.getByRole("button", { name: "Apply to draft" }),
    ).toBeDisabled();

    await page.getByRole("button", { name: "Retry" }).click();

    await expect(page.getByTestId("yaml-check-status")).toHaveText("Valid");
    await expect(
      page.getByRole("button", { name: "Apply to draft" }),
    ).toBeEnabled();
  });

  test("after a conflict, shows the newer draft and asks before starting over", async ({
    page,
  }) => {
    const mocks = await openYamlTab(page);
    const newer = DRAFT_YAML.replace("name: Check BGP", "name: Check IS-IS");

    await page.getByRole("button", { name: "Edit YAML" }).click();
    await editLine(page, "timeout_seconds: 300", "timeout_seconds: 900");
    await expect(page.getByTestId("yaml-check-status")).toHaveText("Valid");
    mocks.conflictNextApply(newer);
    await page.getByRole("button", { name: "Apply to draft" }).click();

    await expect(page.getByText("The draft was saved elsewhere")).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Apply to draft" }),
    ).toBeDisabled();
    await page.getByRole("button", { name: "Start over" }).click();
    await page.getByRole("button", { name: "Keep my edits" }).click();
    await expect(page.locator(".cm-content")).toContainText(
      "timeout_seconds: 900",
    );

    await page.getByRole("button", { name: "Start over" }).click();
    await page
      .getByRole("button", { name: "Discard edits and start over" })
      .click();
    await expect(page.locator(".cm-content")).toContainText("Check IS-IS");
    await expect(page.locator(".cm-content")).toContainText(
      "timeout_seconds: 300",
    );
  });

  test("shows the earlier result again after undoing an edit whose check failed", async ({
    page,
  }) => {
    const mocks = await openYamlTab(page);

    await page.getByRole("button", { name: "Edit YAML" }).click();
    await editLine(page, "timeout_seconds: 300", "timeout_seconds: 900");
    await expect(page.getByTestId("yaml-check-status")).toHaveText("Valid");

    mocks.failNextCheck();
    await page.keyboard.type("0");
    await expect(page.getByTestId("yaml-check-status")).toContainText(
      "Check service down",
    );
    await page.keyboard.press("Backspace");

    await expect(page.getByTestId("yaml-check-status")).toHaveText("Valid");
    await expect(
      page.getByRole("button", { name: "Apply to draft" }),
    ).toBeEnabled();
  });

  test("cannot start editing again until the newer draft has loaded", async ({
    page,
  }) => {
    const mocks = await openYamlTab(page);
    const newer = DRAFT_YAML.replace("name: Check BGP", "name: Check IS-IS");

    await page.getByRole("button", { name: "Edit YAML" }).click();
    await editLine(page, "timeout_seconds: 300", "timeout_seconds: 900");
    await expect(page.getByTestId("yaml-check-status")).toHaveText("Valid");
    mocks.conflictNextApply(newer);
    const release = mocks.holdPreviews();
    await page.getByRole("button", { name: "Apply to draft" }).click();
    await expect(
      page.getByText("The draft changed since you started editing"),
    ).toBeVisible();

    await page.getByRole("button", { name: "Discard" }).click();
    await page.getByRole("button", { name: "Discard edits" }).click();
    await expect(
      page.getByRole("button", { name: "Edit YAML" }),
    ).toBeDisabled();

    release();
    await expect(page.locator(".cm-content")).toContainText("Check IS-IS");
    await page.getByRole("button", { name: "Edit YAML" }).click();
    await expect(page.locator(".cm-content")).toContainText("Check IS-IS");
  });

  test("asks before leaving the editor with unapplied YAML edits", async ({
    page,
  }) => {
    await openYamlTab(page);

    await page.getByRole("button", { name: "Edit YAML" }).click();
    await editLine(page, "name: Check BGP", "name: Check OSPF");
    await page.getByRole("button", { name: "Cancel edit" }).click();

    await expect(page.getByText("Discard unsaved changes?")).toBeVisible();
  });

  test("keeps the edits on screen when loading the newer draft fails", async ({
    page,
  }) => {
    const mocks = await openYamlTab(page);

    await page.getByRole("button", { name: "Edit YAML" }).click();
    await editLine(page, "timeout_seconds: 300", "timeout_seconds: 900");
    await expect(page.getByTestId("yaml-check-status")).toHaveText("Valid");
    mocks.conflictNextApply(
      DRAFT_YAML.replace("name: Check BGP", "name: Check IS-IS"),
    );
    mocks.failPreviews(true);
    await page.getByRole("button", { name: "Apply to draft" }).click();

    await expect(
      page.getByText("Could not load the latest draft"),
    ).toBeVisible();
    await expect(page.locator(".cm-content")).toContainText(
      "timeout_seconds: 900",
    );
    mocks.failPreviews(false);

    await page.getByRole("button", { name: "Retry", exact: true }).click();
    await expect(page.getByText("The draft was saved elsewhere")).toBeVisible();
    await expect(page.locator(".cm-content")).toContainText(
      "timeout_seconds: 900",
    );
  });

  test("cannot restart from the older draft while the newer one fails to load", async ({
    page,
  }) => {
    const mocks = await openYamlTab(page);

    await page.getByRole("button", { name: "Edit YAML" }).click();
    await editLine(page, "timeout_seconds: 300", "timeout_seconds: 900");
    await expect(page.getByTestId("yaml-check-status")).toHaveText("Valid");
    mocks.conflictNextApply(
      DRAFT_YAML.replace("name: Check BGP", "name: Check IS-IS"),
    );
    mocks.failPreviews(true);
    await page.getByRole("button", { name: "Apply to draft" }).click();
    await expect(
      page.getByText("Could not load the latest draft"),
    ).toBeVisible();

    await page.getByRole("button", { name: "Discard" }).click();
    await page.getByRole("button", { name: "Discard edits" }).click();
    await expect(
      page.getByRole("button", { name: "Edit YAML" }),
    ).toBeDisabled();

    mocks.failPreviews(false);
    await page.getByRole("button", { name: "Retry", exact: true }).click();
    await expect(page.getByRole("button", { name: "Edit YAML" })).toBeEnabled();
    await page.getByRole("button", { name: "Edit YAML" }).click();
    await expect(page.locator(".cm-content")).toContainText("Check IS-IS");
  });

  test("shows the applied text and holds the other tabs until the reload is done", async ({
    page,
  }) => {
    const mocks = await openYamlTab(page);

    await page.getByRole("button", { name: "Edit YAML" }).click();
    await editLine(page, "timeout_seconds: 300", "timeout_seconds: 900");
    await expect(page.getByTestId("yaml-check-status")).toHaveText("Valid");
    const releaseApply = mocks.holdApplies();
    await page.getByRole("button", { name: "Apply to draft" }).click();

    // While saving, the other tabs stay out of reach.
    await page.getByRole("tab", { name: "Graph" }).click();
    await expect(page.getByRole("tab", { name: "YAML" })).toHaveAttribute(
      "aria-selected",
      "true",
    );

    const releasePreview = mocks.holdPreviews();
    const releaseReload = mocks.holdVersioning();
    releaseApply();
    await expect(page.getByText("YAML saved as the draft")).toBeVisible();
    // The page is still reloading: the other tabs stay out of reach.
    await page.getByRole("tab", { name: "Graph" }).click();
    await expect(page.getByRole("tab", { name: "YAML" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    releaseReload();
    // The reload is still waiting: the applied text stays, not the old draft.
    await expect(page.locator(".cm-content")).toContainText(
      "timeout_seconds: 900",
    );
    await expect(
      page.getByRole("button", { name: "Edit YAML" }),
    ).toBeDisabled();

    releasePreview();
    await expect(page.getByRole("button", { name: "Edit YAML" })).toBeEnabled();
    await expect(page.locator(".cm-content")).toContainText(
      "timeout_seconds: 900",
    );
    await page.getByRole("tab", { name: "Graph" }).click();
    await expect(page.getByRole("tab", { name: "Graph" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });

  test("a canvas save sends the draft revision it loaded and reports a conflict", async ({
    page,
  }) => {
    await openYamlTab(page);
    const saves: string[] = [];
    await page.route(/\/api\/flows\/[^/]+(\?.*)?$/, async (route) => {
      if (route.request().method() !== "PUT") {
        await route.fallback();
        return;
      }
      saves.push(route.request().url());
      await route.fulfill({
        status: 409,
        json: {
          detail:
            "The draft was changed since you loaded it (in the YAML tab).",
        },
      });
    });

    await renameFlowFromHeader(page, "Renamed checks");
    const saveDraft = page.getByRole("button", { name: "Save Draft" });
    await saveDraft.click();

    await expect(
      page.getByText(/The draft was changed since you loaded it/).first(),
    ).toBeVisible();
    expect(saves).toHaveLength(1);
    expect(new URL(saves[0]).searchParams.get("base_draft_revision")).toBe(
      mockData.flows.preChangeChecks.draft_revision,
    );
    // The edit is still unsaved.
    await expect(saveDraft).toBeEnabled();
  });

  test("after a save, keeps the revision of the draft it saved, not a later one", async ({
    page,
  }) => {
    await openYamlTab(page);
    const saved = {
      ...mockData.flows.preChangeChecks,
      draft_revision: "rev-saved",
    };
    // Another session's later draft: any GET after the save returns it.
    const later = {
      ...mockData.flows.preChangeChecks,
      name: "Changed elsewhere",
      draft_revision: "rev-later",
    };
    const saves: string[] = [];
    await page.route(/\/api\/flows\/[^/]+(\?.*)?$/, async (route) => {
      const method = route.request().method();
      if (method === "PUT") {
        saves.push(route.request().url());
        await route.fulfill({ status: 200, json: saved });
        return;
      }
      if (method === "GET" && saves.length > 0) {
        await route.fulfill({ status: 200, json: later });
        return;
      }
      await route.fallback();
    });

    const saveDraft = page.getByRole("button", { name: "Save Draft" });
    await renameFlowFromHeader(page, "First rename");
    await saveDraft.click();
    await expect.poll(() => saves.length).toBe(1);
    await expect(saveDraft).toBeDisabled();

    await renameFlowFromHeader(page, "Second rename");
    await saveDraft.click();
    await expect.poll(() => saves.length).toBe(2);
    // The second save is based on the draft this editor saved, so the server
    // can refuse it if another session saved in between.
    expect(new URL(saves[1]).searchParams.get("base_draft_revision")).toBe(
      "rev-saved",
    );
  });

  test("refuses a canvas save when the loaded flow has no draft revision", async ({
    page,
  }) => {
    await setupApiMocks(page);
    const { draft_revision: _omitted, ...withoutRevision } =
      mockData.flows.preChangeChecks;
    const saves: string[] = [];
    await page.route(/\/api\/flows\/[^/]+(\?.*)?$/, async (route) => {
      if (route.request().method() === "PUT") {
        saves.push(route.request().url());
        await route.fulfill({
          status: 200,
          json: mockData.flows.preChangeChecks,
        });
        return;
      }
      if (route.request().method() === "GET") {
        await route.fulfill({ status: 200, json: withoutRevision });
        return;
      }
      await route.fallback();
    });
    await page.goto(`/flows/${mockData.flows.preChangeChecks.id}/edit`);

    await renameFlowFromHeader(page, "Renamed checks");
    const saveDraft = page.getByRole("button", { name: "Save Draft" });
    await saveDraft.click();

    await expect(
      page.getByText(/The flow did not finish loading/).first(),
    ).toBeVisible();
    expect(saves).toHaveLength(0);
    await expect(saveDraft).toBeEnabled();
  });

  test("committing from the toolbar does not drop unapplied YAML edits", async ({
    page,
  }) => {
    await openYamlTab(page);
    await page.route("**/api/flows/*/commit", (route) =>
      route.fulfill({
        status: 200,
        json: {
          version: 4,
          message: "v4",
          committed_at: "2026-01-15T11:00:00Z",
          warnings: [],
          git_push: null,
        },
      }),
    );
    await page.route(/\/api\/flows\/[^/]+(\?.*)?$/, async (route) => {
      if (route.request().method() !== "PUT") {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        json: mockData.flows.preChangeChecks,
      });
    });

    await page.getByRole("button", { name: "Edit YAML" }).click();
    await editLine(page, "name: Check BGP", "name: Check OSPF");
    // A canvas change, so the toolbar can commit.
    await renameFlowFromHeader(page, "Renamed checks");
    await page.getByRole("button", { name: "Commit", exact: true }).click();
    await page.getByRole("button", { name: /^Commit v\d+$/ }).click();

    // The commit leaves for the flow page, but the YAML edits were not saved.
    await expect(page.getByText("Discard unsaved changes?")).toBeVisible();
    await page.getByRole("button", { name: "Stay on page" }).click();
    await expect(page.locator(".cm-content")).toContainText("Check OSPF");
  });

  test("a refused commit lists the reasons the API gives", async ({ page }) => {
    await openYamlTab(page);
    await page.route("**/api/flows/*/commit", (route) =>
      route.fulfill({
        status: 400,
        json: {
          detail: {
            message:
              "Flow has control-flow errors that must be fixed before committing",
            errors: [
              "Node 'gate': external.config.option_statuses names options the decision does not have: cancel (it has later, now)",
            ],
          },
        },
      }),
    );
    await page.route(/\/api\/flows\/[^/]+(\?.*)?$/, async (route) => {
      if (route.request().method() !== "PUT") {
        await route.fallback();
        return;
      }
      await route.fulfill({
        status: 200,
        json: mockData.flows.preChangeChecks,
      });
    });

    await renameFlowFromHeader(page, "Renamed checks");
    await page.getByRole("button", { name: "Commit", exact: true }).click();
    await page.getByRole("button", { name: /^Commit v\d+$/ }).click();

    await expect(
      page
        .getByText(
          /options the decision does not have: cancel \(it has later, now\)/,
        )
        .first(),
    ).toBeVisible();
  });
});

async function renameFlowFromHeader(page: Page, name: string) {
  await page.getByRole("button", { name: "Edit flow name" }).click();
  await page.getByRole("textbox", { name: "Flow name" }).fill(name);
  await page.getByRole("button", { name: "Save name" }).click();
}
