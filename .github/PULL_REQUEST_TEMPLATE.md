## Summary

<!-- What changed and why? Keep this concise and link the issue when possible. -->

Closes #

## Type of change

- [ ] `feat` — new feature
- [ ] `fix` — bug fix
- [ ] `docs` — documentation only
- [ ] `test` — tests only
- [ ] `refactor` — no behavior change
- [ ] `ci` / `build` / `deploy` — automation, packaging, or deployment
- [ ] `chore` — maintenance

## Contributor requirements

- [ ] I have read [CONTRIBUTING.md](../CONTRIBUTING.md).
- [ ] I agree to follow the [Code of Conduct](../CODE_OF_CONDUCT.md).
- [ ] Every commit is signed off under the [DCO](../CONTRIBUTING.md#licensing-and-dco) (`git commit -s`); the DCO app will check this PR.
- [ ] My PR title and commits follow Conventional Commits, for example `fix(api): handle stale run status`.

## Definition of Done

Check all that apply and mark non-applicable items as N/A in the notes below.

- [ ] API: route, schema, error shape, and persistence are implemented/updated.
- [ ] Worker: handler/activity, idempotency, and retry policy are implemented/updated.
- [ ] UI: page/component wiring, loading/error/empty states, and client/types are updated.
- [ ] Tests: at least one happy-path and one failure-path test are included.
- [ ] Docs: environment/config additions and migration notes are documented.
- [ ] Observability: structured logs include `run_id`, `step_id`, and `device_id` where applicable.
- [ ] Audit: every new or changed mutating route or state-changing service emits an audit entry (when, who, object, action, details, diff) and is registered in `apps/api/audit_coverage.yaml`; `task test:audit` passes.

## Validation

<!-- List the commands you ran and their results. -->

- [ ] `task py:all`
- [ ] `task py:typecheck:strict`
- [ ] `task test`
- [ ] `task test:audit`
- [ ] `task ui:verify`
- [ ] `task ui:audit`
- [ ] `task precommit`
- [ ] Other / not applicable:

## API, database, and generated artifacts

- [ ] No API contract changes.
- [ ] API contract changed; I ran `task api:regenerate` and committed `apps/api/openapi.json` plus `apps/ui/src/api/generated/`.
- [ ] No database migration needed.
- [ ] Database migration included and reviewed against `docs/development/migrations.md`.
- [ ] No new dependencies.
- [ ] Dependencies changed; license checks pass and `.licenses-allowed.txt` was updated if needed.

## UI evidence

<!-- Required for visible UI changes. Add screenshots, short recordings, or a note explaining why not applicable. -->

## Security and operations notes

<!-- Mention secrets, auth/RBAC, config/env vars, migration impact, deployment impact, or follow-up work. -->

## Reviewer notes

<!-- Anything reviewers should focus on? -->
