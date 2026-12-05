# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Egress rule grammar and coverage semantics (packages.core.egress).

The grammar mirrors the ``hegemony-steps-container`` wheel's own validator;
``rule_covered_by`` is the platform-only narrowing check used by the flow
admission gate.
"""

import hashlib

import pytest

from packages.core.egress import (
    EGRESS_MODE_RANK,
    EGRESS_MODES,
    EffectiveEgressPolicy,
    canonical_egress_policy,
    canonical_egress_rule,
    egress_network_name,
    egress_policy_digest,
    egress_rule_error,
    parse_egress_rule,
    resolve_effective_egress,
    rule_covered_by,
    sandbox_token_matches,
)


class TestGrammar:
    def test_valid_rules(self) -> None:
        for rule in (
            "172.20.30.0/24",
            "10.0.0.1",
            "0.0.0.0/0:443/tcp",
            "192.168.0.0/16:1000-2000/udp",
            "10.1.2.3:22",
            "dind:3000",
            "some-service.internal:8443",
        ):
            assert egress_rule_error(rule) is None, rule

    def test_invalid_rules(self) -> None:
        for rule in (
            "",
            "999.1.1.1/24",
            "10.0.0.0/33",
            "10.0.0.0/24:0",
            "10.0.0.0/24:70000",
            "10.0.0.0/24:2000-1000",
            "http://dind:3000",
            "dind",
            "dind:0",
            "-bad:80",
            "::1",
        ):
            assert egress_rule_error(rule) is not None, rule

    def test_bare_address_is_a_host_route(self) -> None:
        parsed = parse_egress_rule("10.0.0.1")
        assert parsed.network is not None
        assert parsed.network.prefixlen == 32
        assert parsed.ports is None
        assert parsed.proto is None

    def test_service_rule_parses_port(self) -> None:
        parsed = parse_egress_rule("dind:3000")
        assert parsed.service == "dind"
        assert parsed.ports == (3000, 3000)

    def test_mode_vocabulary_matches_rank(self) -> None:
        assert set(EGRESS_MODES) == set(EGRESS_MODE_RANK)


class TestIPv6Grammar:
    def test_valid_ipv6_rules(self) -> None:
        for rule in (
            "[2001:db8::/32]",
            "[::/0]:443/tcp",
            "[fd00::/8]:53/udp",
            "[2001:db8::1]",
            "[fe80::/10]:22-80",
            "[::ffff:192.0.2.1]:443",  # IPv4-mapped, dotted tail
            "[::ffff:0:0/96]",
        ):
            assert egress_rule_error(rule) is None, rule

    def test_invalid_ipv6_rules(self) -> None:
        for rule in (
            "::1",  # unbracketed — brackets are required
            "[2001:db8::/129]",  # prefix out of range
            "[2001:db8:::1]",  # malformed address
            "[gggg::]",  # non-hex
            "[192.0.2.1]",  # IPv4 in brackets
            "[::ffff:1.2.3]",  # incomplete dotted tail
            "[2001:db8::]:70000",  # port out of range
            "[2001:db8::/64]:100-50",  # inverted range
        ):
            assert egress_rule_error(rule) is not None, rule

    def test_bracketed_v6_bare_is_128(self) -> None:
        parsed = parse_egress_rule("[2001:db8::1]")
        assert parsed.network is not None and parsed.network.version == 6
        assert parsed.network.prefixlen == 128

    def test_v6_with_port_and_proto(self) -> None:
        parsed = parse_egress_rule("[2001:db8::/32]:443/tcp")
        assert parsed.network is not None and parsed.network.version == 6
        assert parsed.ports == (443, 443)
        assert parsed.proto == "tcp"


class TestRuleCoveredBy:
    def test_subnet_and_port_containment(self) -> None:
        assert rule_covered_by("172.20.30.0/25:443/tcp", ["172.20.30.0/24"])
        assert rule_covered_by("10.1.2.3:22", ["10.0.0.0/8:20-25"])
        assert rule_covered_by("10.1.2.3:22/tcp", ["10.0.0.0/8:22/tcp"])

    def test_wider_subnet_not_covered(self) -> None:
        assert not rule_covered_by("10.0.0.0/8", ["10.1.0.0/16"])

    def test_all_ports_wider_than_bounded_range(self) -> None:
        assert not rule_covered_by("10.1.2.3", ["10.0.0.0/8:443"])

    def test_both_protocols_wider_than_one(self) -> None:
        assert not rule_covered_by("10.1.2.3:53", ["10.0.0.0/8:53/udp"])

    def test_service_only_covered_by_same_service(self) -> None:
        assert rule_covered_by("dind:3000", ["dind:3000"])
        assert not rule_covered_by("dind:3000", ["0.0.0.0/0"])
        assert not rule_covered_by("dind:3000", ["gitea:3000"])

    def test_cidr_not_covered_by_service(self) -> None:
        assert not rule_covered_by("10.0.0.1:3000", ["dind:3000"])

    def test_v6_covered_within_family(self) -> None:
        assert rule_covered_by("[2001:db8:1::/48]:443/tcp", ["[2001:db8::/32]"])
        assert not rule_covered_by("[2001:db8::/32]", ["[2001:db8:1::/48]"])

    def test_families_never_cover_each_other(self) -> None:
        # subnet_of() raises across families; a v4 superset never covers a v6
        # rule and vice versa (would otherwise crash the admission check).
        assert not rule_covered_by("[2001:db8::/32]", ["0.0.0.0/0"])
        assert not rule_covered_by("10.0.0.1", ["[::/0]"])

    def test_empty_superset_covers_nothing(self) -> None:
        assert not rule_covered_by("10.0.0.1", [])

    def test_invalid_rule_raises(self) -> None:
        with pytest.raises(ValueError):
            rule_covered_by("not a rule", ["10.0.0.0/8"])


_ALLOW_LISTED_FLOW = {
    "egress": {
        "mode": "allow-listed",
        "allow": ["172.20.30.0/24", "dind:3000"],
        "deny": ["8.8.8.8"],
    }
}


class TestResolveEffectiveEgress:
    def test_no_policy_no_params_is_open(self) -> None:
        effective = resolve_effective_egress(None, {})
        assert effective.is_open

    def test_unset_step_mode_inherits_flow_policy(self) -> None:
        effective = resolve_effective_egress(_ALLOW_LISTED_FLOW, {})
        assert effective.mode == "allow-listed"
        assert effective.allow == ("172.20.30.0/24", "dind:3000")
        assert effective.deny == ("8.8.8.8",)

    def test_step_narrows_allow_list(self) -> None:
        effective = resolve_effective_egress(
            _ALLOW_LISTED_FLOW,
            {"egress_mode": "allow-listed", "egress_allow": ["172.20.30.10"]},
        )
        assert effective.mode == "allow-listed"
        assert effective.allow == ("172.20.30.10",)
        # Flow deny always rides along.
        assert effective.deny == ("8.8.8.8",)

    def test_step_deny_unions_with_flow_deny(self) -> None:
        effective = resolve_effective_egress(
            {"egress": {"mode": "open", "deny": ["8.8.8.8"]}},
            {"egress_mode": "open", "egress_deny": ["1.1.1.1"]},
        )
        assert effective.mode == "open"
        assert effective.deny == ("1.1.1.1", "8.8.8.8")
        assert not effective.is_open

    def test_deny_all_wins_from_either_side(self) -> None:
        assert resolve_effective_egress(_ALLOW_LISTED_FLOW, {"egress_mode": "deny-all"}).mode == (
            "deny-all"
        )
        assert (
            resolve_effective_egress({"egress": {"mode": "deny-all"}}, {"egress_mode": "open"}).mode
            == "deny-all"
        )

    def test_step_cannot_widen_mode(self) -> None:
        # Admission blocks this for non-admins; resolution still clamps.
        effective = resolve_effective_egress(_ALLOW_LISTED_FLOW, {"egress_mode": "open"})
        assert effective.mode == "allow-listed"

    def test_step_allow_listed_under_open_flow(self) -> None:
        effective = resolve_effective_egress(
            None,
            {
                "egress_mode": "allow-listed",
                "egress_allow": ["10.0.0.0/8"],
            },
        )
        assert effective.mode == "allow-listed"
        assert effective.allow == ("10.0.0.0/8",)


_KEY = "unit-test-sandbox-token"


class TestPolicyIdentity:
    def test_canonical_is_order_insensitive(self) -> None:
        a = EffectiveEgressPolicy(mode="allow-listed", allow=("b:1", "a:1"), deny=("d:1", "c:1"))
        b = EffectiveEgressPolicy(mode="allow-listed", allow=("a:1", "b:1"), deny=("c:1", "d:1"))
        assert canonical_egress_policy(a) == canonical_egress_policy(b)
        assert egress_policy_digest(a, _KEY) == egress_policy_digest(b, _KEY)

    def test_digest_changes_with_policy(self) -> None:
        a = EffectiveEgressPolicy(mode="allow-listed", allow=("a:1",))
        b = EffectiveEgressPolicy(mode="allow-listed", allow=("a:2",))
        assert egress_policy_digest(a, _KEY) != egress_policy_digest(b, _KEY)

    def test_network_name_uses_digest16_prefix(self) -> None:
        policy = EffectiveEgressPolicy(mode="deny-all")
        digest = egress_policy_digest(policy, _KEY)
        name = egress_network_name(digest)
        assert name == f"hegemony-egress-{digest[:16]}"

    def test_network_name_is_stable_under_one_key(self) -> None:
        # Replicas and restarts sharing a key must land on the same network.
        policy = EffectiveEgressPolicy(mode="allow-listed", allow=("10.0.0.0/8:443/tcp",))
        same = EffectiveEgressPolicy(mode="allow-listed", allow=("10.0.0.0/8:443/tcp",))
        assert egress_network_name(egress_policy_digest(policy, _KEY)) == egress_network_name(
            egress_policy_digest(same, _KEY)
        )

    def test_network_name_differs_between_keys(self) -> None:
        policy = EffectiveEgressPolicy(mode="allow-listed", allow=("10.0.0.0/8:443/tcp",))
        assert egress_network_name(egress_policy_digest(policy, _KEY)) != egress_network_name(
            egress_policy_digest(policy, "another-sandbox-token")
        )

    def test_network_name_is_not_the_unkeyed_digest(self) -> None:
        policy = EffectiveEgressPolicy(mode="allow-listed", allow=("10.0.0.0/8:443/tcp",))
        digest = egress_policy_digest(policy, _KEY)
        assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
        unkeyed = hashlib.sha256(canonical_egress_policy(policy).encode()).hexdigest()
        assert digest != unkeyed
        assert egress_network_name(digest) != f"hegemony-egress-{unkeyed[:16]}"

    def test_empty_key_is_refused(self) -> None:
        with pytest.raises(ValueError, match="non-empty key"):
            egress_policy_digest(EffectiveEgressPolicy(mode="deny-all"), "")


class TestUnknownModesFailClosed:
    """FlowEgressPolicy rejects a bad mode on the API write path, but the
    resolver consumes raw stored JSON and raw step params — shapes that model
    never saw (a hand-edited definition, an older row, a plugin-supplied
    param). An unknown mode used to pass straight through, and since it then
    matched neither "allow-listed" nor "deny-all" in the enforcement layer, the
    chain got no default drop: a typo silently disabled the policy."""

    def test_an_unknown_flow_mode_is_refused(self) -> None:
        with pytest.raises(ValueError, match="unknown mode"):
            resolve_effective_egress({"egress": {"mode": "allowlisted"}}, {})

    def test_an_unknown_step_mode_is_refused(self) -> None:
        with pytest.raises(ValueError, match="unknown mode"):
            resolve_effective_egress({"egress": {"mode": "open"}}, {"egress_mode": "deny_all"})

    def test_the_message_names_the_valid_modes(self) -> None:
        with pytest.raises(ValueError) as exc_info:
            resolve_effective_egress({"egress": {"mode": "nope"}}, {})
        for mode in EGRESS_MODES:
            assert mode in str(exc_info.value)

    def test_every_valid_mode_still_resolves(self) -> None:
        for mode in EGRESS_MODES:
            assert resolve_effective_egress({"egress": {"mode": mode}}, {}).mode == mode
        # An absent or empty mode keeps its documented meaning rather than raising.
        assert resolve_effective_egress(None, {}).mode == "open"
        assert resolve_effective_egress({}, {}).mode == "open"
        assert (
            resolve_effective_egress({"egress": {"mode": "open"}}, {"egress_mode": ""}).mode
            == "open"
        )


class TestRuleCanonicalisation:
    """The digest names the enforcement network and its chains, so rules must
    be reduced to one spelling per meaning before it is taken. Otherwise two
    policies that differ only in how a rule was written provision two Docker
    networks holding byte-identical iptables rules — burning two of the
    daemon's ~30 address-pool slots and splitting one policy's drop counters
    across two chains."""

    @pytest.mark.parametrize(
        ("written", "canonical"),
        [
            # ipaddress masks host bits (strict=False), so these are one network.
            ("10.0.0.1/24", "10.0.0.0/24"),
            ("10.0.0.5/32", "10.0.0.5"),
            # A singleton range and a bare port are the same port.
            ("10.0.0.0/24:80-80", "10.0.0.0/24:80"),
            # IPv6 literals compress and lower-case.
            ("[2001:DB8:0:0::/64]", "[2001:db8::/64]"),
            ("[fd00::1/128]:53/udp", "[fd00::1]:53/udp"),
            # Already-canonical forms are untouched.
            ("0.0.0.0/0:443/tcp", "0.0.0.0/0:443/tcp"),
            ("10.0.0.0/8:1000-2000/udp", "10.0.0.0/8:1000-2000/udp"),
            ("dind:3000", "dind:3000"),
        ],
    )
    def test_canonical_rule_spelling(self, written: str, canonical: str) -> None:
        assert canonical_egress_rule(written) == canonical
        # Canonical text must itself parse back to the same rule.
        assert parse_egress_rule(canonical) == parse_egress_rule(written)

    @pytest.mark.parametrize("written", ["[::ffff:10:1]:446", "[::ffff:0.16.0.1]:446"])
    def test_ipv4_mapped_canonical_form_parses_back(self, written: str) -> None:
        # Newer Pythons write an IPv4-mapped address with a dotted tail
        # (::ffff:0.16.0.1), older ones in hex (::ffff:10:1); the parser
        # must read back whichever spelling this one produces.
        canonical = canonical_egress_rule(written)
        assert parse_egress_rule(canonical) == parse_egress_rule(written)
        assert canonical_egress_rule(canonical) == canonical
        assert canonical == canonical_egress_rule("[::ffff:10:1]:446")

    def test_unparsable_rules_pass_through_verbatim(self) -> None:
        # Normalisation reads unvalidated stored JSON; a broken rule has to
        # reach the enforcement path so it fails there, in the operator's own
        # spelling, rather than being swallowed or mangled here.
        assert canonical_egress_rule("  not a rule  ") == "not a rule"

    @pytest.mark.parametrize(
        ("a", "b"),
        [
            ({"allow": ["10.0.0.1/24"]}, {"allow": ["10.0.0.0/24"]}),
            ({"allow": ["1.1.1.1:53-53"]}, {"allow": ["1.1.1.1:53"]}),
            ({"deny": ["[2001:DB8::/64]"]}, {"deny": ["[2001:db8::/64]"]}),
        ],
    )
    def test_equivalent_spellings_share_one_digest(self, a: dict, b: dict) -> None:
        left = resolve_effective_egress({"egress": {"mode": "allow-listed", **a}}, {})
        right = resolve_effective_egress({"egress": {"mode": "allow-listed", **b}}, {})
        assert egress_policy_digest(left, _KEY) == egress_policy_digest(right, _KEY)
        assert egress_network_name(egress_policy_digest(left, _KEY)) == egress_network_name(
            egress_policy_digest(right, _KEY)
        )

    def test_canonicalisation_does_not_merge_distinct_rules(self) -> None:
        # The collapse must be exactly "same meaning", never "similar".
        distinct = ["10.0.0.0/24", "10.0.0.0/25", "10.0.0.0/24:80", "10.0.0.0/24:80/tcp"]
        assert len({canonical_egress_rule(rule) for rule in distinct}) == len(distinct)


class TestSandboxTokenMatches:
    """The one comparison the worker's attestation and the API's pruning job share."""

    @pytest.mark.parametrize(
        ("label", "token"),
        [
            ("abc", "abc"),
            # dind-init stamps a quoted env value verbatim, whitespace included.
            ("abc ", "abc"),
            ("\tabc\n", "abc"),
            ("abc", " abc "),
            # Not only ASCII: the comparison is of the encoded bytes.
            ("tökén", "tökén"),
        ],
    )
    def test_matches_ignoring_surrounding_whitespace(self, label: str, token: str) -> None:
        assert sandbox_token_matches(label, token)

    @pytest.mark.parametrize(
        ("label", "token"),
        [
            ("abc", "abx"),
            ("a bc", "abc"),
            ("tökén", "token"),
            (None, "abc"),
            # An empty token proves nothing, not even against an unlabelled marker.
            ("", ""),
            (None, "  "),
        ],
    )
    def test_rejects_anything_else(self, label: str | None, token: str) -> None:
        assert not sandbox_token_matches(label, token)
