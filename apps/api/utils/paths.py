# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Path validation and sanitization for attachments and run artifacts.

These functions are the safety boundary between worker/user-supplied names
and filesystem-like contexts (ZIP entries, storage keys, nested attachment
paths). Traversal segments, control characters, and separators must never
survive them.
"""

import re

MAX_ATTACHMENT_PATH_LEN = 512
MAX_ATTACHMENT_SEGMENT_LEN = 255
MAX_ATTACHMENT_DEPTH = 10
MAX_RUN_ARTIFACT_NAME_LEN = 255


def _sanitize_artifact_name_segments(raw_name: str) -> list[str]:
    normalized = (raw_name or "").replace("\\", "/").replace("\x00", "")
    segments: list[str] = []
    for raw_segment in normalized.split("/"):
        segment = raw_segment.strip()
        if not segment or segment in {".", ".."}:
            continue
        segment = re.sub(r"[\x00-\x1f\x7f:\"<>|?*]+", "_", segment).strip(" .")
        if segment:
            segments.append(segment)
    return segments


def validate_attachment_path(filename: str) -> str | None:
    """Validate an attachment path (filename or nested path).

    Returns None if valid, or an error message string if invalid.

    Rules:
    - Forward slashes allowed as path separators.
    - No backslashes, ASCII control characters, or '..' segments.
    - No leading or trailing slash.
    - Total length <= 512, each segment <= 255, max 10 depth levels.
    - Each segment must be non-empty after stripping whitespace.
    """
    if not filename:
        return "Filename must not be empty"

    if "\\" in filename:
        return "Backslashes are not allowed"

    if "\x00" in filename:
        return "NUL bytes are not allowed"

    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in filename):
        return "Control characters are not allowed"

    if filename.startswith("/"):
        return "Leading slash is not allowed"

    if filename.endswith("/"):
        return "Trailing slash is not allowed"

    if len(filename) > MAX_ATTACHMENT_PATH_LEN:
        return f"Path exceeds maximum length of {MAX_ATTACHMENT_PATH_LEN} characters"

    segments = filename.split("/")

    if len(segments) > MAX_ATTACHMENT_DEPTH:
        return f"Path exceeds maximum depth of {MAX_ATTACHMENT_DEPTH} levels"

    for segment in segments:
        stripped = segment.strip()
        if not stripped:
            return "Path contains empty segment"
        if stripped == "..":
            return "Parent directory references (..) are not allowed"
        if stripped == ".":
            return "Current directory references (.) are not allowed"
        if len(segment) > MAX_ATTACHMENT_SEGMENT_LEN:
            return f"Path segment exceeds maximum length of {MAX_ATTACHMENT_SEGMENT_LEN} characters"

    return None


def sanitize_run_artifact_name(name: str, *, default: str = "artifact") -> str:
    """Return a safe, bounded artifact display/storage path.

    Workers provide artifact names, so normalize separators, drop traversal
    segments, remove control/header-sensitive characters, and keep the result
    within the ``RunArtifact.name`` DB column length.
    """
    cleaned_default = "/".join(_sanitize_artifact_name_segments(default)) or "artifact"
    cleaned_default = cleaned_default[:MAX_RUN_ARTIFACT_NAME_LEN].rstrip("/ .") or "artifact"

    cleaned = "/".join(_sanitize_artifact_name_segments(name)) or cleaned_default
    return cleaned[:MAX_RUN_ARTIFACT_NAME_LEN].rstrip("/ .") or cleaned_default


def sanitize_attachment_archive_entry_name(
    name: str,
    *,
    default: str = "attachment.txt",
) -> str:
    """Return a safe, relative ZIP entry path for attachment archive exports.

    This is a best-effort repair path for legacy or bypassed database rows that
    may contain traversal segments, absolute paths, or backslashes. Valid
    attachment filenames should continue to flow through unchanged; callers
    should use this helper only after validation has failed.
    """

    def _bounded_segments(raw_name: str) -> list[str]:
        return [
            segment[:MAX_ATTACHMENT_SEGMENT_LEN]
            for segment in _sanitize_artifact_name_segments(raw_name)[:MAX_ATTACHMENT_DEPTH]
        ]

    default_segments = _bounded_segments(default) or ["attachment.txt"]
    cleaned_segments = _bounded_segments(name) or default_segments
    cleaned = "/".join(cleaned_segments)
    return cleaned[:MAX_ATTACHMENT_PATH_LEN].rstrip("/ .") or "/".join(default_segments)
