# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Tests for the framework-free audit helpers in ``packages.core.audit``."""

from packages.core.audit import (
    AUDIT_REDACTION_MARKER,
    CHANGE_MAX_LEAVES,
    compute_changes,
    derive_resource_name,
    details_size,
    digest_value,
    is_redacted_key,
    is_valid_event_type,
    redact_changes,
    redact_for_audit,
    shrink_details,
)


class TestRedactForAudit:
    def test_redacts_credentials_but_keeps_references(self):
        snapshot = {
            "name": "edge-1",
            "access_config": {
                "ssh": {"username_ref": "env(SSH_USER)", "password_ref": "env(SSH_PASS)"},
                "enable": {"password": "literal-secret"},
                "port": 22,
            },
            "token_prefix": "hgm_ab12",
            "secret_id": "0f0f",
        }
        redacted = redact_for_audit(snapshot)
        assert redacted["access_config"]["ssh"] == {
            "username_ref": "env(SSH_USER)",
            "password_ref": "env(SSH_PASS)",
        }
        assert redacted["access_config"]["enable"]["password"] == AUDIT_REDACTION_MARKER
        assert redacted["access_config"]["port"] == 22
        assert redacted["token_prefix"] == "hgm_ab12"
        assert redacted["secret_id"] == "0f0f"
        assert redacted["name"] == "edge-1"

    def test_redacted_key_loses_its_whole_value(self):
        assert redact_for_audit({"token": {"nested": "x"}}) == {"token": AUDIT_REDACTION_MARKER}
        assert redact_for_audit({"client_secret": ["a", "b"]}) == {
            "client_secret": AUDIT_REDACTION_MARKER
        }

    def test_suffix_rules_are_case_insensitive(self):
        assert is_redacted_key("SMTP_Password")
        assert is_redacted_key("api_key")
        assert not is_redacted_key("Password_Ref")
        assert not is_redacted_key("hostname")

    def test_lists_are_walked_and_scalars_returned(self):
        data = {"items": [{"password": "x"}, {"port": 1}], "count": 2}
        assert redact_for_audit(data) == {
            "items": [{"password": AUDIT_REDACTION_MARKER}, {"port": 1}],
            "count": 2,
        }
        assert redact_for_audit("plain") == "plain"
        assert redact_for_audit(None) is None

    def test_input_is_not_mutated(self):
        original = {"password": "x", "inner": {"secret": "y"}}
        redact_for_audit(original)
        assert original == {"password": "x", "inner": {"secret": "y"}}


class TestComputeChanges:
    def test_lists_only_differing_fields_in_key_order(self):
        before = {"name": "a", "hostname": "h1", "tags": {"env": "lab"}, "port": 22}
        after = {"name": "a", "hostname": "h2", "tags": {"env": "prod"}, "port": 22}
        assert compute_changes(before, after) == {
            "hostname": {"from": "h1", "to": "h2"},
            "tags.env": {"from": "lab", "to": "prod"},
        }
        assert list(compute_changes(before, after)) == ["hostname", "tags.env"]

    def test_one_changed_key_inside_an_object_is_one_change(self):
        """The point of the path form: an auditor sees the key, not both blobs."""
        before = {"config_json": {"to": ["ops@x"], "smtp_host": "mail1", "port": 587}}
        after = {"config_json": {"to": ["ops@x"], "smtp_host": "mail2", "port": 587}}
        assert compute_changes(before, after) == {
            "config_json.smtp_host": {"from": "mail1", "to": "mail2"}
        }

    def test_a_key_added_or_removed_inside_an_object_is_named(self):
        before = {"config": {"host": "h"}}
        after = {"config": {"host": "h", "tls": True}}
        assert compute_changes(before, after) == {"config.tls": {"from": None, "to": True}}

    def test_nesting_goes_several_levels_deep(self):
        before = {"a": {"b": {"c": {"d": 1}}}}
        after = {"a": {"b": {"c": {"d": 2}}}}
        assert compute_changes(before, after) == {"a.b.c.d": {"from": 1, "to": 2}}

    def test_below_the_depth_limit_the_remainder_is_compared_whole(self):
        before = {"a": {"b": {"c": {"d": {"e": 1}}}}}
        after = {"a": {"b": {"c": {"d": {"e": 2}}}}}
        # CHANGE_MAX_DEPTH stops the walk; the deepest reported path holds the
        # objects that differ rather than the leaf inside them.
        assert compute_changes(before, after) == {"a.b.c.d": {"from": {"e": 1}, "to": {"e": 2}}}

    def test_a_wholesale_rewrite_is_reported_whole(self):
        before = {"cfg": {str(i): i for i in range(CHANGE_MAX_LEAVES + 1)}}
        after = {"cfg": {str(i): i + 1 for i in range(CHANGE_MAX_LEAVES + 1)}}
        changes = compute_changes(before, after)
        assert list(changes) == ["cfg"], "one change, not one per key"
        assert changes["cfg"]["from"] == before["cfg"]

    def test_a_digest_is_a_leaf_not_an_object(self):
        """A digest stands in for a value; splitting it into sha256 and bytes says nothing."""
        before = {"definition_json": digest_value({"nodes": []})}
        after = {"definition_json": digest_value({"nodes": [{"id": "a"}]})}
        changes = compute_changes(before, after)
        assert list(changes) == ["definition_json"]
        assert set(changes["definition_json"]["from"]) == {"sha256", "bytes"}

    def test_lists_are_compared_whole(self):
        before = {"tags": ["a", "b"]}
        after = {"tags": ["a", "c"]}
        assert compute_changes(before, after) == {"tags": {"from": ["a", "b"], "to": ["a", "c"]}}

    def test_a_type_change_is_one_change(self):
        assert compute_changes({"v": {"a": 1}}, {"v": "gone"}) == {
            "v": {"from": {"a": 1}, "to": "gone"}
        }

    def test_a_redacted_value_stays_redacted_in_the_path_form(self):
        before = redact_for_audit({"config": {"host": "h1", "password": "old"}})
        after = redact_for_audit({"config": {"host": "h2", "password": "new"}})
        changes = compute_changes(before, after)
        assert changes == {"config.host": {"from": "h1", "to": "h2"}}, (
            "an unchanged marker means a changed password leaks nothing but also shows nothing"
        )

    def test_one_sided_keys_are_reported_with_none(self):
        assert compute_changes({"a": 1}, {"b": 2}) == {
            "a": {"from": 1, "to": None},
            "b": {"from": None, "to": 2},
        }

    def test_identical_and_missing_snapshots(self):
        assert compute_changes({"a": 1}, {"a": 1}) == {}
        assert compute_changes(None, None) == {}
        assert compute_changes(None, {"a": 1}) == {"a": {"from": None, "to": 1}}


