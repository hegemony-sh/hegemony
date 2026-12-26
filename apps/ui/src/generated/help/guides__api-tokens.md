<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/guides/api-tokens.md (transformed for the in-app Help drawer).
-->

# API Tokens

Personal Access Tokens (PATs) authenticate scripts, API clients, and the
bundled Swagger UI's **Authorize** dialog - anything non-interactive.
People should keep signing in through SSO; tokens exist so automation does
not have to.

Issuing and revoking tokens is **admin-only**, under **Settings → API
Tokens**.

## Create a token

1. Click to create a token and give it a name.
2. Choose what it is for: the organization it acts in and its scopes. The
   token always acts as you - tokens cannot be minted for other users.
   A scope is a role name (`admin`, `editor`, `operator`, `approver`,
   `auditor`, `viewer`) and includes the roles below it, as the membership
   role of that name does: an `editor` token can change flows, an
   `operator` token can only start and control runs.
   A platform admin can also choose **Platform (all organizations)**. With
   `auditor` as its only scope, such a token is a *platform auditor token*:
   it reads and exports the audit log of every organization and can do
   nothing else in an organization. Use it for a SIEM (Security Information
   and Event Management system) that pulls the log; see
   [Exporting the log](../features/audit-log.md#exporting-the-log).
3. Optionally set an expiry in days. When the server enforces a maximum
   token lifetime (`HEGEMONY_PAT_MAX_LIFETIME_DAYS`), leaving the expiry
   unset applies that maximum, and a longer expiry is rejected; only when
   no maximum is configured does an unset expiry mean the token never
   expires.
4. **Copy the token immediately.** The plaintext - recognizable by its
   `hgm_pat_` prefix - is shown exactly once. Hegemony stores only a hash;
   the list identifies tokens by their name and a short non-secret prefix.

Use the token as a bearer credential:

```text
Authorization: Bearer hgm_pat_...
```

## Revoke a token

Open the token in the list and revoke it. Revocation takes effect on the
next request; create a new token instead of trying to recover a lost
plaintext.

A token keeps working after its owner leaves or loses a role, so revoke
their tokens when someone is offboarded: `DELETE /api-tokens/by-user/{username}`
revokes every active token that user owns. This matters most for a platform
auditor token or a platform admin's `admin` token, which reach every
organization.

## Related

- [Secrets](../features/secrets.md) - store tokens your flows need as
  secrets, never in variables.
- [Permissions reference](../reference/rbac.md) - what token scopes map to.
