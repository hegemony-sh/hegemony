---
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

description: "Use when working on UI design system, shared components, page layouts, or creating new visual patterns."
applyTo: "apps/ui/src/components/**,apps/ui/src/pages/**"
# Claude Code reads paths (through .claude/rules/); Copilot reads applyTo. Keep both in step.
paths:
  - "apps/ui/src/components/**"
  - "apps/ui/src/pages/**"
---

# UI Design System Rules

Full spec: `docs/development/ui-design-system.md`

## Non-Negotiable Rules

1. **Tailwind v4 + shadcn/ui ONLY** — no bespoke CSS inside pages
2. **No page-level CSS files** — no `PageName.css`, no `<style>` tags
3. **Semantic color tokens only** — `bg-background`, `text-foreground`, `border-border` (never hardcoded colors)
4. **Compose shared primitives** — use `PageHeader`, `DataTable`, `RowActions`, `EmptyState`, `StatusBadge`, `ConfirmDialog` from `components/ui/`
5. **Update E2E when navigation changes** — run `task ui:e2e:smoke` to verify

## Before UI Changes

- Read `docs/development/ui-design-system.md`
- Search `apps/ui/src/components/ui/` for existing primitives
- Plan E2E impact

## After UI Changes

```bash
task ui:verify    # format + lint + typecheck + types-sync + build + Playwright smoke E2E
task ui:audit     # npm audit with the version-gated CI advisory policy
```

## New Primitives

- Place in `apps/ui/src/components/ui/` (shadcn) or `apps/ui/src/components/` (custom)
- Document in `docs/development/ui-design-system.md` with code examples
- Follow shadcn naming and prop patterns, export from `@/components/ui/*`