class TestDeriveResourceName:
    def test_prefers_after_then_before(self):
        assert derive_resource_name({"after": {"name": "new"}, "before": {"name": "old"}}) == "new"
        assert derive_resource_name({"before": {"name": "old"}}) == "old"

    def test_probes_attributes_in_order(self):
        assert derive_resource_name({"after": {"hostname": "h", "slug": "s"}}) == "h"
        assert derive_resource_name({"after": {"slug": "s", "title": "t"}}) == "s"
        assert derive_resource_name({"after": {"filename": "f.bin"}}) == "f.bin"

    def test_returns_none_when_nothing_usable(self):
        assert derive_resource_name({}) is None
        assert derive_resource_name(None) is None
        assert derive_resource_name({"after": {"name": "   "}}) is None
        assert derive_resource_name({"after": "not-a-dict"}) is None
        assert derive_resource_name({"after": {"name": 42}}) is None


class TestEventTypeValidation:
    def test_accepts_known_namespaces(self):
        for event_type in (
            "entity.created",
            "run.started",
            "permission.override.deleted",
            "config_exchange.import",
            "authz.denied",
        ):
            assert is_valid_event_type(event_type), event_type

    def test_rejects_unknown_namespace_or_bad_shape(self):
        for event_type in (
            "widget.created",
            "entity",
            "Entity.Created",
            "entity.",
            "entity.a.b.c",
            "",
            "entity created",
        ):
            assert not is_valid_event_type(event_type), event_type
        assert not is_valid_event_type(None)  # type: ignore[arg-type]


class TestRedactChanges:
    def test_a_rotated_secret_shows_as_changed_with_neither_value(self):
        changes = compute_changes({"config": {"password": "old"}}, {"config": {"password": "new"}})
        assert redact_changes(changes) == {
            "config.password": {
                "from": AUDIT_REDACTION_MARKER,
                "to": AUDIT_REDACTION_MARKER,
            }
        }

    def test_setting_clearing_and_rotating_stay_three_different_events(self):
        """Marking both sides would flatten them into one."""
        added = redact_changes(compute_changes({"config": {}}, {"config": {"token": "x"}}))
        assert added == {"config.token": {"from": None, "to": AUDIT_REDACTION_MARKER}}

        removed = redact_changes(compute_changes({"config": {"token": "x"}}, {"config": {}}))
        assert removed == {"config.token": {"from": AUDIT_REDACTION_MARKER, "to": None}}

    def test_a_whole_object_change_is_walked_for_nested_secrets(self):
        changes = {"config": {"from": {"password": "a", "host": "h"}, "to": "gone"}}
        assert redact_changes(changes) == {
            "config": {"from": {"password": AUDIT_REDACTION_MARKER, "host": "h"}, "to": "gone"}
        }

    def test_a_non_secret_path_is_untouched(self):
        changes = compute_changes({"config": {"host": "a"}}, {"config": {"host": "b"}})
        assert redact_changes(changes) == {"config.host": {"from": "a", "to": "b"}}


