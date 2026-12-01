<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later

GENERATED FILE - DO NOT EDIT. Regenerate with: task docs:generate.
Source: docs/operations/product-information-template.md (transformed for the in-app Help drawer).
-->

# Product Information Template

A template for organisations that distribute Hegemony, or products built on
it, and need to give users product information with a release. The project
itself does not fill it in: the open-source releases name no manufacturer.

Copy the block below, replace every `<…>` field, and attach the result to your
own release (for example as `PRODUCT-INFORMATION.md`). Remove the lines that do
not apply to you. Filling it in does not, by itself, settle anyone's
regulatory role; take your own advice on that.

To make your SBOMs name you as their supplier, see
[Supplier](../development/sbom.md#supplier).

```markdown
# Product information: <product name> <version>

## Who supplies this product
- Name: <legal name>
- Trade name or trademark: <if any>
- Postal address: <address>
- E-mail and website: <contact>

## Reporting security issues
- Single point of contact: <address or form>
- Coordinated vulnerability disclosure policy: <link>

## What this product is
- Intended purpose: <short description>; see also the project's
  "Intended Use and Limitations" page.
- Based on: Hegemony <upstream version>, with <add-ons, appliance, changes>.

## Support
- Security updates until: <month and year>
- How updates are delivered and installed: <link>

## Software bill of materials
- Where to obtain it: <link or "on request from <contact>">

## Declarations
- <EU declaration of conformity, or "not applicable", with a link>
```
