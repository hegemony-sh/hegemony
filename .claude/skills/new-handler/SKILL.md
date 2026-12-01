---
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

name: new-handler
description: "Add or change a flow step handler or probe. Handlers live in the hegemony-step-plugins repo, not here; this covers that repo's steps and then the pin, catalog and docs updates in this one. Use whenever a task asks for a new step type, handler or check."
argument-hint: "Describe the handler (handler_id, what it does, target kind)"
---
Add a new step handler.

## Read this first: handlers are not in this repository

Step handlers ship as out-of-tree wheels in the **`hegemony-step-plugins`**
repo, one claimed namespace prefix per wheel, registered through the
`hegemony.step_handlers` entry-point group. That migration is complete —
`monitor.*` included. The worker's in-tree `@register_handler` decorator still
exists (`apps/worker/handler_registry.py`) but has **no production callers**;
do not add one.

So the answer to "add a handler" is almost always: work in
`hegemony-step-plugins`, following its `CONVENTIONS.md`. This repository is the
*host*: it consumes the wheel, pins it in `.github/plugin-pins.json`, and
serves its schema to the flow editor.

## Steps in the plugin repo

1. Check for duplicates across the installed set — the authoritative list of
   handler ids is the committed catalog:

   ```bash
   python3 -c "import json;print([i['handler_id'] for i in json.load(open('apps/ui/e2e/fixtures/step-handler-types.json'))['items']])"
   ```

2. Pick the wheel whose claimed namespace fits, or create one per that repo's
   `CONVENTIONS.md`. The namespace prefix is enforced against the entry-point
   name at registration.
3. Implement against the SDK contract (`hegemony_step_sdk`), not host modules:

   ```python
   from hegemony_step_sdk import BaseHandler, HandlerContext, HandlerResult

   class MyHandler(BaseHandler):
       handler_id = "namespace.action"
       supported_kinds = ("CHECK",)
       display_name = "Human-readable name"
       description = "One line; this is what the editor and the docs show."
       config_model = MyConfig            # pydantic model -> editor form + docs

       async def execute(self, ctx: HandlerContext) -> HandlerResult:
           ...
           return HandlerResult(success=True, summary="...", evidence=[...])
   ```

4. Give **every** `config_model` field a `title` and `description`: those
   strings are the only documentation the flow editor and
   `docs/reference/step-handlers.md` will ever show for your handler.
5. Add at least one happy-path and one failure-path test in that repo.

## Then, in this repository

1. Bump the pin in `.github/plugin-pins.json` — its `ref` (the release tag,
   or a branch or SHA while integrating between releases) and the `commit` that ref
   resolves to. `task release:manifest:check` verifies the pin against the
   sibling checkout and the `pyproject.toml` version floors; see
   `docs/development/release-process.md`. `task release:pins:bump` does the
   whole bump (pin, version floors, `uv.lock` from PyPI) in one command. If the
   demo should ship the new version, also bump `HEGEMONY_PLUGIN_WHEELS` in
   `hegemony-demo/platform.env`.
   <!-- claims-ignore: HEGEMONY_PLUGIN_WHEELS A variable of the hegemony-demo repository, not of this one. -->
2. Refresh the catalog and the generated page together:

   ```bash
   task docs:fixtures:refresh
   ```

   This requires the environment to hold the locked releases
   (`uv sync --frozen --all-extras`, not `task plugins:link`); CI enforces the
   result either way (`task docs:verify-fixtures`).
3. Commit the regenerated `apps/ui/e2e/fixtures/step-handler-types.json` and
   `docs/reference/step-handlers.md`.

## Requirements

- Handlers must be idempotent (safe to retry).
- Never log secrets; resolve them through `ctx.services`.
- Use the SDK's target resolution rather than reading devices directly.
- Workers must not write to the database — use API internal endpoints.