class TestOpaqueValueMaps:
    """A header map's names come from the caller, so no name rule can screen it."""

    def test_every_header_value_is_redacted_whatever_it_is_called(self):
        config = {
            "url": "https://hooks.example.invalid/x",
            "headers": {
                "Authorization": "Bearer abc",
                "Cookie": "session=zzz",
                "X-API-Key": "k-123",
                "Accept": "application/json",
            },
        }
        redacted = redact_for_audit(config)
        assert redacted["url"] == "https://hooks.example.invalid/x"
        assert redacted["headers"] == {
            "Authorization": AUDIT_REDACTION_MARKER,
            "Cookie": AUDIT_REDACTION_MARKER,
            "X-API-Key": AUDIT_REDACTION_MARKER,
            "Accept": AUDIT_REDACTION_MARKER,
        }

    def test_the_header_names_survive(self):
        """That a request sets X-API-Key is the part an auditor needs."""
        redacted = redact_for_audit({"headers": {"X-API-Key": "k"}})
        assert list(redacted["headers"]) == ["X-API-Key"]

    def test_a_rotated_header_shows_as_changed_with_neither_value(self):
        changes = compute_changes(
            {"config_json": {"headers": {"X-API-Key": "old", "Accept": "json"}}},
            {"config_json": {"headers": {"X-API-Key": "new", "Accept": "json"}}},
        )
        assert redact_changes(changes) == {
            "config_json.headers.X-API-Key": {
                "from": AUDIT_REDACTION_MARKER,
                "to": AUDIT_REDACTION_MARKER,
            }
        }

    def test_a_non_dict_headers_value_is_left_to_the_normal_walk(self):
        assert redact_for_audit({"headers": "raw"}) == {"headers": "raw"}

    def test_the_rule_is_not_a_substring_match(self):
        """``headers_enabled`` is a flag, not a map of credentials."""
        assert redact_for_audit({"headers_enabled": True}) == {"headers_enabled": True}


class TestAChangeReportedAtTheMapItself:
    """``compute_changes`` reports the map, not its entries, whenever it cannot descend.

    It descends only when both sides are objects, so adding a header map to a
    destination that had none — or clearing one — reports a single change at
    ``config_json.headers``. Handing that bare map to :func:`redact_for_audit`
    strips the one key that identifies it as opaque, and every value would pass
    through in cleartext while the snapshots beside it showed markers.
    """

    def test_adding_a_header_map_does_not_carry_the_values(self):
        changes = compute_changes(
            {"config_json": {"url": "u"}},
            {"config_json": {"url": "u", "headers": {"X-Vendor-Auth": "tok", "Accept": "json"}}},
        )
        assert list(changes) == ["config_json.headers"]
        redacted = redact_changes(changes)["config_json.headers"]
        assert redacted["from"] is None, "absence must survive"
        assert redacted["to"] == {
            "X-Vendor-Auth": AUDIT_REDACTION_MARKER,
            "Accept": AUDIT_REDACTION_MARKER,
        }

    def test_clearing_a_header_map_does_not_carry_the_values(self):
        changes = compute_changes(
            {"config_json": {"headers": {"Cookie": "sess"}}},
            {"config_json": {"headers": None}},
        )
        redacted = redact_changes(changes)["config_json.headers"]
        assert redacted["from"] == {"Cookie": AUDIT_REDACTION_MARKER}
        assert redacted["to"] is None

    def test_a_change_at_an_ancestor_still_redacts_through_the_map(self):
        """The map key is present there, so the ordinary walk already handles it."""
        changes = compute_changes(
            {"config_json": None},
            {"config_json": {"headers": {"X-Vendor-Auth": "tok"}}},
        )
        redacted = redact_changes(changes)["config_json"]
        assert redacted["to"] == {"headers": {"X-Vendor-Auth": AUDIT_REDACTION_MARKER}}

    def test_the_snapshots_and_the_diff_agree(self):
        """The bug was one entry showing markers in `before`/`after` and cleartext in `changes`."""
        before = {"config_json": {"url": "u"}}
        after = {"config_json": {"url": "u", "headers": {"X-Vendor-Auth": "tok"}}}
        blob = repr(
            {
                "before": redact_for_audit(before),
                "after": redact_for_audit(after),
                "changes": redact_changes(compute_changes(before, after)),
            }
        )
        assert "tok" not in blob


def test_a_value_digested_before_does_not_stop_the_shortening():
    """A digest already in the details can be the largest value and still save nothing."""
    digested = {"truncated": True, "sha256": "0" * 64, "bytes": 1_000_000}
    details = {"earlier": digested, **{f"k{i}": "x" * 112 for i in range(10)}}
    limit = details_size(details) - 10
    shrunk = shrink_details(details, limit)
    assert details_size(shrunk) <= limit
    assert shrunk["earlier"] == digested
