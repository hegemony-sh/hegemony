# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared utility functions for the API, grouped by theme.

- :mod:`.naming` — unique name generation for API-created entities
- :mod:`.paths` — attachment path validation and artifact name sanitization
- :mod:`.http_content` — download filenames and Content-Disposition headers
- :mod:`.request_body` — request bodies read with a size limit

All public helpers are re-exported here, so ``from apps.api.utils import ...``
keeps working regardless of which submodule a helper lives in.
"""

from .http_content import attachment_content_disposition, sanitize_download_filename
from .naming import generate_unique_name
from .paths import (
    MAX_ATTACHMENT_DEPTH,
    MAX_ATTACHMENT_PATH_LEN,
    MAX_ATTACHMENT_SEGMENT_LEN,
    MAX_RUN_ARTIFACT_NAME_LEN,
    sanitize_attachment_archive_entry_name,
    sanitize_run_artifact_name,
    validate_attachment_path,
)
from .request_body import read_bounded_body

__all__ = [
    "MAX_ATTACHMENT_DEPTH",
    "MAX_ATTACHMENT_PATH_LEN",
    "MAX_ATTACHMENT_SEGMENT_LEN",
    "MAX_RUN_ARTIFACT_NAME_LEN",
    "attachment_content_disposition",
    "generate_unique_name",
    "read_bounded_body",
    "sanitize_attachment_archive_entry_name",
    "sanitize_download_filename",
    "sanitize_run_artifact_name",
    "validate_attachment_path",
]
