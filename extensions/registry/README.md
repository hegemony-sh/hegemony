<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# hegemony-registry

The platform container registry for Hegemony, as an extension: zot keeps
copies of the images container steps pull and stores the images build steps
make, and Artifacts → Container Images browses, deletes, imports and
downloads them.

It is installed with the API. The `registry` compose overlay (zot) switches
it on at the API's first start (`HEGEMONY_EXTENSIONS_ENABLE=registry`);
otherwise it stays off until a platform admin turns it on in Settings →
Extensions. It needs the overlay and `HEGEMONY_REGISTRY_TOKEN_KEY`. See `docs/features/container-registries.md`
and, for how an extension is built, `docs/development/extensions.md`.

It runs inside the API process: its modules import `apps.api` and
`packages.core`, so it is not usable on its own.

Its image imports are kept in a table of its own, `registry_image_transfers`
(`models.py`), which its Alembic revisions create (`migrations/`). The
platform's migrate command applies them (`task db:migrate`). The platform's
own migrations create no table for it. Its
audit entries use the resource type `container_image`, which it declares
itself (`permissions.py`).
