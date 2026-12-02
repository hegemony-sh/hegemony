---
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

description: "Use when writing React UI code: pages, components, hooks, API client wrappers, or TypeScript types for the frontend."
applyTo: "apps/ui/**/*.ts,apps/ui/**/*.tsx"
# Claude Code reads paths (through .claude/rules/); Copilot reads applyTo. Keep both in step.
paths:
  - "apps/ui/**/*.ts"
  - "apps/ui/**/*.tsx"
---
- Use Tailwind v4 + shadcn/ui only. No inline `<style>` tags or page-level CSS files.
- Use semantic color tokens (`bg-background`, `text-foreground`, `border-border`) — never hardcode colors.
- Use the shared API client/helper (no new ad-hoc fetch wrappers).
- **API types**: All request/response types MUST come from `api/contract.ts` as `components['schemas']` re-exports — never define manual `interface` types for API shapes. Run `task api:regenerate` to add new schemas from the backend. Only mark an interface `@contract-manual` if it is truly UI-only (not in OpenAPI).
- For new data: implement loading/error/empty states.
- If API changes shapes, update types/client and all call sites in the same change.
- Prefer reusing existing components/hooks; search `src/components` and `src/hooks` first.
- Reuse shared primitives from `components/ui/` (`PageHeader`, `DataTable`, `RowActions`, `EmptyState`, `StatusBadge`, `ConfirmDialog`).
- When changing routes/navigation, update E2E tests in the same PR. Run `task ui:e2e:smoke` to verify.
- Full design system rules: see `ui-design-system.instructions.md` (loaded automatically for components/pages).
