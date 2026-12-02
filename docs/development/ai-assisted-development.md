<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# AI-Assisted Development

Hegemony is developed with AI coding agents in the loop, and this document
explains exactly what that means — because "AI was involved" can describe
anything from disciplined engineering to unreviewed code dumped into a
repository, and the difference is the process, not the tool.

## The position

Code quality in this project is enforced by **deterministic, provenance-blind
gates**, not by trusting any author. A patch written by a human and a patch
drafted by an agent travel through the identical pipeline, and neither merges
unless every gate passes. AI assistance changes how fast a change is drafted;
it changes nothing about what is required for that change to land.

What AI agents are used for here: drafting implementations against a written
spec, extending test suites, keeping documentation in sync, and mechanical
refactors. What they are not: an excuse to skip review, a reason to accept
code nobody understands, or an author of architectural decisions. Design
decisions are made by maintainers and settled before significant implementation starts.

## How the agents are constrained

The repository configures its AI tooling explicitly, in version control,
where you can audit it:

- **[AGENTS.md](../../AGENTS.md)** — the contract every agent session works
  under, whichever tool runs it (Copilot and Codex read it directly, Claude
  Code through [CLAUDE.md](../../CLAUDE.md)): search for existing code before
  writing new code, prefer reuse over parallel implementations, ship the full
  slice (API + worker + UI + tests + docs), and end with concrete
  verification steps.
- **[.github/instructions/](../../.github/instructions/)** — scoped
  conventions per area (backend, worker, UI, deploy, flow patterns), so
  generated code follows the same architecture the existing code does.
  Copilot loads them by `applyTo`, Claude Code by `paths` through the links
  in `.claude/rules/`.
- **[.github/hooks/](../../.github/hooks/)** — runtime guardrails for agent
  sessions, wired for Copilot by the JSON files beside them and for Claude
  Code by [.claude/settings.json](../../.claude/settings.json): dangerous
  shell commands are blocked before execution, edits to sensitive files
  (credentials, core settings, existing migrations, the hooks themselves)
  require explicit human confirmation, and each edited file is formatted
  on write.

## The enforced gates and assurance checks

These checks are provenance-blind; where they run depends on the gate:

| Gate | Enforced by |
| --- | --- |
| Lint, formatting, strict type checking (`ruff`, `ty`) | pre-commit + CI |
| Dead-code detection (`vulture`, curated whitelist) | pre-commit + CI |
| Test suite with coverage floor (`pytest`; the floor is `fail_under` in `pyproject.toml`) | CI |
| Every API route must be covered by the centralized RBAC registry (`RBACMiddleware` + `apps/api/auth/routes.yaml`, grouped into actions in `apps/api/auth/actions.yaml`) | pre-commit + CI |
| Every mutating API route must carry an audit decision in `apps/api/audit_coverage.yaml` (audited, or exempt with a reason; the known-gaps list is ratcheted and currently empty), and every audited route must statically reach an audit emitter | pre-commit + CI |
| Committed OpenAPI schema must match the code, byte for byte | CI |
| Generated UI API types must match the schema | CI |
| UI lint, typecheck, build, Playwright end-to-end suites | CI |
| Secrets scanning (`gitleaks`) | pre-commit + CI on every pull request |
| GitHub Actions policy checks (`zizmor`) | pre-commit + CI on every pull request |
| Security rules (`semgrep`) | CI on every pull request |
| Python security scan (`bandit`) | CI on every pull request |
| Known vulnerabilities in Python dependencies (`pip-audit`) | CI on every pull request, and weekly |
| License policy and REUSE/SPDX compliance | pre-commit + CI |
| Conventional Commit messages | pre-commit + CI |
| DCO sign-off on every commit, by the person who submits it; an agent never signs off for itself ([CONTRIBUTING.md](../../CONTRIBUTING.md#licensing-and-dco)) | DCO GitHub App |
| Human review of every pull request | branch protection |

The OpenAPI byte-sync check deserves a highlight: it makes "the docs say one
thing, the code does another" — the classic failure mode of generated code —
a CI failure rather than a discovery some user makes later.

## What this means for the code you're reading

Some practical consequences of this setup, verifiable in the tree:

- Behavior is specified first and implemented
  second; the docs then describe the system as built, and the pull request
  that changed it records why.
- Tests assert behavior (handler results, ticket lifecycles, sanitization
  invariants), not just status codes — and failure paths are tested
  alongside happy paths.
- There is one way to do each thing: one settings system, one HTTP client
  pattern, one handler registry. The reuse-before-create rule exists
  precisely because unconstrained generation tends to produce parallel
  near-duplicates.
- Accepted trade-offs are written down where they live (e.g., the in-memory
  BFF ticket store's single-instance limitation) and consolidated in the
  [Production Hardening Guide](../deployment/production-hardening.md),
  instead of being silently generated around.

## What this means for contributors

You are welcome to use AI tools for your contributions — the maintainers do.
Two expectations come with that:

1. **You own your patch.** Submit code you have read, understood, and can
   defend in review. "The tool wrote it" is not an answer to a review
   question.
2. **The same Definition of Done applies.** Tests, docs, migrations, and
   verification steps as described in
   [CONTRIBUTING.md](../../CONTRIBUTING.md) — regardless of how the first
   draft came to be.

If you find a place where the codebase doesn't live up to the standards this
document claims, that's a bug in the process. Please open an issue.
