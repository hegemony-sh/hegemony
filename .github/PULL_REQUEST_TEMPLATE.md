<!--
One problem per PR, with a Conventional Commit title such as `fix(api): handle stale run status`.
CI already checks the DCO sign-off, commit messages, the OpenAPI and UI type sync, licences and
REUSE headers, so this template asks only for what a reviewer cannot see from CI.
-->

## Summary

<!-- What was wrong or missing, what this changes, and why, in plain terms. Link the issue if there is one. -->

Closes #

## Verification

<!--
The commands you ran and what you saw, for example "`task test`: 9982 passed" or
"`task ui:verify`: green". Name anything you could not run and why.
"Tests pass" alone is not enough.
-->

## Definition of Done

<!-- Tick what applies and delete the rest. Details: CONTRIBUTING.md, "Definition of Done". -->

- [ ] API: route, schema, error shape and persistence.
- [ ] Worker: handler or activity, idempotency, retry policy.
- [ ] UI: wiring, loading/error/empty states, client and types.
- [ ] Tests: a test that fails without the change, for the happy path and the failure path it handles (none needed for a declarative change).
- [ ] Docs: config and env additions, migration notes, docs mapped in `docs/docs-map.yaml`.
- [ ] Observability: structured logs carry `run_id`, `step_id`, `device_id`.
- [ ] Audit: new or changed mutating routes emit an audit entry and are registered in `apps/api/audit_coverage.yaml`.

## UI evidence

<!--
For a visible change: before and after screenshots, and a short recording for motion or interaction.
Drag them into this box so GitHub hosts them. Otherwise one line: "No visible change: <why>".
-->

## Notes for review

<!--
Anything a reviewer must know that the diff does not show: a database migration, new config or env vars,
new dependencies (and any `.licenses-allowed.txt` change), auth or RBAC impact, secrets, deployment or
upgrade impact, follow-up work, and where to focus. Write "None" if there is nothing.
-->
