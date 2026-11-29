# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Safe filenames and headers for browser downloads."""

import re
from urllib.parse import quote

from .paths import MAX_RUN_ARTIFACT_NAME_LEN, sanitize_run_artifact_name


def _download_basename(name: str, *, default: str) -> str:
    """Return the sanitized basename used for download-oriented filenames."""
    normalized = (name or "").replace("\\", "/").replace("\x00", "")
    candidate = default
    for raw_segment in reversed(normalized.split("/")):
        segment = raw_segment.strip()
        if segment and segment not in {".", ".."}:
            candidate = segment
            break

    artifact_name = sanitize_run_artifact_name(candidate, default=default)
    return artifact_name.rsplit("/", 1)[-1]


def sanitize_download_filename(name: str, *, default: str = "artifact") -> str:
    """Return a safe basename for browser/Content-Disposition downloads."""
    basename = _download_basename(name, default=default)
    cleaned = re.sub(r"[\x00-\x1f\x7f\"\\/]+", "_", basename)
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", cleaned).strip(" .")
    return cleaned[:MAX_RUN_ARTIFACT_NAME_LEN].rstrip(" .") or default


def _sanitize_download_filename_utf8(name: str, *, default: str = "artifact") -> str:
    """Return a UTF-8-safe basename for RFC 5987 filename* values."""
    basename = _download_basename(name, default=default)
    cleaned = re.sub(r"[\x00-\x1f\x7f\"\\/]+", "_", basename).strip(" .")
    return cleaned[:MAX_RUN_ARTIFACT_NAME_LEN].rstrip(" .") or default


def attachment_content_disposition(filename: str) -> str:
    """Build a safe attachment Content-Disposition header value."""
    ascii_filename = sanitize_download_filename(filename)
    utf8_filename = _sanitize_download_filename_utf8(filename)
    return f"attachment; filename=\"{ascii_filename}\"; filename*=UTF-8''{quote(utf8_filename)}"
