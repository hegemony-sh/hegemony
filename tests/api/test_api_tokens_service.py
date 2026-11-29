# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Unit tests for the Personal Access Token service."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import get_args

import pytest

from apps.api.schemas import OrgRole, PATScope
from apps.api.services import api_tokens as svc
from packages.core import get_settings


class TestGenerateToken:
    def test_returns_prefix_hash_and_display(self):
        plaintext, token_hash, display_prefix = svc.generate_token()
        assert plaintext.startswith(svc.TOKEN_PREFIX)
        assert isinstance(token_hash, bytes)
        assert len(token_hash) == 32  # SHA-256
        assert display_prefix == plaintext[:12]

    def test_each_call_is_unique(self):
        seen = {svc.generate_token()[0] for _ in range(50)}
        assert len(seen) == 50


class TestHashToken:
    def test_is_deterministic_for_same_input(self):
        plaintext = "hgm_pat_constantvalue"
        assert svc.hash_token(plaintext) == svc.hash_token(plaintext)

    def test_different_inputs_produce_different_digests(self):
        assert svc.hash_token("hgm_pat_a") != svc.hash_token("hgm_pat_b")

    def test_pepper_changes_digest(self, monkeypatch):
        settings = get_settings()
        plaintext = "hgm_pat_peppered"

        monkeypatch.setattr(settings, "pat_pepper", "")
        without = svc.hash_token(plaintext)

        monkeypatch.setattr(settings, "pat_pepper", "super-secret-pepper")
        with_pepper = svc.hash_token(plaintext)

        assert without != with_pepper


class TestTokenHashCandidates:
    def test_only_the_current_digest_without_a_previous_pepper(self, monkeypatch):
        settings = get_settings()
        monkeypatch.setattr(settings, "pat_pepper", "new-pepper")
        monkeypatch.setattr(settings, "pat_pepper_previous", "")

        assert svc.token_hash_candidates("hgm_pat_x") == (svc.hash_token("hgm_pat_x"),)

    def test_the_previous_peppers_digest_follows_the_current_one(self, monkeypatch):
        settings = get_settings()
        monkeypatch.setattr(settings, "pat_pepper", "old-pepper")
        old = svc.hash_token("hgm_pat_x")
        monkeypatch.setattr(settings, "pat_pepper", "new-pepper")
        monkeypatch.setattr(settings, "pat_pepper_previous", "old-pepper")

        assert svc.token_hash_candidates("hgm_pat_x") == (svc.hash_token("hgm_pat_x"), old)

    def test_a_previous_pepper_equal_to_the_current_one_adds_nothing(self, monkeypatch):
        settings = get_settings()
        monkeypatch.setattr(settings, "pat_pepper", "same-pepper")
        monkeypatch.setattr(settings, "pat_pepper_previous", "same-pepper")

        assert len(svc.token_hash_candidates("hgm_pat_x")) == 1


class TestComputeExpiry:
    def test_none_with_cap_defaults_to_cap(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "pat_max_lifetime_days", 30)
        result = svc.compute_expiry(None)
        assert result is not None
        # Within a small window of "30 days from now"
        expected = datetime.now(UTC) + timedelta(days=30)
        assert abs((result - expected).total_seconds()) < 5

    def test_none_without_cap_returns_none(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "pat_max_lifetime_days", 0)
        assert svc.compute_expiry(None) is None

    def test_zero_or_negative_returns_none(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "pat_max_lifetime_days", 0)
        assert svc.compute_expiry(0) is None
        assert svc.compute_expiry(-7) is None

    def test_zero_or_negative_with_cap_raises(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "pat_max_lifetime_days", 30)
        with pytest.raises(ValueError, match="must be positive"):
            svc.compute_expiry(0)
        with pytest.raises(ValueError, match="must be positive"):
            svc.compute_expiry(-7)

    def test_within_cap_is_accepted(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "pat_max_lifetime_days", 365)
        result = svc.compute_expiry(7)
        assert result is not None
        assert result > datetime.now(UTC)

    def test_exceeds_cap_raises(self, monkeypatch):
        monkeypatch.setattr(get_settings(), "pat_max_lifetime_days", 30)
        with pytest.raises(ValueError, match="exceeds maximum"):
            svc.compute_expiry(90)


class TestValidateScopes:
    def test_normalizes_and_sorts(self):
        assert svc.validate_scopes(["VIEWER", " admin "]) == ["admin", "viewer"]

    def test_deduplicates(self):
        assert svc.validate_scopes(["admin", "admin", "viewer"]) == ["admin", "viewer"]

    def test_rejects_empty(self):
        with pytest.raises(ValueError, match="At least one scope"):
            svc.validate_scopes([])

    def test_rejects_unknown(self):
        with pytest.raises(ValueError, match="Unknown scope"):
            svc.validate_scopes(["admin", "wizard"])

    def test_accepts_all_allowed(self):
        result = svc.validate_scopes(sorted(svc.ALLOWED_SCOPES))
        assert set(result) == svc.ALLOWED_SCOPES

    def test_allowed_scopes_are_the_org_roles(self):
        """Every membership role, editor included, is a token scope and nothing else is."""
        assert frozenset(get_args(OrgRole)) == svc.ALLOWED_SCOPES
        assert frozenset(get_args(PATScope)) == svc.ALLOWED_SCOPES
