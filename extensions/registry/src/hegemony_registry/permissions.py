# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The registry extension's permissions and audit decisions, as data.

The platform merges them into its own registries when it starts (the shapes
of ``apps/api/auth/actions.yaml``, ``routes.yaml`` and
``apps/api/audit_coverage.yaml``). ``/images`` is the extension's
organization prefix, so its routes there resolve the active organization;
the ``/platform/images`` routes are platform-scoped, so their ``admin``
policy is the realm role. ``/registry/token`` checks its own credential.
"""

from __future__ import annotations

ACTIONS: dict[str, dict[str, str]] = {
    "registry:token": {
        "policy": "custom",
        "description": (
            "The platform registry's token endpoint, which zot sends its clients to. "
            "Checks a container step's registry token itself (HTTP Basic) and signs a "
            "bearer token for what the step may do: pulls from the step's organization, "
            "the shared organization and the global namespace, pushes into the "
            "organization's image cache and, for an image-building step, under the "
            "organization's own image names; never a delete."
        ),
    },
    "image:view": {
        "policy": "viewer",
        "description": (
            "Browse the platform registry's images visible from the organization: its "
            "own namespace, the shared organization's and the global one, with tags, "
            "sizes and pull statistics; and read the image cleanup's retention rules."
        ),
    },
    "image:manage": {
        "policy": "admin",
        "description": (
            "Delete tags and repositories in the organization's own namespace of the "
            "platform registry (cached copies included), import uploaded image archives "
            "into it, download its images as archives, and follow those imports."
        ),
    },
    "image:manage_global": {
        "policy": "admin",
        "description": (
            "Delete tags and repositories in the registry's global namespace and read "
            "every namespace's usage; import uploaded image archives into the global "
            "namespace, download its images as archives, and follow those imports; set "
            "the image cleanup's retention rules, preview what they delete in every "
            "namespace, and run the cleanup now. Platform admins only: the routes are "
            "platform-scoped, so the admin policy means the realm role, not an "
            "organization membership."
        ),
    },
}

ROUTES: dict[str, list[str]] = {
    "registry:token": [
        "GET /registry/token",
        # Answers 404 to everyone and reads no credential: clients then use GET.
        "POST /registry/token",
    ],
    "image:view": [
        "GET /images/namespaces",
        "GET /images/repositories",
        "GET /images/repository",
        "GET /images/retention",
    ],
    "image:manage": [
        "DELETE /images/repository",
        "DELETE /images/repository/tag",
        "POST /images/transfers/upload",
        "GET /images/repository/archive",
        "GET /images/transfers",
        "GET /images/transfers/{transfer_id}",
    ],
    "image:manage_global": [
        "GET /platform/images/usage",
        "DELETE /platform/images/repository",
        "DELETE /platform/images/repository/tag",
        "POST /platform/images/transfers/upload",
        "GET /platform/images/repository/archive",
        "GET /platform/images/transfers",
        "GET /platform/images/transfers/{transfer_id}",
        "PUT /platform/images/retention",
        "GET /platform/images/retention/preview",
        "POST /platform/images/retention/run",
    ],
}

#: The organization-scoped prefix the extension owns.
ORG_PREFIXES = ("/images",)

#: What the registry's audit entries are about: a repository or a tag. The name
#: is the one the platform used while the registry was built in, so entries
#: written then still match it.
CONTAINER_IMAGE = "container_image"

#: What a change to the image cleanup's rules, or a request to run it, is about.
CONTAINER_IMAGE_RETENTION = "container_image_retention"

#: The audit resource types the extension declares.
AUDIT_RESOURCE_TYPES = (CONTAINER_IMAGE, CONTAINER_IMAGE_RETENTION)

#: The extension's own audit event namespace (``registry.cleanup_requested``).
AUDIT_NAMESPACES = ("registry",)


def _audited(route: str, action: str, snapshot: str) -> dict[str, object]:
    return {
        "route": route,
        "resource_type": CONTAINER_IMAGE,
        "actions": [action],
        "snapshot": snapshot,
    }


AUDIT_COVERAGE: dict[str, list[dict[str, object]]] = {
    "audited": [
        _audited("DELETE /images/repository", "delete", "before"),
        _audited("DELETE /images/repository/tag", "delete", "before"),
        _audited("DELETE /platform/images/repository", "delete", "before"),
        _audited("DELETE /platform/images/repository/tag", "delete", "before"),
        # An import runs in the background: the route records the attempt, the
        # job its success or failure, and an API restart fails an interrupted one.
        _audited("POST /images/transfers/upload", "import", "after"),
        _audited("POST /platform/images/transfers/upload", "import", "after"),
        # A download hands a person the whole image; recorded as it starts.
        _audited("GET /images/repository/archive", "export", "after"),
        _audited("GET /platform/images/repository/archive", "export", "after"),
        # The cleanup's rules, and a request to run it now. What a cleanup then
        # deletes is recorded by the job, one entry per repository.
        {
            "route": "PUT /platform/images/retention",
            "resource_type": CONTAINER_IMAGE_RETENTION,
            "actions": ["update"],
            "snapshot": "both",
        },
        {
            "route": "POST /platform/images/retention/run",
            "resource_type": CONTAINER_IMAGE_RETENTION,
            "actions": ["trigger"],
            "snapshot": "after",
        },
    ],
    "exempt": [
        {
            "route": "POST /registry/token",
            "reason": "Always 404: tells a registry client to use GET. Changes nothing.",
        },
    ],
}
