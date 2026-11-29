# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Regression tests for artifact/attachment name sanitization.

Artifact names come from workers and end up as ZIP entry paths and
Content-Disposition filenames, so traversal segments, control characters,
and header-sensitive characters must never survive sanitization
(zip-slip / header-injection protection).
"""

import pytest

from apps.api.utils import (
    attachment_content_disposition,
    sanitize_download_filename,
    sanitize_run_artifact_name,
    validate_attachment_path,
)


class TestSanitizeRunArtifactName:
    @pytest.mark.parametrize(
        "hostile",
        [
            "../../etc/passwd",
            "..\\..\\windows\\system32\\config",
            "foo/../../../etc/shadow",
            "/etc/passwd",
            "....//etc/passwd",
        ],
    )
    def test_traversal_segments_are_neutralized(self, hostile):
        cleaned = sanitize_run_artifact_name(hostile)

        assert ".." not in cleaned.split("/")
        assert not cleaned.startswith("/")
        assert "\\" not in cleaned

    def test_control_and_header_characters_are_stripped(self):
        cleaned = sanitize_run_artifact_name('out\x00put\r\n"<>|?*.txt')

        assert "\x00" not in cleaned
        assert "\r" not in cleaned and "\n" not in cleaned
        assert '"' not in cleaned

    def test_empty_input_falls_back_to_default(self):
        assert sanitize_run_artifact_name("") == "artifact"
        assert sanitize_run_artifact_name("../..") == "artifact"

    def test_hostile_default_is_sanitized_before_fallback_return(self):
        assert sanitize_run_artifact_name("", default="../bad\r\nname") == "bad_name"

    def test_nested_paths_are_preserved(self):
        assert sanitize_run_artifact_name("logs/device-1/show_version.txt") == (
            "logs/device-1/show_version.txt"
        )

    def test_result_is_length_bounded(self):
        cleaned = sanitize_run_artifact_name("a" * 10_000)

        from apps.api.utils import MAX_RUN_ARTIFACT_NAME_LEN

        assert len(cleaned) <= MAX_RUN_ARTIFACT_NAME_LEN


class TestSanitizeDownloadFilename:
    def test_returns_basename_only(self):
        assert sanitize_download_filename("logs/device-1/output.txt") == "output.txt"

    def test_long_nested_paths_preserve_leaf_name(self):
        nested_path = "/".join(["nested-segment"] * 40 + ["final-output.txt"])

        assert sanitize_download_filename(nested_path) == "final-output.txt"

    def test_traversal_input_yields_safe_basename(self):
        cleaned = sanitize_download_filename("../../etc/passwd")

        assert "/" not in cleaned
        assert ".." not in cleaned

    def test_quotes_and_separators_are_replaced(self):
        cleaned = sanitize_download_filename('we"ird\\name.txt')

        assert '"' not in cleaned
        assert "\\" not in cleaned


class TestContentDisposition:
    def test_header_value_contains_no_crlf_or_quotes(self):
        header = attachment_content_disposition('evil"\r\nSet-Cookie: x=y;.txt')

        assert "\r" not in header and "\n" not in header
        assert header.startswith('attachment; filename="')

    def test_unicode_names_get_rfc5987_fallback(self):
        header = attachment_content_disposition("zpráva.txt")

        assert 'filename="zpr_va.txt"' in header
        assert "filename*=UTF-8''zpr%C3%A1va.txt" in header


class TestValidateAttachmentPath:
    def test_accepts_nested_paths(self):
        assert validate_attachment_path("scripts/install/run.sh") is None

    @pytest.mark.parametrize(
        "hostile,expected_error",
        [
            ("", "empty"),
            ("a\\b", "backslashes"),
            ("a\x00b", "nul"),
            ("a\nb", "control characters"),
            ("a\x7fb", "control characters"),
            ("../secrets.txt", "parent directory"),
            ("/absolute/path", "leading slash"),
        ],
    )
    def test_rejects_hostile_paths(self, hostile, expected_error):
        error = validate_attachment_path(hostile)

        assert error is not None
        assert expected_error.lower() in error.lower()
