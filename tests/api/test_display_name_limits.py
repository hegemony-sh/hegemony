# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Limits shared by every human-facing object name.

One alias, :data:`~apps.api.schemas.DisplayName`, carries the rules for flow,
site, device, secret, schedule, webhook and graph-node names. These tests pin
the rules once and then assert every request schema actually uses the alias,
so a new object type cannot quietly opt out of them.
"""

from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from apps.api import schemas
from apps.api.schemas import (
    MAX_DISPLAY_NAME_LENGTH,
    MAX_DISPLAY_NAME_WORD_LENGTH,
    DisplayName,
)


class _Named(BaseModel):
    name: DisplayName


def long_name(length: int) -> str:
    """A name of exactly ``length`` characters made of short words.

    Built from words on purpose: a single run of ``length`` characters would
    trip the word cap first, so a test using one would pass without ever
    exercising the total-length rule it claims to check.
    """
    name = ("word " * (length // 5 + 2))[:length]
    return name.strip() + "x" * (length - len(name.strip()))


# Every request schema whose `name` is a human-facing display name. Response
# models are deliberately absent: rows written before these limits existed
# must stay readable.
NAMED_REQUEST_SCHEMAS = [
    schemas.DeviceCreate,
    schemas.DeviceUpdate,
    schemas.FileRepositoryCreate,
    schemas.FileRepositoryUpdate,
    schemas.FlowDefinitionCreate,
    schemas.FlowGraphNode,
    schemas.GitRepositoryCreate,
    schemas.GitRepositoryUpdate,
    schemas.NotificationDestinationCreate,
    schemas.NotificationDestinationUpdate,
    schemas.OrganizationCreateRequest,
    schemas.OrganizationUpdateRequest,
    schemas.PersonalAccessTokenCreateRequest,
    schemas.RunCreate,
    schemas.RunUpdate,
    schemas.ScheduleCreate,
    schemas.ScheduleUpdate,
    schemas.SecretBackendCreate,
    schemas.SecretBackendUpdate,
    schemas.SecretCreate,
    schemas.SecretUpdate,
    schemas.SiteCreate,
    schemas.SiteUpdate,
    schemas.WebhookEndpointCreate,
    schemas.WebhookEndpointUpdate,
]


class TestDisplayNameRules:
    """The rules themselves, exercised through the alias."""

    def test_surrounding_whitespace_is_stripped(self):
        assert _Named(name="  Pre-Change Checks  ").name == "Pre-Change Checks"

    def test_whitespace_only_name_is_rejected(self):
        # min_length=1 alone would accept this: it counts characters, and a
        # space is a character. Stripping first is what makes it blank.
        with pytest.raises(ValidationError):
            _Named(name="   ")

    def test_trimming_keeps_one_name_from_becoming_two(self):
        # Flow versioning picks the next version by exact name match, so an
        # untrimmed name would start a second version lineage of its own.
        assert _Named(name="Nightly Backup").name == _Named(name="Nightly Backup ").name

    def test_length_is_measured_after_stripping(self):
        padded = "  " + long_name(MAX_DISPLAY_NAME_LENGTH) + "  "
        assert len(_Named(name=padded).name) == MAX_DISPLAY_NAME_LENGTH

    def test_name_over_the_cap_is_rejected(self):
        with pytest.raises(ValidationError, match="at most"):
            _Named(name=long_name(MAX_DISPLAY_NAME_LENGTH + 1))

    @pytest.mark.parametrize("control", ["\n", "\r", "\t", "\x00", "\x1b"])
    def test_control_characters_are_rejected(self, control):
        with pytest.raises(ValidationError, match="control characters"):
            _Named(name=f"before{control}after")

    @pytest.mark.parametrize("control", ["\x85", "\x9f"])
    def test_c1_control_characters_are_rejected(self, control):
        # The C1 block (U+0080-U+009F) is category Cc just like the ASCII
        # controls. A hand-rolled [\x00-\x1f\x7f] range would miss it, so the
        # UI mirror of this rule uses \p{Cc} rather than a literal range.
        with pytest.raises(ValidationError, match="control characters"):
            _Named(name=f"before{control}after")

    def test_length_counts_code_points_not_utf16_units(self):
        # Python counts code points; the browser's native maxLength counts
        # UTF-16 units. A name of 64 astral code points is well inside the
        # cap here but is 191 UTF-16 units, which is why the UI clamps on
        # code points instead of leaning on maxLength.
        astral = " ".join(["\U0001f600"] * 64)
        assert len(astral) <= MAX_DISPLAY_NAME_LENGTH
        assert len(astral.encode("utf-16-le")) // 2 > MAX_DISPLAY_NAME_LENGTH
        assert _Named(name=astral).name == astral

    def test_word_longer_than_the_cap_is_rejected(self):
        with pytest.raises(ValidationError, match="word longer than"):
            _Named(name="x" * (MAX_DISPLAY_NAME_WORD_LENGTH + 1))

    def test_long_name_of_short_words_is_accepted(self):
        # The word cap must not become a second, stricter total-length cap.
        name = " ".join(["word"] * 20)
        assert len(name) <= MAX_DISPLAY_NAME_LENGTH
        assert _Named(name=name).name == name

    def test_a_realistic_fqdn_still_fits_in_one_word(self):
        fqdn = "edge-firewall-01.datacenter-frankfurt.eu-central.example.com"
        assert len(fqdn) <= MAX_DISPLAY_NAME_WORD_LENGTH
        assert _Named(name=fqdn).name == fqdn

    def test_non_ascii_names_are_accepted(self):
        assert _Named(name="Zálohování konfigurace").name == "Zálohování konfigurace"


class TestEveryRequestSchemaUsesTheAlias:
    """A new object type must not be able to skip the shared rules."""

    @pytest.mark.parametrize("schema", NAMED_REQUEST_SCHEMAS, ids=lambda s: s.__name__)
    def test_blank_name_is_rejected(self, schema):
        with pytest.raises(ValidationError):
            schema.model_validate({"name": "   "})

    @pytest.mark.parametrize("schema", NAMED_REQUEST_SCHEMAS, ids=lambda s: s.__name__)
    def test_name_over_the_cap_is_rejected(self, schema):
        with pytest.raises(ValidationError) as excinfo:
            schema.model_validate({"name": long_name(MAX_DISPLAY_NAME_LENGTH + 1)})
        # Other required fields may also be missing; the point is that the
        # name itself is one of the things being complained about.
        assert any(err["loc"] == ("name",) for err in excinfo.value.errors())

    @pytest.mark.parametrize("schema", NAMED_REQUEST_SCHEMAS, ids=lambda s: s.__name__)
    def test_newline_in_name_is_rejected(self, schema):
        with pytest.raises(ValidationError) as excinfo:
            schema.model_validate({"name": "two\nlines"})
        assert any(err["loc"] == ("name",) for err in excinfo.value.errors())


class TestResponseSchemasStayPermissive:
    """Existing rows must keep loading after the limits tighten."""

    @pytest.mark.parametrize(
        "schema", [schemas.SiteCreate, schemas.DeviceCreate], ids=lambda s: s.__name__
    )
    def test_request_schema_caps_the_name(self, schema):
        with pytest.raises(ValidationError):
            schema.model_validate({"name": long_name(200), "mgmt_host": "10.0.0.1"})

    def test_response_schema_still_serves_a_legacy_long_name(self):
        # A 200-character name stored under the old 255 limit still has to
        # come back out of the API, or the row becomes unreadable.
        legacy = long_name(200)
        assert len(legacy) > MAX_DISPLAY_NAME_LENGTH
        summary = schemas.SecretSummary.model_validate({"id": uuid4(), "name": legacy})
        assert summary.name == legacy
