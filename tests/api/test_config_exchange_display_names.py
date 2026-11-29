# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Bulk import holds names to the same limits as the API's own endpoints.

Config Exchange parses its own bundle models, so without this check a YAML
bundle was a way in for names ``FlowDefinitionCreate`` would refuse: blank,
newline-bearing, or hundreds of characters long.

The bundle models could not simply carry ``DisplayName``. They serialize live
rows on export too, so a name written under the old 255-character limit still
has to come back out — hence a check bound to the import direction, and the
export test below that pins why.
"""

import pytest
import yaml

from apps.api.schemas import MAX_DISPLAY_NAME_LENGTH, MAX_DISPLAY_NAME_WORD_LENGTH
from apps.api.schemas_config_exchange import FlowBundle, ImportRequest, SiteBundle
from apps.api.services.sync.serialization.layouts.single_yaml import import_single_yaml

# A name from before these limits existed: legal under the old 255 cap.
LEGACY_LONG_NAME = ("word " * 40).strip()


def _bundle(**sections) -> str:
    return yaml.dump({"schema_version": 2, **sections})


async def _import(db_session, yaml_content: str):
    return await import_single_yaml(
        ImportRequest(yaml_content=yaml_content, dry_run=False),
        db_session,
        created_by="test",
    )


class TestImportRejectsInvalidNames:
    """Each rule, exercised through a real bundle import."""

    @pytest.mark.asyncio
    async def test_blank_site_name_is_rejected(self, db_session):
        # Belt and braces: the site apply already refuses this further down,
        # so this one passes with or without the rule. It is here to pin the
        # behaviour, not to prove the rule.
        result = await _import(db_session, _bundle(sites=[{"name": "   "}]))

        assert not result.success
        assert result.sites.errors, "the failure must land in the sites section"

    @pytest.mark.asyncio
    async def test_control_character_in_a_flow_name_is_rejected(self, db_session):
        result = await _import(
            db_session,
            _bundle(flows=[{"name": "two\nlines", "definition": {}}]),
        )

        assert not result.success
        assert any("control characters" in error for error in result.flows.errors)

    @pytest.mark.asyncio
    async def test_name_over_the_display_cap_is_rejected(self, db_session):
        # Between the two caps on purpose: comfortably over the 128 this rule
        # sets, and under the 255 the bundle schema already enforced, so the
        # test fails if the new rule is removed.
        name = ("word " * 30).strip()
        assert MAX_DISPLAY_NAME_LENGTH < len(name) < 255
        result = await _import(db_session, _bundle(sites=[{"name": name}]))

        assert not result.success
        assert result.sites.errors

    @pytest.mark.asyncio
    async def test_unwrappable_word_is_rejected(self, db_session):
        result = await _import(
            db_session,
            _bundle(sites=[{"name": "x" * (MAX_DISPLAY_NAME_WORD_LENGTH + 1)}]),
        )

        assert not result.success
        assert any("word longer than" in error for error in result.sites.errors)

    @pytest.mark.asyncio
    async def test_the_error_names_the_offending_entry(self, db_session):
        # Two good sites either side of a bad one: the message has to say which.
        result = await _import(
            db_session,
            _bundle(sites=[{"name": "Prague"}, {"name": "   "}, {"name": "Berlin"}]),
        )

        assert not result.success
        assert any("sites.1.name" in error for error in result.sites.errors)

    @pytest.mark.asyncio
    async def test_a_surrounding_space_is_trimmed_rather_than_stored(self, db_session):
        # The rule that matters most for flows: version lookup is an exact
        # name match, so an untrimmed bundle name would import as a second
        # flow carrying its own version history.
        from sqlalchemy import select

        from apps.api.models import Site

        result = await _import(db_session, _bundle(sites=[{"name": "  Prague  "}]))
        await db_session.commit()

        assert result.success, result.warnings
        stored = await db_session.scalar(select(Site).where(Site.name == "Prague"))
        assert stored is not None, "the name should have been stored trimmed"

    @pytest.mark.asyncio
    async def test_a_child_still_finds_a_parent_whose_name_was_trimmed(self, db_session):
        # Trimming the parent's name renames it out from under any reference
        # to it: the site adapter resolves ``parent`` as a literal path key,
        # so a padded reference would miss and drop the child at the root.
        from sqlalchemy import select

        from apps.api.models import Site

        result = await _import(
            db_session,
            _bundle(sites=[{"name": "  HQ  "}, {"name": "Floor 2", "parent": "  HQ  "}]),
        )
        await db_session.commit()

        assert result.success, result.warnings
        parent = await db_session.scalar(select(Site).where(Site.name == "HQ"))
        child = await db_session.scalar(select(Site).where(Site.name == "Floor 2"))
        assert parent is not None and child is not None
        assert child.parent_id == parent.id, "the child was orphaned to the root"

    @pytest.mark.asyncio
    async def test_padding_inside_a_deeper_parent_path_is_trimmed_too(self, db_session):
        # A path is names joined by "/", so padding can sit around any segment
        # of it, not just the ends.
        from sqlalchemy import select

        from apps.api.models import Site

        result = await _import(
            db_session,
            _bundle(
                sites=[
                    {"name": "  HQ  "},
                    {"name": " Floor 2 ", "parent": "HQ"},
                    {"name": "Room 1", "parent": " HQ / Floor 2 "},
                ]
            ),
        )
        await db_session.commit()

        assert result.success, result.warnings
        floor = await db_session.scalar(select(Site).where(Site.name == "Floor 2"))
        room = await db_session.scalar(select(Site).where(Site.name == "Room 1"))
        assert floor is not None and room is not None
        assert room.parent_id == floor.id

    @pytest.mark.asyncio
    async def test_a_device_still_finds_a_site_whose_name_was_trimmed(self, db_session):
        # Devices address their site by the same kind of path, and a miss here
        # fails the whole import rather than quietly relocating anything.
        from sqlalchemy import select

        from apps.api.models import Device, Site

        result = await _import(
            db_session,
            _bundle(
                sites=[{"name": "  HQ  "}, {"name": "Prague", "parent": "HQ"}],
                devices=[{"name": "router-1", "mgmt_host": "10.0.0.1", "site": " HQ / Prague "}],
            ),
        )
        await db_session.commit()

        assert result.success, result.warnings
        site = await db_session.scalar(select(Site).where(Site.name == "Prague"))
        device = await db_session.scalar(select(Device).where(Device.name == "router-1"))
        assert site is not None and device is not None
        assert device.site_id == site.id

    @pytest.mark.asyncio
    async def test_a_valid_bundle_still_imports(self, db_session):
        result = await _import(db_session, _bundle(sites=[{"name": "Prague"}]))

        assert result.success, result.warnings


class TestImportLeavesIdentifierNamesAlone:
    """Variable names are identifiers with their own pattern, not display names."""

    @pytest.mark.asyncio
    async def test_variable_name_is_not_measured_against_display_limits(self, db_session):
        # Legal as a variable name and untouched by the display-name rules,
        # which would otherwise have no opinion worth having here.
        result = await _import(
            db_session,
            _bundle(variables=[{"name": "DEPLOY_TARGET", "value": "prod"}]),
        )

        assert result.success, result.warnings


class TestExportKeepsServingLegacyNames:
    """Why the rule lives on the import path and not in the bundle models."""

    def test_bundle_models_still_accept_a_pre_existing_long_name(self):
        # These same classes are constructed straight from database rows to
        # serialize an export, so tightening them would stop a legacy name
        # from coming back out of the system that stored it.
        assert len(LEGACY_LONG_NAME) > MAX_DISPLAY_NAME_LENGTH
        assert FlowBundle(name=LEGACY_LONG_NAME, definition={}).name == LEGACY_LONG_NAME
        assert SiteBundle(name=LEGACY_LONG_NAME).name == LEGACY_LONG_NAME
